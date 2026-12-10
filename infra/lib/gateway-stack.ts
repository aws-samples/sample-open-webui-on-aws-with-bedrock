// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as codedeploy from 'aws-cdk-lib/aws-codedeploy';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as fs from 'fs';
import * as path from 'path';
import { Construct } from 'constructs';
import { TemporaryDirectoryCode } from './temporary-asset';
import { vendoredPackagesDir } from './vendored-packages';
import { METERING_CANARY_GROUP } from './gateway-settings';

export interface GatewayStackProps extends cdk.StackProps {
  userPool: cognito.UserPool;
  userPoolClient: cognito.UserPoolClient;
  /** Resource-name prefix (e.g. "dev", "prod"). Empty for the default single-env deploy. */
  environmentPrefix?: string;
  /** Region whose bedrock-mantle endpoint the gateway fronts (defaults to the stack region). */
  mantleRegion?: string;
  /**
   * Opt-in metering module (docs/METERING.md): when set, the gateway's REQUEST
   * interceptor is the quota-enforcing v2 (gateway/metering-interceptor/),
   * published behind an alias with CodeDeploy canary traffic-shifting. Absent
   * (the default) ⇒ the base capability-filter interceptor, untouched.
   */
  metering?: boolean;
  /**
   * The gateway's group check (lib/gateway-settings.ts): the groups of which a
   * token's `cognito:groups` must hold one. Absent ⇒ no claim rule: the
   * authorizer checks the issuer and the app client alone.
   */
  permittedGroups?: string[];
}

/** The inference target's name: the prefix of the model ids the gateway lists. */
const INFERENCE_TARGET_NAME = 'bedrock';
/** What the hand-over resource holds in place of a connector id. */
const HANDED_OVER = 'handed-over';

/**
 * AgentCore Gateway that fronts Amazon Bedrock's OpenAI-compatible endpoint
 * (bedrock-mantle) as a single, governed inference endpoint for Open WebUI.
 *
 *  - Inbound auth: CUSTOM_JWT trusting this deployment's Cognito user pool, so
 *    every model call carries the *logged-in user's own* OAuth token (Open WebUI
 *    connections use auth_type "system_oauth"). Per-user identity, ready for
 *    Cedar policies and per-user throttling on model traffic. With the group
 *    check (`permittedGroups`) the authorizer also refuses a token whose
 *    `cognito:groups` holds none of the application's groups (403
 *    `insufficient_scope`).
 *  - Outbound auth: the gateway's execution role (GATEWAY_IAM_ROLE) signs
 *    requests to bedrock-mantle. No API keys.
 *  - A REQUEST interceptor Lambda narrows each native /v1/models listing to
 *    the probed capability snapshot (config/model-capabilities.json). The
 *    snapshot reduces API-lane mismatches but is not a permanent availability
 *    guarantee.
 *  - The bedrock-mantle inference *target* is CloudFormation's own type
 *    (AWS::BedrockAgentCore::GatewayTarget). The custom resource that made it
 *    before stays for one release as the hand-over: its update deletes the
 *    target it made, so that the type can create the one of the same name.
 */
export class GatewayStack extends cdk.Stack {
  public readonly gatewayUrl: string;
  public readonly gatewayId: string;
  public readonly gatewayInferenceUrl: string;
  /** Set only when the metering module is on (interceptor v2 behind an alias). */
  public meteringInterceptorAlias?: lambda.Alias;
  /** Canary app client (ADMIN_USER_PASSWORD_AUTH only), only when metering is on. */
  public canaryClient?: cognito.UserPoolClient;

