// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as codedeploy from 'aws-cdk-lib/aws-codedeploy';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as cr from 'aws-cdk-lib/custom-resources';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as fs from 'fs';
import * as path from 'path';
import { Construct } from 'constructs';
import { TemporaryDirectoryCode } from './temporary-asset';
import { vendoredPackagesDir } from './vendored-packages';
import { alarmNamePrefix } from './alarm-notification';
import { CANARY_PASSWORD_LENGTH } from './auth-settings';
import { METERING_CANARY_GROUP } from './gateway-settings';
import type { ServedCanaryLanes } from './served-canary-settings';
import {
  SERVED_CHECK_GROUP, SERVED_CHECK_METRICS, SERVED_CHECK_NAMESPACE, SERVED_CHECK_RATE_MINUTES, SERVED_CHECK_USERNAME,
} from './served-check-settings';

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
   * The step that takes the module out of a deployment that has the Metering
   * stack (`-c metering=detach`, docs/METERING.md "De-wire the module"): the
   * stack is what it is without metering, and keeps the canary app client
   * with the export of its id, which the deployed Metering stack still reads.
   */
  meteringDetach?: boolean;
  /**
   * The gateway's group check (lib/gateway-settings.ts): the groups of which a
   * token's `cognito:groups` must hold one. Absent ⇒ no claim rule: the
   * authorizer checks the issuer and the app client alone.
   */
  permittedGroups?: string[];
  /**
   * The served check (lib/served-check-settings.ts), opt-in: a scheduled
   * request on each of these lanes, as a user of the check's own that the
   * gateway admits, whatever the metering setting is. Absent (the default) ⇒
   * nothing of it is made, and no model is called on a schedule.
   */
  servedCheck?: { lanes: ServedCanaryLanes };
}