  constructor(scope: Construct, id: string, props: GatewayStackProps) {
    super(scope, id, props);

    const envPrefix = props.environmentPrefix ? `${props.environmentPrefix}-` : '';
    const mantleRegion = props.mantleRegion ?? cdk.Aws.REGION;
    const discoveryUrl =
      `https://cognito-idp.${cdk.Aws.REGION}.amazonaws.com/${props.userPool.userPoolId}/.well-known/openid-configuration`;

    // ── Capability matrix → interceptor env ───────────────────────────────
    const capsPath = path.join(__dirname, '..', '..', 'config', 'model-capabilities.json');
    const capsRaw = JSON.parse(fs.readFileSync(capsPath, 'utf-8'));
    const modelCaps = {
      chat_completions: capsRaw.chat_completions ?? [],
      responses: capsRaw.responses ?? [],
      messages: capsRaw.messages ?? [],
    };

    // Opt-in scheduled model refresher (`-c enableModelRefresh=true`; the
    // function itself is further down). Read here because, with the metering
    // module, it also decides whether the interceptor reads the refresher's row.
    const enableRefresh =
      this.node.tryGetContext('enableModelRefresh') === true ||
      this.node.tryGetContext('enableModelRefresh') === 'true';
    const servedCapsPath = path.join(__dirname, '..', '..', 'gateway', 'served_caps.py');

    // ── Interceptor Lambda ──────────────────────────────────────────────────
    // Base sample: capability-filtered model listing only. Metering module ON:
    // the quota-enforcing v2 (same models behavior + enforcement; see
    // gateway/metering-interceptor/index.py), published as a VERSION behind an
    // ALIAS with CodeDeploy canary traffic-shifting — an interceptor deploy is
    // in the critical path of every chat, so new code takes 10% of traffic for
    // 5 minutes and auto-rolls-back on errors (docs/METERING.md).
    let interceptorInvokeArn: string;
    let interceptor: lambda.Function;
    if (props.metering) {
      // Canary app client: the metering canaries authenticate as REAL pool
      // users (the main app client is SRP+secret, unusable headlessly). Added
      // to the gateway's AllowedClients below so canary JWTs pass inbound auth
      // like any user's.
      //
      // Every client in AllowedClients must be one that only this deployment
      // can sign in through (infra/test/sign-in-surface.test.ts). This one
      // offers a single flow, ADMIN_USER_PASSWORD_AUTH: Cognito serves it only
      // through AdminInitiateAuth, a SigV4 call that needs
      // cognito-idp:AdminInitiateAuth on this pool, which the canary functions
      // hold. No public flow (USER_PASSWORD_AUTH, SRP) and no Managed Login
      // (disableOAuth): the canary never uses a browser.
      // generateSecret stays false on purpose: it is create-only, so changing
      // it would replace the client, and the client id is exported to the
      // metering stack, which blocks that replacement in an existing
      // deployment.
      this.canaryClient = new cognito.UserPoolClient(this, 'MeteringCanaryClient', {
        userPool: props.userPool,
        userPoolClientName: `${envPrefix}metering-canary`,
        generateSecret: false,
        authFlows: { adminUserPassword: true },
        disableOAuth: true,
        accessTokenValidity: cdk.Duration.minutes(60),
      });

      // The canaries' group: what their users pass the gateway's group check
      // through. A group of its own, in the check's list only: not a role of
      // the application (OAUTH_ALLOWED_ROLES) and not a cost-center group
      // (config/metering-groups.json), so it gives no access to the
      // application and no quota. Made with the canary client whether the
      // check is on or not: the canaries put their users in it at every run
      // (metering/canary/index.py), so turning the check on finds them there.
      new cognito.CfnUserPoolGroup(this, 'MeteringCanaryGroup', {
        userPoolId: props.userPool.userPoolId,
        groupName: METERING_CANARY_GROUP,
        description: 'Metering canary users: passes the gateway\'s group check, gives no role in the application.',
      });

      // Bedrock (mantle) Projects per cost-center group — the attribution
      // spine (design M2). Provisioned HERE (not in the metering stack) so the
      // group→project map resolves into the interceptor's env at deploy time:
      // the alias pins a published VERSION whose env is frozen, so post-deploy
      // env mutation from another stack would never reach live traffic.
      const groupsCfg = JSON.parse(
        fs.readFileSync(path.join(__dirname, '..', '..', 'config', 'metering-groups.json'), 'utf-8'),
      );
      const projectsFn = new lambda.Function(this, 'ProjectsProvisioner', {
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: 'index.handler',
        code: lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'metering', 'projects-provisioner')),
        timeout: cdk.Duration.minutes(2),
        memorySize: 256,
        logRetention: logs.RetentionDays.ONE_MONTH,
      });
      // bedrock-mantle is its own IAM service prefix and the projects API's
      // action vocabulary is not yet documented — scoped Project* names were
      // rejected (401 access_denied) in deploy-verify, so match the gateway
      // execution role's precedent (bedrock-mantle:*).
      projectsFn.addToRolePolicy(new iam.PolicyStatement({
        actions: ['bedrock-mantle:*'],
        resources: ['*'],
      }));
      const projectsProvider = new cr.Provider(this, 'ProjectsProvider', { onEventHandler: projectsFn });
      const projects = new cdk.CustomResource(this, 'MeteringProjects', {
        serviceToken: projectsProvider.serviceToken,
        properties: {
          Groups: JSON.stringify(groupsCfg.groups ?? []),
          NamePrefix: `${envPrefix}owui-metering-`,
          Region: mantleRegion,
          AppTag: 'open-webui-sample',
        },
      });