/** The inference target's name: the prefix of the model ids the gateway lists. */
const INFERENCE_TARGET_NAME = 'bedrock';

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
 *    (AWS::BedrockAgentCore::GatewayTarget): the deployment's credentials
 *    create and delete it, and no function of this stack does. With
 *    enableModelRefresh on, the refresher updates it (UpdateGatewayTarget);
 *    no other function holds a *GatewayTarget action.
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
    // bedrock-mantle is its own IAM service prefix. The Service Authorization
    // Reference lists its actions ("Actions, resources, and condition keys
    // for Amazon Bedrock Powered by AWS Mantle", read 2026-12-11), and every
    // one a role of this stack calls takes the `project` resource type: the
    // model list and inference are authorized on the project a request runs
    // in (`project/default` when it names none), a listing of projects on
    // `project/*`. So each role below is allowed the actions it calls, on
    // the account's projects in the Region it calls, and no more.
    const mantleProjects = (region: string) =>
      `arn:${cdk.Aws.PARTITION}:bedrock-mantle:${region}:${cdk.Aws.ACCOUNT_ID}:project/*`;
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
    // Made with metering on, and kept by the detach step: there the gateway
    // no longer admits it (AllowedClients below), and it stays only because
    // its id is an export the deployed Metering stack reads.
    if (props.metering || props.meteringDetach) {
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
      if (!props.metering) {
        // The name CDK gave the reference when the Metering stack read it.
        this.exportValue(this.canaryClient.userPoolClientId);
      }
    }
    // ── The served check's client and group (opt-in, servedCheck=on) ───────
    // A client of the check's own, admitted by the gateway in every state of
    // the metering setting, so the check outlives the module. Like the
    // canaries' client it offers one flow, ADMIN_USER_PASSWORD_AUTH, served
    // only through AdminInitiateAuth (a SigV4 call that needs that action on
    // this pool, which the check's function holds): no public flow, no
    // Managed Login, no secret to keep (infra/test/sign-in-surface.test.ts
    // holds every client the gateway trusts to this).
    //
    // The group is the check's alone. Where the group check is on it is what
    // the check's user passes by (lib/gateway-settings.ts adds it to the
    // list); it is no role of the application (OAUTH_ALLOWED_ROLES) and no
    // cost-center group (config/metering-groups.json), so the user it holds
    // gets a model through the gateway and nothing else.
    let servedCheckClient: cognito.UserPoolClient | undefined;
    let servedCheckGroup: cognito.CfnUserPoolGroup | undefined;
    if (props.servedCheck) {
      servedCheckClient = new cognito.UserPoolClient(this, 'ServedCheckClient', {
        userPool: props.userPool,
        userPoolClientName: `${envPrefix}served-check`,
        generateSecret: false,
        authFlows: { adminUserPassword: true },
        disableOAuth: true,
        accessTokenValidity: cdk.Duration.minutes(60),
      });
      servedCheckGroup = new cognito.CfnUserPoolGroup(this, 'ServedCheckGroup', {
        userPoolId: props.userPool.userPoolId,
        groupName: SERVED_CHECK_GROUP,
        description: 'The served check\'s user: passes the inference gateway\'s group check. Not an application role.',
      });
    }
    if (props.metering) {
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
      // What the provisioner calls: it lists the projects (the listing
      // returns each project's tags, so ListTagsForResource is evaluated
      // with ListProjects), creates one with tags (TagResource is evaluated
      // with CreateProject; the API has no tagging endpoint of its own) and
      // archives it when the resource is deleted. Leaving out either tag
      // action refuses the call it goes with (403 access_denied).
      projectsFn.addToRolePolicy(new iam.PolicyStatement({
        actions: [
          'bedrock-mantle:ListProjects',
          'bedrock-mantle:ListTagsForResource',
          'bedrock-mantle:CreateProject',
          'bedrock-mantle:TagResource',
          'bedrock-mantle:ArchiveProject',
        ],
        resources: [mantleProjects(mantleRegion)],
      }));
      const projectsProvider = new cr.Provider(this, 'ProjectsProvider', {
        onEventHandler: projectsFn,
        // The provider's own function has a log group as well, which
        // expires events like every other function's.
        logRetention: logs.RetentionDays.ONE_MONTH,
      });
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
          `arn:${cdk.Aws.PARTITION}:dynamodb:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:table/${envPrefix}open-webui-metering`,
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
    // The target's connector calls bedrock-mantle as this role, in the
    // gateway's own Region; plain bedrock:* actions do not authorize those
    // calls. It makes two: the model list (ListModels: when the target takes
    // its list of models, and for a GET of /models the interceptor passes on)
    // and inference on every lane (CreateInference). With the metering module
    // on a request runs in its group's project, so the grant is on the
    // account's projects and not on `project/default` alone.
    gatewayRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-mantle:ListModels', 'bedrock-mantle:CreateInference'],
      resources: [mantleProjects(cdk.Aws.REGION)],
    }));
    if (props.metering) {
      // Metering counts a call at the model's standard rate, so with the
      // module on the role itself asks for no other service tier: inference
      // that names one (the condition key is present and is not `default`)
      // is denied. The interceptor already forwards every request asking for
      // standard (_hold_tier); this holds the same rule for a request that
      // reaches the model endpoint without that rewrite. A request that names
      // no tier, or `default`, is not matched. Written as "not default" and
      // not as a list of tiers, so that a tier named later is denied too.
      gatewayRole.addToPolicy(new iam.PolicyStatement({
        sid: 'StandardServiceTierOnly',
        effect: iam.Effect.DENY,
        actions: ['bedrock-mantle:CreateInference'],
        resources: ['*'],
        conditions: {
          StringNotEquals: { 'bedrock-mantle:ServiceTier': 'default' },
          Null: { 'bedrock-mantle:ServiceTier': 'false' },
        },
      }));
    }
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
            AllowedClients: [
              props.userPoolClient.userPoolClientId,
              ...(props.metering && this.canaryClient ? [this.canaryClient.userPoolClientId] : []),
              ...(servedCheckClient ? [servedCheckClient.userPoolClientId] : []),
            ],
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

    // ── Inference target (bedrock-mantle connector) ────────────────────────
    // The target's name is the prefix of every model id the gateway lists
    // (the interceptors' TARGET_PREFIX, the refresher's CONNECTOR_TARGET_NAME).
    // The description says whose the target is. A deployment made before the
    // target was this type had it from a custom resource, and must take the
    // release that hands it over before this one: here the create would find
    // the name in use and roll back (docs/UPGRADE_RUNBOOK.md, "The inference
    // target's hand-over").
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

      // What the refresher calls: the model list (ListModels) and one small
      // inference on each lane it probes (CreateInference).
      refresher.addToRolePolicy(new iam.PolicyStatement({
        actions: ['bedrock-mantle:ListModels', 'bedrock-mantle:CreateInference'],
        resources: [mantleProjects(mantleRegion)],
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

    // ── The served check (opt-in, servedCheck=on) ──────────────────────────
    // On a schedule: is a request the gateway admits answered by a model, on
    // each lane? (gateway/served-check/index.py.) It is here and not in the
    // Metering stack so that a deployment without the module, or one that is
    // taking it out, has it. It reads and writes no table and no bus.
    if (props.servedCheck && servedCheckClient && servedCheckGroup) {
      const password = new secretsmanager.Secret(this, 'ServedCheckPassword', {
        secretName: `open-webui/${envPrefix}served-check-password`,
        description: 'Password of the served check\'s user in the Cognito pool\'s own directory.',
        // The length the canaries' password has: lib/auth-settings.ts refuses
        // a passwordMinLength above it, and mfa=required, with the check on.
        generateSecretString: { excludePunctuation: false, passwordLength: CANARY_PASSWORD_LENGTH },
      });
      const fn = new lambda.Function(this, 'ServedCheck', {
        functionName: `${envPrefix}open-webui-served-check`,
        description: 'Served check: a scheduled request on each lane of the inference gateway, as a user of its own.',
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: 'index.handler',
        code: lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'gateway', 'served-check')),
        timeout: cdk.Duration.minutes(2),
        memorySize: 256,
        environment: {
          USER_POOL_ID: props.userPool.userPoolId,
          CLIENT_ID: servedCheckClient.userPoolClientId,
          PASSWORD_SECRET_ARN: password.secretArn,
          GATEWAY_URL: this.gatewayInferenceUrl,
          USERNAME: SERVED_CHECK_USERNAME,
          GROUP: SERVED_CHECK_GROUP,
          TARGET_PREFIX: `${INFERENCE_TARGET_NAME}/`,
          LANES: JSON.stringify(props.servedCheck.lanes),
          METRIC_NAMESPACE: SERVED_CHECK_NAMESPACE,
        },
        logRetention: logs.RetentionDays.ONE_MONTH,
      });
      // The group is there before the function can run.
      fn.node.addDependency(servedCheckGroup);
      password.grantRead(fn);
      fn.addToRolePolicy(new iam.PolicyStatement({
        // The check makes its own user, sets its password, puts it in the
        // check's group and signs it in. Cognito authorizes each of these on
        // the pool, not on a user or a group, so the statement can name
        // neither: this role could do the same to any user of the pool, as
        // the canaries' roles can. It holds no Amazon Bedrock action: the
        // model is called by the gateway's role, for the token.
        //
        // The pool's ARN is written from its id, which this stack reads
        // already: reading the ARN would make the Auth stack export it, and
        // an export is what a later servedCheck=off could not drop while
        // this stack still imports it.
        actions: ['cognito-idp:AdminGetUser', 'cognito-idp:AdminCreateUser',
                  'cognito-idp:AdminSetUserPassword', 'cognito-idp:AdminInitiateAuth',
                  'cognito-idp:AdminAddUserToGroup'],
        resources: [
          `arn:${cdk.Aws.PARTITION}:cognito-idp:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:userpool/${props.userPool.userPoolId}`,
        ],
      }));
      fn.addToRolePolicy(new iam.PolicyStatement({
        // PutMetricData takes no resource; the namespace is the bound.
        actions: ['cloudwatch:PutMetricData'],
        resources: ['*'],
        conditions: { StringEquals: { 'cloudwatch:namespace': SERVED_CHECK_NAMESPACE } },
      }));
      // A run that fails is not tried again: each try is a model call on
      // every lane, and the next run is the next reading. One failed run is
      // then one error of the function.
      fn.configureAsyncInvoke({ retryAttempts: 0 });
      new events.Rule(this, 'ServedCheckSchedule', {
        description: 'Runs the served check.',
        schedule: events.Schedule.rate(cdk.Duration.minutes(SERVED_CHECK_RATE_MINUTES)),
        targets: [new targets.LambdaFunction(fn)],
      });

      // Two alarms, as the served canary has. They notify where the
      // deployment's other alarms do (alarmNotification, lib/alarm-notification.ts).
      const period = cdk.Duration.minutes(SERVED_CHECK_RATE_MINUTES);
      const alarmName = `${alarmNamePrefix(props.environmentPrefix)}-served-check`;
      new cloudwatch.Alarm(this, 'ServedCheckAlarm', {
        alarmName,
        alarmDescription: 'A run of the served check failed: on a lane, a request the gateway admits was not answered by a model. The log of the function names the lane, the status and the error code.',
        metric: new cloudwatch.Metric({
          namespace: SERVED_CHECK_NAMESPACE,
          metricName: SERVED_CHECK_METRICS.failure,
          statistic: 'Sum',
          period,
        }),
        threshold: 1,
        evaluationPeriods: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      });
      // The alarm above reads the failure metric alone and takes missing
      // data as healthy, so a check that stops running would read healthy
      // for ever. Every run that ends reports one of OK or Failure: neither
      // in two periods in a row is the check gone silent. Two, because a run
      // at the end of a period reports in the next. A new deployment is in
      // ALARM here until its first runs have reported.
      const reports = (metricName: string) => new cloudwatch.Metric({
        namespace: SERVED_CHECK_NAMESPACE, metricName, statistic: 'SampleCount', period,
      });
      new cloudwatch.Alarm(this, 'ServedCheckSilentAlarm', {
        alarmName: `${alarmName}-silent`,
        alarmDescription: 'The served check reported neither OK nor Failure in 2 periods: it is not running, or fails before it can write its metric.',
        metric: new cloudwatch.MathExpression({
          expression: 'FILL(ok, 0) + FILL(failure, 0)',
          label: 'served check reports',
          period,
          usingMetrics: {
            ok: reports(SERVED_CHECK_METRICS.ok),
            failure: reports(SERVED_CHECK_METRICS.failure),
          },
        }),
        comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
        threshold: 1,
        evaluationPeriods: 2,
        datapointsToAlarm: 2,
        treatMissingData: cloudwatch.TreatMissingData.BREACHING,
      });
      new cdk.CfnOutput(this, 'ServedCheckFunctionName', { value: fn.functionName });
    }
  }
}