      const v2Dir = path.join(__dirname, '..', '..', 'gateway', 'metering-interceptor');
      const pricingSrcDir = path.join(__dirname, '..', '..', 'metering', 'pricing');
      // The package is put together in a directory that is gone once CDK has
      // copied it into the output directory (lib/temporary-asset.ts).
      const interceptorCode = new TemporaryDirectoryCode('metering-interceptor-', (stagingDir) => {
        // Bundle the big JSON config beside the handler (4 KB env ceiling) and
        // the shared pricing package (metering/pricing) — the admission estimate
        // resolves rates from the DynamoDB catalog through the same resolver as
        // the settle path; no bundled price snapshot (single-source design D6).
        fs.copyFileSync(path.join(v2Dir, 'index.py'), path.join(stagingDir, 'index.py'));
        fs.copyFileSync(capsPath, path.join(stagingDir, 'model-capabilities.json'));
        // The one rule that says which capability list is served (the packaged
        // file above, or the model refresher's row of the metering table).
        fs.copyFileSync(servedCapsPath, path.join(stagingDir, 'served_caps.py'));
        fs.mkdirSync(path.join(stagingDir, 'pricing'));
        for (const f of fs.readdirSync(pricingSrcDir).filter((n) => n.endsWith('.py'))) {
          fs.copyFileSync(path.join(pricingSrcDir, f), path.join(stagingDir, 'pricing', f));
        }
      });
      interceptor = new lambda.Function(this, 'MeteringInterceptor', {
        functionName: `${envPrefix}open-webui-gw-metering-interceptor`,
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: 'index.lambda_handler',
        code: interceptorCode,
        timeout: cdk.Duration.seconds(10),
        memorySize: 256,
        environment: {
          TARGET_PREFIX: 'bedrock/',
          TABLE: `${envPrefix}open-webui-metering`,
          // Where the capability list is served from. The list is NOT in this
          // environment: the alias pins a version whose environment is frozen,
          // so the refresher could change it only by publishing a version and
          // moving the alias, around the canary below. 'on' (the refresher is
          // deployed): the refresher's row of the metering table when it holds
          // a valid list, otherwise the packaged file. 'off': the packaged
          // file, and the row is not read (gateway/served_caps.py). Always
          // set, so that turning the refresher off is a change of this value
          // and a row it left behind stops being served.
          MODEL_CAPS_ROW: enableRefresh ? 'on' : 'off',
          JWKS_URL: `https://cognito-idp.${cdk.Aws.REGION}.amazonaws.com/${props.userPool.userPoolId}/.well-known/jwks.json`,
          ENFORCE_MODE: this.node.tryGetContext('meteringMode') === 'observe' ? 'OBSERVE' : 'ENFORCE',
          MAX_TOKENS_CLAMP: '8192',
          RPM_LIMIT_DEFAULT: '30',
          GRACE_REQUESTS: '10',
          HARD_DEFAULT_USD: '5',
          SOFT_DEFAULT_USD: '4',
          GROUP_ORDER: JSON.stringify(
            JSON.parse(
              fs.readFileSync(path.join(__dirname, '..', '..', 'config', 'metering-groups.json'), 'utf-8'),
            ).groups ?? [],
          ),
          // group → project-id map from the provisioner above; the interceptor
          // injects OpenAI-Project / anthropic-workspace-id per request.
          PROJECT_MAP: projects.getAttString('ProjectMapJson'),
        },
        logRetention: logs.RetentionDays.ONE_MONTH,
      });
      // Least-privilege: read policies/counters + write estimates/RPM ticks.
      interceptor.addToRolePolicy(new iam.PolicyStatement({
        actions: ['dynamodb:GetItem', 'dynamodb:BatchGetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem'],
        resources: [
          `arn:aws:dynamodb:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:table/${envPrefix}open-webui-metering`,
        ],
      }));
      interceptor.addToRolePolicy(new iam.PolicyStatement({
        actions: ['cloudwatch:PutMetricData'],
        resources: ['*'],
        conditions: { StringEquals: { 'cloudwatch:namespace': 'Metering' } },
      }));

      const version = interceptor.currentVersion;
      const alias = new lambda.Alias(this, 'MeteringInterceptorLive', {
        aliasName: 'live',
        version,
      });
      new codedeploy.LambdaDeploymentGroup(this, 'MeteringInterceptorCanary', {
        alias,
        deploymentConfig: codedeploy.LambdaDeploymentConfig.CANARY_10PERCENT_5MINUTES,
        alarms: [
          interceptor.metricErrors({ period: cdk.Duration.minutes(1) }).createAlarm(this, 'InterceptorErrAlarm', {
            threshold: 3,
            evaluationPeriods: 2,
            treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
          }),
        ],
      });
      interceptorInvokeArn = alias.functionArn;
      this.meteringInterceptorAlias = alias;

      // KEEP, for good: these two exports are not read by any stack of this
      // app any more. Earlier versions of the metering stack imported the
      // function's ARN and name (its pricing refresher read the capability
      // list from the function's configuration). CloudFormation refuses to
      // delete an export that a deployed stack still imports, and the gateway
      // stack is updated BEFORE the metering stack, so dropping them here
      // would fail the gateway's update on every deployment made from such a
      // version. exportValue keeps the names CDK generated for those
      // references (infra/test/model-caps-row.test.ts holds them).
      this.exportValue(interceptor.functionArn);
      this.exportValue(interceptor.functionName);
    } else {
      interceptor = new lambda.Function(this, 'ModelsFilter', {
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: 'index.lambda_handler',
        code: lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'gateway', 'interceptor')),
        timeout: cdk.Duration.seconds(10),
        memorySize: 128,
        environment: {
          MODEL_CAPS: JSON.stringify(modelCaps),
          TARGET_PREFIX: 'bedrock/',
        },
        logRetention: logs.RetentionDays.ONE_MONTH,
      });
      interceptorInvokeArn = interceptor.functionArn;
    }

    // ── Gateway execution role (outbound to bedrock-mantle + invoke interceptor) ──
    const gatewayRole = new iam.Role(this, 'GatewayRole', {
      assumedBy: new iam.ServicePrincipal('bedrock-agentcore.amazonaws.com', {
        conditions: { StringEquals: { 'aws:SourceAccount': cdk.Aws.ACCOUNT_ID } },
      }),
    });
    // bedrock-mantle is its own IAM service prefix (CallWithBearerToken etc.);
    // plain bedrock:* is NOT sufficient for the OpenAI-compatible endpoint.
    gatewayRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-mantle:*'],
      resources: ['*'],
    }));
    if (this.meteringInterceptorAlias) {
      this.meteringInterceptorAlias.grantInvoke(gatewayRole);
    } else {
      interceptor.grantInvoke(gatewayRole);
    }

    // ── The gateway (native CFN resource) ──────────────────────────────────
    const gateway = new cdk.CfnResource(this, 'InferenceGateway', {
      type: 'AWS::BedrockAgentCore::Gateway',
      properties: {
        Name: `${envPrefix}open-webui-models`,
        RoleArn: gatewayRole.roleArn,
        ProtocolType: 'MCP',
        AuthorizerType: 'CUSTOM_JWT',
        AuthorizerConfiguration: {
          CustomJWTAuthorizer: {
            DiscoveryUrl: discoveryUrl,
            AllowedClients: this.canaryClient
              ? [props.userPoolClient.userPoolClientId, this.canaryClient.userPoolClientId]
              : [props.userPoolClient.userPoolClientId],
            // The group check: one claim rule, in the shape the service was
            // measured to take and to enforce. A token whose cognito:groups
            // holds none of the list is refused with 403 insufficient_scope.
            ...(props.permittedGroups ? {
              CustomClaims: [{
                InboundTokenClaimName: 'cognito:groups',
                InboundTokenClaimValueType: 'STRING_ARRAY',
                AuthorizingClaimMatchValue: {
                  ClaimMatchOperator: 'CONTAINS_ANY',
                  ClaimMatchValue: { MatchValueStringList: props.permittedGroups },
                },
              }],
            } : {}),
          },
        },
        InterceptorConfigurations: [
          {
            Interceptor: { Lambda: { Arn: interceptorInvokeArn } },
            InterceptionPoints: ['REQUEST'],
            InputConfiguration: { PassRequestHeaders: true },
          },
        ],
      },
    });
    this.gatewayId = gateway.getAtt('GatewayIdentifier').toString();
    this.gatewayUrl = gateway.getAtt('GatewayUrl').toString();

    // ── The hand-over of the inference target ──────────────────────────────
    // Before the target was CloudFormation's own type (InferenceTarget, below)
    // this custom resource made it. A target's name is unique on its gateway,
    // so the type cannot create `bedrock` while the custom resource's target
    // has it. Both stay for one release: this resource's Update deletes the
    // target named in its physical id and answers with the same physical id,
    // and InferenceTarget, which depends on it, then creates the target, all
    // in one stack update. A stack that never had the custom resource's
    // target gets a Create, which makes nothing. The function, its role and
    // this resource go in the release after this one
    // (docs/UPGRADE_RUNBOOK.md, "The inference target's hand-over").
    const provisioner = new lambda.Function(this, 'TargetProvisioner', {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      // The handler with its own boto3 beside it. Not in git: refused here
      // unless the command has installed the directory's current lock file.
      code: lambda.Code.fromAsset(vendoredPackagesDir(
        path.join(__dirname, '..', '..', 'gateway', 'provisioner'),
        'scripts/vendor-gateway-packages.sh',
      )),
      timeout: cdk.Duration.minutes(6),
      memorySize: 256,
      logRetention: logs.RetentionDays.ONE_MONTH,
    });
    provisioner.addToRolePolicy(new iam.PolicyStatement({
      actions: [
        'bedrock-agentcore:CreateGatewayTarget',
        'bedrock-agentcore:DeleteGatewayTarget',
        'bedrock-agentcore:GetGatewayTarget',
        'bedrock-agentcore:ListGatewayTargets',
      ],
      // Scoped to THIS gateway (create/list authorize against the gateway
      // resource; get/delete against its targets) — a wildcard here would let
      // the provisioner mutate targets on any gateway in the account
      // (security scan 2026-08-21, IAM and Authorization).
      resources: [
        `arn:${cdk.Aws.PARTITION}:bedrock-agentcore:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:gateway/${this.gatewayId}`,
        `arn:${cdk.Aws.PARTITION}:bedrock-agentcore:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:gateway/${this.gatewayId}/target/*`,
      ],
    }));

    const targetProvider = new cr.Provider(this, 'TargetProvider', {
      onEventHandler: provisioner,
    });
    const handOver = new cdk.CustomResource(this, 'MantleTarget', {
      serviceToken: targetProvider.serviceToken,
      properties: {
        GatewayIdentifier: this.gatewayId,
        TargetName: INFERENCE_TARGET_NAME,
        // Not a connector: the value differs from the one the resource had
        // (`bedrock-mantle`) on purpose. When this update fails after the
        // hand-over, CloudFormation's rollback is answered by the function
        // code the stack had before, and that code makes the target again
        // only when the name or the connector it is given back differs from
        // the one it is rolled back from. `HandOver` alone is a property it
        // does not read: the rollback would end without a target.
        ConnectorId: HANDED_OVER,
        HandOver: 'InferenceTarget',
      },
    });
    handOver.node.addDependency(gateway);
    const handOverResource = handOver.node.defaultChild as cdk.CfnResource;

    // ── Inference target (bedrock-mantle connector) ────────────────────────
    // The target's name is the prefix of every model id the gateway lists
    // (the interceptors' TARGET_PREFIX, the refresher's CONNECTOR_TARGET_NAME).
    // The description says whose the target is; the custom resource's code of
    // earlier releases takes over a target of the name only when it has no
    // description or its own mark, so it never takes this one for its own.
    const inferenceTarget = new cdk.CfnResource(this, 'InferenceTarget', {
      type: 'AWS::BedrockAgentCore::GatewayTarget',
      properties: {
        GatewayIdentifier: this.gatewayId,
        Name: INFERENCE_TARGET_NAME,
        Description: `Inference target of ${cdk.Aws.STACK_NAME}`,
        TargetConfiguration: {
          Inference: { Connector: { Source: { ConnectorId: 'bedrock-mantle' } } },
        },
        CredentialProviderConfigurations: [{ CredentialProviderType: 'GATEWAY_IAM_ROLE' }],
      },
    });
    // At the create the service lists the connector's models as the gateway's
    // role, so the role's policy is in place first.
    inferenceTarget.node.addDependency(gatewayRole);
    // The name is free once the hand-over has deleted the earlier target.
    inferenceTarget.addResourceDependency(handOverResource);

    // The hand-over, then the target, come after every other resource of this
    // stack, wherever it was added (but AWS::CDK::Metadata, which the CDK adds
    // after this runs and which makes nothing). An update that fails elsewhere then fails
    // before the earlier target is deleted, and nothing is left to fail once
    // the new one exists: a failure after that point cannot be rolled back
    // (the earlier code finds a target of the name that is not its own).
    cdk.Aspects.of(this).add({
      visit: (node) => {
        if (node instanceof cdk.CfnResource && cdk.Stack.of(node) === this
            && node !== handOverResource && node !== inferenceTarget) {
          handOverResource.addResourceDependency(node);
        }
      },
    });

    // ── Opt-in: scheduled model-capability refresher ───────────────────────
    // Bedrock Mantle adds/moves models over time. When enabled, a scheduled
    // Lambda re-probes the catalog, refreshes the served capability list and
    // re-snapshots the connector so new models route, not just list, with a
    // collapse-guard + SNS diff. DEFAULT OFF: the base sample is unchanged
    // unless `-c enableModelRefresh=true` is passed (enableRefresh, above).
    //
    // Where the list is written depends on the metering module:
    //  - base sample: the models filter's MODEL_CAPS variable. The gateway
    //    invokes that function unqualified, so the update is what serves.
    //  - metering module: one row of the metering table, which the interceptor
    //    reads. The refresher touches no function, version or alias: the
    //    interceptor's code and configuration change only by a deployment,
    //    behind the canary.
    if (enableRefresh) {
      const refreshRateHours = Number(this.node.tryGetContext('modelRefreshRateHours') ?? 24);

      // Optional SNS topic for diff/alert notifications.
      const alertTopic = new sns.Topic(this, 'ModelRefreshAlerts', {
        displayName: `${envPrefix}open-webui model-refresh`,
      });

      // The handler's directory (with the packages the command vendors into
      // it, refused here when they are absent or stale), plus the rule and
      // the packaged list it compares against.
      const refresherSource = vendoredPackagesDir(
        path.join(__dirname, '..', '..', 'gateway', 'refresher'),
        'scripts/vendor-gateway-packages.sh --refresher',
      );
      // A copy with the two files added, never the directory itself: nothing
      // is written beside the handler in the working tree, and the copy is
      // gone once CDK has copied it into the output directory
      // (lib/temporary-asset.ts).
      const refresherCode = new TemporaryDirectoryCode('model-refresher-', (refresherDir) => {
        fs.cpSync(refresherSource, refresherDir, { recursive: true });
        fs.copyFileSync(servedCapsPath, path.join(refresherDir, 'served_caps.py'));
        fs.copyFileSync(capsPath, path.join(refresherDir, 'model-capabilities.json'));
      });

      const meteringTableName = `${envPrefix}open-webui-metering`;
      const refresher = new lambda.Function(this, 'ModelRefresher', {
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: 'index.handler',
        code: refresherCode,
        // The probe issues up to 5 signed calls per model across the catalog;
        // give it room but bound it.
        timeout: cdk.Duration.minutes(10),
        memorySize: 256,
        environment: {
          // Exactly one of the two: the store the list is written to.
          ...(props.metering
            ? { CAPS_TABLE: meteringTableName }
            : { INTERCEPTOR_FUNCTION_NAME: interceptor.functionName }),
          GATEWAY_ID: this.gatewayId,
          CONNECTOR_TARGET_NAME: 'bedrock',
          CONNECTOR_ID: 'bedrock-mantle',
          MANTLE_REGION: mantleRegion,
          SNS_TOPIC_ARN: alertTopic.topicArn,
          COLLAPSE_MIN_RATIO: '0.5',
        },
        logRetention: logs.RetentionDays.ONE_MONTH,
      });

      // Probe bedrock-mantle (its own IAM service prefix).
      refresher.addToRolePolicy(new iam.PolicyStatement({
        actions: ['bedrock-mantle:*'],
        resources: ['*'],
      }));
      if (props.metering) {
        // The row, and only the row: read it (to diff) and write it (to
        // apply). The table is named, not referenced: it belongs to the
        // metering stack, which is deployed after this one. LeadingKeys
        // confines both actions to the row's partition, so this role can read
        // or write no policy, counter, ledger or price row. No lambda action:
        // with the metering module the refresher cannot change the
        // interceptor (infra/test/model-caps-row.test.ts).
        refresher.addToRolePolicy(new iam.PolicyStatement({
          actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
          resources: [
            `arn:${cdk.Aws.PARTITION}:dynamodb:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:table/${meteringTableName}`,
          ],
          conditions: {
            'ForAllValues:StringEquals': { 'dynamodb:LeadingKeys': ['CONFIG#MODEL_CAPS'] },
          },
        }));
      } else {
        // The models filter's MODEL_CAPS: read to diff, write to apply, on the
        // unqualified function. No version is published and no alias moved.
        refresher.addToRolePolicy(new iam.PolicyStatement({
          actions: ['lambda:GetFunctionConfiguration', 'lambda:UpdateFunctionConfiguration'],
          resources: [interceptor.functionArn],
        }));
      }
      // Re-snapshot the connector target (list to find it, update to refresh).
      refresher.addToRolePolicy(new iam.PolicyStatement({
        actions: [
          'bedrock-agentcore:ListGatewayTargets',
          'bedrock-agentcore:GetGatewayTarget',
          'bedrock-agentcore:UpdateGatewayTarget',
        ],
        // Scoped to THIS gateway and its targets — the refresher must never be
        // able to update targets on other gateways in the account
        // (security scan 2026-08-21, IAM and Authorization).
        resources: [
          `arn:${cdk.Aws.PARTITION}:bedrock-agentcore:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:gateway/${this.gatewayId}`,
          `arn:${cdk.Aws.PARTITION}:bedrock-agentcore:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:gateway/${this.gatewayId}/target/*`,
        ],
      }));
      alertTopic.grantPublish(refresher);

      // EventBridge Scheduler → invoke the refresher on a fixed cadence.
      const schedulerRole = new iam.Role(this, 'ModelRefreshSchedulerRole', {
        assumedBy: new iam.ServicePrincipal('scheduler.amazonaws.com'),
      });
      refresher.grantInvoke(schedulerRole);

      new scheduler.CfnSchedule(this, 'ModelRefreshSchedule', {
        flexibleTimeWindow: { mode: 'FLEXIBLE', maximumWindowInMinutes: 15 },
        scheduleExpression: `rate(${refreshRateHours} hours)`,
        target: {
          arn: refresher.functionArn,
          roleArn: schedulerRole.roleArn,
        },
        description: 'Refresh gateway model capabilities from live bedrock-mantle (opt-in).',
      });

      new cdk.CfnOutput(this, 'ModelRefreshTopicArn', {
        value: alertTopic.topicArn,
        description: 'Subscribe to receive model-refresh diffs and collapse-guard alerts.',
      });
    }

    // ── Outputs (consumed by the compute stack's seeder + deploy.sh) ───────
    new cdk.CfnOutput(this, 'GatewayId', { value: this.gatewayId });
    new cdk.CfnOutput(this, 'GatewayUrl', { value: this.gatewayUrl });
    // The GatewayUrl attribute is the MCP endpoint (…/mcp). The inference
    // endpoint is …/inference on the same host, so build it from the id.
    this.gatewayInferenceUrl =
      `https://${this.gatewayId}.gateway.bedrock-agentcore.${cdk.Aws.REGION}.amazonaws.com/inference`;
    new cdk.CfnOutput(this, 'GatewayInferenceUrl', {
      value: this.gatewayInferenceUrl,
      description: 'Base URL for Open WebUI OpenAI connections (system_oauth) and the Claude pipe.',
    });
    new cdk.CfnOutput(this, 'MantleRegion', { value: mantleRegion });
  }
}
