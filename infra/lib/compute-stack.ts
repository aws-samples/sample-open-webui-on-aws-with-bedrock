// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as elbv2 from 'aws-cdk-lib/aws-elasticloadbalancingv2';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as rds from 'aws-cdk-lib/aws-rds';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as acm from 'aws-cdk-lib/aws-certificatemanager';
import * as path from 'path';
import { Construct } from 'constructs';
import { Asset } from 'aws-cdk-lib/aws-s3-assets';
import { APP_CLIENT_SECRET_SERIAL_DEFAULT } from './app-client-secret-settings';
import { IMAGE_BY_DIGEST, checkedAppEnv, operatorDefaultsFor } from './app-settings';
import { appEdge } from './app-edge';
import { REDIS_APPLICATION_USER } from './data-settings';
import { alarmNamePrefix } from './alarm-notification';
import { guardDutyAgentPullStatements } from './guardduty-agent-pull';
import { DEFAULT_HEALTH_CHECK_GRACE_SECONDS, deploymentGateMinutes } from './service-settings';

/** The logical id of the Compute stack's AWS::ECS::TaskDefinition (see where it is set). */
export const TASK_DEFINITION_LOGICAL_ID = 'TaskDefB';

/**
 * The family of the task definition, by Compute stack name (bin/app.ts names
 * the three). Each is the name CDK gave from the path `<stack>/TaskDef`, which
 * existing deployments have revisions under.
 */
export const TASK_DEFINITION_FAMILIES: Record<string, string> = {
  'OpenWebUI-Compute': 'OpenWebUIComputeTaskDefD509BE51',
  'OpenWebUI-Dev-Compute': 'OpenWebUIDevComputeTaskDefF1B07D34',
  'OpenWebUI-Prod-Compute': 'OpenWebUIProdComputeTaskDefDF0D04F9',
};

/**
 * The family for a Compute stack. A stack under another name has no family
 * here and is refused: a new environment names its own, in the table above.
 */
export function taskDefinitionFamily(stackName: string): string {
  if (!Object.prototype.hasOwnProperty.call(TASK_DEFINITION_FAMILIES, stackName)) {
    throw new Error(
      `No task definition family for the stack "${stackName}". `
      + 'Add one to TASK_DEFINITION_FAMILIES (lib/compute-stack.ts): a name no other stack in the account and Region uses.',
    );
  }
  return TASK_DEFINITION_FAMILIES[stackName];
}

export interface ComputeStackProps extends cdk.StackProps {
  vpc: ec2.Vpc;
  ecsSecurityGroup: ec2.SecurityGroup;
  albSecurityGroup: ec2.SecurityGroup;
  auroraCluster: rds.DatabaseCluster;
  uploadBucket: s3.Bucket;
  redisEndpoint: string;
  /**
   * The password of the application's Redis user (the Data stack's, context
   * `redisAccessControl` at `optional` or `required`). Given, the task
   * signs in to Redis: REDIS_PASSWORD is a task secret and the command
   * composes both Redis URLs. Not given, the URLs are plain environment.
   */
  redisPassword?: secretsmanager.ISecret;
  userPool: cognito.UserPool;
  userPoolClient: cognito.UserPoolClient;
  userPoolDomainName: string;
  /**
   * The app client's secret, held by the Auth stack and set there by that
   * stack's function. The task definition's OAUTH_CLIENT_SECRET reads it.
   */
  appClientSecret: secretsmanager.ISecret;
  /**
   * The ARN of the Auth stack's function that sets the app client's secret
   * (auth/app-client-secret). This stack has it delete the client's earlier
   * secret once the service is steady.
   */
  appClientSecretFunctionArn: string;
  /**
   * Which value of the app client's secret this deployment is on, the
   * setting `appClientSecretSerial` (lib/app-client-secret-settings.ts): the
   * number the Auth stack is given. Not given: 1.
   */
  appClientSecretSerial?: number;
  /** Custom domain name (e.g., "oui.example.com"). If omitted, uses CloudFront default domain. */
  domainName?: string;
  /** ARN of an ACM certificate in us-east-1 for the custom domain. Required if domainName is set. */
  certificateArn?: string;
  /** Context `waf`: `on` puts a web ACL made by this stack on the distribution (lib/app-edge.ts). Default off. */
  waf?: string;
  /** Context `webAclArn`: an existing CloudFront web ACL for the distribution, instead of `waf=on`. */
  webAclArn?: string;
  /**
   * Context `edgeViewerRequestArn`: a Lambda@Edge function version of the
   * operator's own for the distribution's viewer requests. Unset: none.
   * Validated in lib/app-edge.ts, whatever JSON the config file holds.
   */
  edgeViewerRequestArn?: unknown;
  /**
   * Open WebUI container image, pinned by digest (`name@sha256:…`). Required:
   * there is no default, and a tag is refused. From `-c openWebuiImage=…` or
   * `openWebuiImage` in infra/deploy.config.json, where deploy.sh keeps it.
   *
   * The sample runs the upstream image completely unmodified — the Amazon
   * Bedrock integration is delivered at runtime as an Open WebUI pipe function +
   * OpenAI connections that point at the AgentCore inference gateway. No fork,
   * no patches, no image build.
   */
  openWebuiImage?: string;
  /**
   * Operator settings added to the task's environment (context `appEnv`).
   * Only the names in config/app-settings.json, never one the stack sets
   * itself and never a credential (lib/app-settings.ts).
   */
  appEnv?: unknown;
  cpu?: number;
  memoryLimitMiB?: number;
  ecsDesiredCount?: number;
  ecsMinCapacity?: number;
  ecsMaxCapacity?: number;
  enableAutoScaling?: boolean;
  /**
   * The service runs no task: desired count 0 and, where it scales, a minimum
   * of 0 (context `serviceStopped`, one run only; lib/service-settings.ts).
   * Not given: the counts above.
   */
  serviceStopped?: boolean;
  /**
   * Seconds after a task starts in which the service ignores the load
   * balancer's health checks (context or config `healthCheckGraceSeconds`).
   * The deployment gate's window follows it. Not given: 180.
   */
  healthCheckGraceSeconds?: number;
  /** Environment name for resource name prefixing (e.g., "dev", "prod"). Undefined for backward compat. */
  environmentPrefix?: string;
  /** AgentCore inference gateway base URL (…/inference), from the GatewayStack output. */
  gatewayInferenceUrl: string;
  /** Region whose bedrock-mantle endpoint backs the gateway (for the Claude pipe's discovery). */
  mantleRegion?: string;
  /**
   * Opt-in metering module wiring (docs/METERING.md). Absent (the default)
   * ⇒ nothing metering-related is added and the task definition is unchanged.
   */
  metering?: {
    /** EventBridge bus name the seeded filter publishes usage events to. */
    busName: string;
    /** Metering table name (the filter's read-only soft-warn snapshot). */
    tableName: string;
  };
}

export class ComputeStack extends cdk.Stack {
  public readonly ecsCluster: ecs.Cluster;
  public readonly fargateService: ecs.FargateService;
  public readonly alb: elbv2.ApplicationLoadBalancer;
  public readonly distribution: cloudfront.Distribution;
  /**
   * Gates ECS deployments and is not a page: the one alarm the deployment's
   * notification target is not added to (bin/app.ts).
   */
  public readonly deploymentGateAlarm: cloudwatch.Alarm;

  constructor(scope: Construct, id: string, props: ComputeStackProps) {
    super(scope, id, props);

    const {
      vpc, ecsSecurityGroup, albSecurityGroup, auroraCluster, uploadBucket,
      redisEndpoint, userPool, userPoolClient, userPoolDomainName,
    } = props;
    const cpu = props.cpu ?? 1024;
    const memoryLimitMiB = props.memoryLimitMiB ?? 2048;
    const envPrefix = props.environmentPrefix ? `${props.environmentPrefix}-` : '';
    // Stopped: no task, and no minimum that Service Auto Scaling could raise
    // the count back to. The maximum stays: the next deploy without the
    // switch changes the count and the minimum and nothing else.
    const serviceStopped = props.serviceStopped ?? false;
    const desiredCount = serviceStopped ? 0 : (props.ecsDesiredCount ?? 1);
    const minCapacity = serviceStopped ? 0 : (props.ecsMinCapacity ?? 1);
    const healthCheckGraceSeconds = props.healthCheckGraceSeconds ?? DEFAULT_HEALTH_CHECK_GRACE_SECONDS;
    const gateMinutes = deploymentGateMinutes(healthCheckGraceSeconds);
    const maxCapacity = props.ecsMaxCapacity ?? 10;
    const enableAutoScaling = props.enableAutoScaling ?? true;

    // =====================
    // Container Image — unmodified official Open WebUI, configurable via .env.
    // No Docker build anywhere; the Bedrock integration is seeded at runtime.
    // =====================
    const imageUri = props.openWebuiImage;
    if (!imageUri) {
      throw new Error(
        'No Open WebUI image given. Pass one pinned by digest: '
        + '-c openWebuiImage=ghcr.io/open-webui/open-webui@sha256:<digest> '
        + '(deploy.sh resolves a release tag to its digest and keeps it in infra/deploy.config.json).',
      );
    }
    if (!IMAGE_BY_DIGEST.test(imageUri)) {
      throw new Error(
        `openWebuiImage must be pinned by digest (name@sha256:<64 hex>), got "${imageUri}". `
        + 'A tag is resolved again at every task launch.',
      );
    }
    const containerImage = ecs.ContainerImage.fromRegistry(imageUri);
    const imageUriForOutput = imageUri;

    // =====================
    // Secrets Manager
    // =====================
    const webuiSecret = new secretsmanager.Secret(this, 'WebUISecretKey', {
      secretName: `open-webui/${envPrefix}webui-secret-key`,
      description: 'Secret key for Open WebUI JWT signing',
      generateSecretString: {
        secretStringTemplate: '{}',
        generateStringKey: 'WEBUI_SECRET_KEY',
        excludePunctuation: true,
        passwordLength: 64,
      },
    });

    // The app client's secret is not here: OAUTH_CLIENT_SECRET comes from the
    // Auth stack's secret (props.appClientSecret), and this stack holds no
    // copy of it (test/client-secret.test.ts).
    const appClientSecretSerial = String(props.appClientSecretSerial ?? APP_CLIENT_SECRET_SERIAL_DEFAULT);

    // =====================
    // ECS Cluster
    // =====================
    this.ecsCluster = new ecs.Cluster(this, 'OpenWebUICluster', {
      vpc,
      clusterName: `${envPrefix}open-webui-cluster`,
      // Container Insights at the level the cluster had: `enabled`, not the
      // enhanced observability level, which adds metrics and their charge.
      containerInsightsV2: ecs.ContainerInsights.ENABLED,
    });

    // =====================
    // Task Role
    // =====================
    const taskRole = new iam.Role(this, 'TaskRole', {
      assumedBy: new iam.ServicePrincipal('ecs-tasks.amazonaws.com'),
    });

    // The Claude pipe lists the models of bedrock-mantle with this role
    // (`GET /v1/models`, SigV4: Open WebUI asks a pipe for its models with no
    // user in the request), and that is the one bedrock-mantle call the
    // container makes with it. Inference goes through the gateway with the
    // user's own token. `bedrock-mantle` is an IAM service prefix of its own
    // (not `bedrock:`), and the Service Authorization Reference gives
    // `ListModels` the resource type `project`: the request is authorized on
    // the project it runs in, so the allow is on the account's projects in
    // the Region the pipe lists (MANTLE_REGION below).
    // The pipe's `SIGV4_FALLBACK` valve (off by default) would send inference
    // with this role; that is `bedrock-mantle:CreateInference`, which this
    // role is not given (docs/AWS_DEPLOYMENT_GUIDE.md, "Identity and permissions").
    taskRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock-mantle:ListModels'],
      resources: [
        `arn:${cdk.Aws.PARTITION}:bedrock-mantle:${props.mantleRegion ?? cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:project/*`,
      ],
    }));
    uploadBucket.grantReadWrite(taskRole);
    webuiSecret.grantRead(taskRole);
    // The task role reads no client secret: ECS injects OAUTH_CLIENT_SECRET
    // with the execution role, and nothing in the container fetches it.
    // It holds no CloudWatch Logs action either: the container's output
    // reaches the log group through the awslogs driver, which writes with the
    // execution role, and nothing in the container calls CloudWatch Logs.

    // =====================
    // Task Definition
    // =====================
    // The family is written out, per Compute stack, as the value CDK derived
    // from the construct path until now: a deployment keeps the family whose
    // revisions its service runs, whatever the construct is called later. The
    // three environments keep one family each, so two of them in one account
    // and Region never register revisions into each other's.
    const family = taskDefinitionFamily(this.stackName);
    // The construct id stays `TaskDef`: the execution role is its child, and
    // the revisions a service returns to on a failed deployment run as that
    // role, so the role must not be removed and made again.
    const taskDefinition = new ecs.FargateTaskDefinition(this, 'TaskDef', { family, cpu, memoryLimitMiB, taskRole });
    // The task definition alone has a logical id of its own. CloudFormation
    // replaces an AWS::ECS::TaskDefinition on almost any change, and refuses
    // every replacement in an update made with rollback off. Under a new
    // logical id with the same family the update is an addition (the next
    // revision of the family) and a removal (the revision the stack made
    // before, which the service no longer runs), and the service's circuit
    // breaker still returns it to the revision it ran if the new one does not
    // start. Changing this id again does the same once more.
    (taskDefinition.node.defaultChild as ecs.CfnTaskDefinition).overrideLogicalId(TASK_DEFINITION_LOGICAL_ID);

    const logGroup = new logs.LogGroup(this, 'LogGroup', {
      logGroupName: `/ecs/${envPrefix}open-webui`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    // Bedrock integration is delivered at container start: the seeder downloads
    // the Claude pipe + its installer (python + boto3 are already in the
    // official image) and runs it in the background. The installer waits for
    // the required database tables, then upserts the pipe function and the two
    // OpenAI connections (chat_completions + responses) that point at the
    // gateway. Idempotent; never blocks or crashes app start.
    const pipeAsset = new Asset(this, 'ClaudePipeAsset', {
      path: path.join(__dirname, '..', '..', 'pipe', 'gateway_anthropic_pipe.py'),
    });
    const seedAsset = new Asset(this, 'SeedAsset', {
      path: path.join(__dirname, '..', '..', 'pipe', 'seed.py'),
    });
    pipeAsset.grantRead(taskRole);
    seedAsset.grantRead(taskRole);
    let pipeBootstrap =
      `(python -c "import boto3; s3 = boto3.client('s3'); ` +
      `s3.download_file('${pipeAsset.s3BucketName}', '${pipeAsset.s3ObjectKey}', '/tmp/gateway_anthropic_pipe.py'); ` +
      `s3.download_file('${seedAsset.s3BucketName}', '${seedAsset.s3ObjectKey}', '/tmp/seed.py')" && ` +
      `(python /tmp/seed.py >/proc/1/fd/1 2>&1 &)) ; `;

    // Opt-in metering module: deliver + seed the usage-metering filter the same
    // way (own assets + own seeder; this branch is absent when metering is
    // disabled). Only reached when props.metering is set.
    if (props.metering) {
      const meterFilterAsset = new Asset(this, 'MeteringFilterAsset', {
        path: path.join(__dirname, '..', '..', 'pipe', 'metering_filter.py'),
      });
      const meterSeedAsset = new Asset(this, 'MeteringSeedAsset', {
        path: path.join(__dirname, '..', '..', 'pipe', 'metering_seed.py'),
      });
      meterFilterAsset.grantRead(taskRole);
      meterSeedAsset.grantRead(taskRole);
      pipeBootstrap +=
        `(python -c "import boto3; s3 = boto3.client('s3'); ` +
        `s3.download_file('${meterFilterAsset.s3BucketName}', '${meterFilterAsset.s3ObjectKey}', '/tmp/metering_filter.py'); ` +
        `s3.download_file('${meterSeedAsset.s3BucketName}', '${meterSeedAsset.s3ObjectKey}', '/tmp/metering_seed.py')" && ` +
        `(python /tmp/metering_seed.py >/proc/1/fd/1 2>&1 &)) ; `;
      // The filter publishes usage events and reads its own soft-warn snapshot.
      taskRole.addToPolicy(new iam.PolicyStatement({
        actions: ['events:PutEvents'],
        resources: [`arn:${cdk.Aws.PARTITION}:events:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:event-bus/${props.metering.busName}`],
      }));
      taskRole.addToPolicy(new iam.PolicyStatement({
        actions: ['dynamodb:GetItem'],
        resources: [`arn:${cdk.Aws.PARTITION}:dynamodb:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:table/${props.metering.tableName}`],
      }));
    }

    // With a Redis password (props.redisPassword) the two Redis URLs are
    // composed here, as DATABASE_URL is: the password is the task secret
    // REDIS_PASSWORD and no URL that holds it is in the task definition.
    // The password is letters and digits (data-stack.ts), so it needs no
    // URL-encoding. Without one this is empty and the command is unchanged.
    const redisUrlsFromPassword = props.redisPassword
      ? `export REDIS_URL="rediss://${REDIS_APPLICATION_USER}:\${REDIS_PASSWORD}@${redisEndpoint}:6379" && `
        + 'export WEBSOCKET_REDIS_URL="${REDIS_URL}/0" && '
      : '';

    taskDefinition.addContainer('OpenWebUI', {
      image: containerImage,
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: 'open-webui', logGroup }),
      portMappings: [{ containerPort: 8080, protocol: ecs.Protocol.TCP }],
      // A task reads OAUTH_CLIENT_SECRET when it starts. The Auth stack
      // writes a new value under the same ARN, which alone changes nothing
      // here; the serial does, so that a deployment with a new value is a
      // new task definition and the service replaces its tasks. The label is
      // a number, not the value, and the application does not read it.
      dockerLabels: { 'open-webui.app-client-secret-serial': appClientSecretSerial },
      // The official image's start.sh ships unpatched, so DATABASE_URL is
      // composed here from the component vars + the Secrets-Manager-injected
      // password rather than baked into the image. The generated password is
      // URL-safe (see data-stack.ts excludeCharacters).
      command: ['/bin/sh', '-lc',
        'export DATABASE_URL="postgresql://${DATABASE_USER}:${DATABASE_PASSWORD}@${DATABASE_HOST}:${DATABASE_PORT}/${DATABASE_NAME}" && ' +
        redisUrlsFromPassword +
        pipeBootstrap +
        'exec bash start.sh'],
      environment: this.withAppEnv(props.appEnv, {
        // The application's own address: the custom domain, else the
        // distribution's name, read from the resource in this stack.
        WEBUI_URL: cdk.Lazy.string({
          produce: () => `https://${props.domainName ?? this.distribution.distributionDomainName}`,
        }),
        PORT: '8080',
        STORAGE_PROVIDER: 's3',
        S3_BUCKET_NAME: uploadBucket.bucketName,
        S3_REGION_NAME: cdk.Aws.REGION,
        DATABASE_HOST: auroraCluster.clusterEndpoint.hostname,
        DATABASE_PORT: '5432',
        DATABASE_NAME: 'openwebui',
        DATABASE_USER: 'postgres',
        ...(props.redisPassword ? {} : { REDIS_URL: `rediss://${redisEndpoint}:6379` }),
        // WebSocket / Socket.IO. CloudFront supports WebSocket over VPC origins
        // (GA 2026-05-01), and Open WebUI defaults ENABLE_WEBSOCKET_SUPPORT to
        // 'True' when unset — so the live tasks have ALREADY been serving
        // websocket-only transport (polling is rejected). Pin it explicitly so
        // realtime can't silently break on an upstream default change or an
        // accidental flip: the SPA uses websocket-only transport when WS is on,
        // with no polling fallback (src/routes/+layout.svelte).
        ENABLE_WEBSOCKET_SUPPORT: 'true',
        // Share Socket.IO state across tasks via the Redis manager. Without this
        // (WEBSOCKET_MANAGER defaults to empty) each task keeps session/room
        // state in-process, so any scale-out beyond a single task breaks realtime
        // (missed events, broken event_call round-trips) unless ALB stickiness is
        // also enabled. Prod runs autoscaling up to 10 tasks, so the manager is
        // required, not optional. Redis (ElastiCache) is already provisioned.
        WEBSOCKET_MANAGER: 'redis',
        ...(props.redisPassword ? {} : { WEBSOCKET_REDIS_URL: `rediss://${redisEndpoint}:6379/0` }),
        // OIDC/OAuth — Cognito as standard OIDC provider
        ENABLE_OAUTH_SIGNUP: 'true',
        OAUTH_CLIENT_ID: userPoolClient.userPoolClientId,
        OPENID_PROVIDER_URL: `https://cognito-idp.${cdk.Aws.REGION}.amazonaws.com/${userPool.userPoolId}/.well-known/openid-configuration`,
        OAUTH_PROVIDER_NAME: 'Amazon Cognito',
        OAUTH_SCOPES: 'openid email profile',
        OPENID_REDIRECT_URI: cdk.Lazy.string({
          produce: () => props.domainName
            ? `https://${props.domainName}/oauth/oidc/callback`
            : `https://${this.distribution.distributionDomainName}/oauth/oidc/callback`,
        }),
        ENABLE_OAUTH_PERSISTENT_CONFIG: 'false',
        OAUTH_USERNAME_CLAIM: 'email',
        ENABLE_OAUTH_ROLE_MANAGEMENT: 'true',
        OAUTH_ROLES_CLAIM: 'cognito:groups',
        OAUTH_ADMIN_ROLES: 'admin,webui-admins,admins',
        OAUTH_ALLOWED_ROLES: 'admin,webui-admins,admins,user,power-users,basic-users',
        ENABLE_OAUTH_GROUP_MANAGEMENT: 'true',
        OAUTH_GROUP_CLAIM: 'cognito:groups',
        ENABLE_OAUTH_GROUP_CREATION: 'true',
        OAUTH_MERGE_ACCOUNTS_BY_EMAIL: 'true',
        WEBUI_AUTH_SIGNOUT_REDIRECT_URL: cdk.Lazy.string({
          produce: () => {
            const appHost = props.domainName ?? this.distribution.distributionDomainName;
            return `https://${userPoolDomainName}/logout?client_id=${userPoolClient.userPoolClientId}&logout_uri=https://${appHost}/auth`;
          },
        }),
        OPENID_END_SESSION_ENDPOINT: cdk.Lazy.string({
          produce: () => {
            const appHost = props.domainName ?? this.distribution.distributionDomainName;
            return `https://${userPoolDomainName}/logout?client_id=${userPoolClient.userPoolClientId}&logout_uri=https://${appHost}/auth`;
          },
        }),
        ENABLE_OLLAMA_API: 'false',
        // The Bedrock inference gateway (…/inference) and the region whose
        // bedrock-mantle catalog it fronts. Read by the seeder to configure the
        // OpenAI connections + the Claude pipe. Not consumed by upstream itself.
        GATEWAY_INFERENCE_URL: props.gatewayInferenceUrl,
        MANTLE_REGION: props.mantleRegion ?? cdk.Aws.REGION,
        // Opt-in metering module (docs/METERING.md): read by metering_seed.py
        // and the seeded filter. Spread ⇒ ZERO env delta when metering is off.
        ...(props.metering
          ? {
              METERING_ENABLED: 'true',
              METERING_BUS: props.metering.busName,
              METERING_TABLE: props.metering.tableName,
              METERING_REGION: cdk.Aws.REGION,
            }
          : {}),
        // Single-SSO deployment — skip Open WebUI's local login form and go
        // straight to the Cognito hosted UI. Auto-redirect only fires when the
        // local login form is disabled (auth/+page.svelte gates on
        // enable_login_form === false), so the two flags travel together.
        // Local-auth escape hatch remains /auth?form=1 (renders the form even
        // with ENABLE_LOGIN_FORM=false and suppresses the redirect).
        OAUTH_AUTO_REDIRECT: 'true',
        ENABLE_LOGIN_FORM: 'false',
        // Sign-in stays on. With WEBUI_AUTH off the application signs every
        // visitor in as an administrator, and on a database that already has
        // users it refuses sign-in. Fixed here so no operator setting can
        // change it.
        WEBUI_AUTH: 'true',
        // Open WebUI's own JSON code stays on Python's json module. With
        // ENABLE_ORJSON on (the image's default from v0.12.0; off at v0.11.3)
        // the orjson library parses every request body and renders every JSON
        // response, and the release Open WebUI pins (3.11.9, read at v0.11.3,
        // v0.12.0, v0.13.5 and v0.14.0) is in the range of four advisories
        // that have no fixed release: PYSEC-2026-4403, PYSEC-2026-4404,
        // PYSEC-2026-4405 and PYSEC-2026-4406. Fixed here so no operator
        // setting can turn it on.
        // It goes back to the application's default once an orjson release
        // fixes all four and the Open WebUI release deployed pins that one.
        // What it does not cover: docs/AWS_DEPLOYMENT_GUIDE.md, "Select the
        // upstream image behavior".
        ENABLE_ORJSON: 'false',
        // Encrypt tool/function valve values at rest (Fernet keyed off
        // WEBUI_SECRET_KEY). Existing plaintext valve rows stay readable
        // (decrypt_valves passes dicts through) and encrypt on next save.
        ENABLE_VALVE_ENCRYPTION: 'true',
        // Store vectors in Aurora pgvector instead of the default on-container
        // Chroma (DATA_DIR has no durable volume, so it is wiped on every task
        // restart). PGVECTOR_DB_URL defaults to DATABASE_URL;
        // PGVECTOR_CREATE_EXTENSION defaults true and the app connects as the
        // admin user, so first boot creates the extension.
        VECTOR_DB: 'pgvector',
      }),
      secrets: {
        WEBUI_SECRET_KEY: ecs.Secret.fromSecretsManager(webuiSecret, 'WEBUI_SECRET_KEY'),
        OAUTH_CLIENT_SECRET: ecs.Secret.fromSecretsManager(props.appClientSecret),
        DATABASE_PASSWORD: ecs.Secret.fromSecretsManager(auroraCluster.secret!, 'password'),
        ...(props.redisPassword
          ? { REDIS_PASSWORD: ecs.Secret.fromSecretsManager(props.redisPassword) }
          : {}),
      },
      healthCheck: {
        command: ['CMD-SHELL', 'curl -f http://localhost:8080/health || exit 1'],
        interval: cdk.Duration.seconds(30),
        timeout: cdk.Duration.seconds(5),
        retries: 3,
        startPeriod: cdk.Duration.seconds(60),
      },
    });

    // Keep the execution role's READ on the Aurora secret explicit: rollback
    // task-definition revisions that still declare the secret fail at
    // provisioning if the role loses the grant.
    auroraCluster.secret!.grantRead(taskDefinition.executionRole!);
    // The read of the Auth stack's app client secret is granted by the
    // `secrets` entry itself.

    // The pull of the GuardDuty Runtime Monitoring agent, which GuardDuty adds
    // to the task where the account has it on (lib/guardduty-agent-pull.ts).
    const executionRole = taskDefinition.executionRole!;
    for (const statement of guardDutyAgentPullStatements(this)) executionRole.addToPrincipalPolicy(statement);

    // =====================
    // Internal ALB (private subnets — not internet-facing)
    // CloudFront connects via VPC origin
    // =====================
    this.alb = new elbv2.ApplicationLoadBalancer(this, 'ALB', {
      vpc,
      internetFacing: false,
      securityGroup: albSecurityGroup,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      // Raise the idle timeout well above Socket.IO's ping interval (~25s) and
      // typical long-generation gaps so neither the WebSocket nor any SSE/long
      // request is reset mid-stream. The default 60s is tight for idle sockets
      // and long model generations.
      idleTimeout: cdk.Duration.seconds(3600),
    });

    // =====================
    // ECS Service
    // =====================
    this.fargateService = new ecs.FargateService(this, 'FargateService', {
      cluster: this.ecsCluster,
      taskDefinition,
      desiredCount: desiredCount,
      securityGroups: [ecsSecurityGroup],
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      assignPublicIp: false,
      // 180s grace: first task on a new image digest needs time to pull the
      // ~2-3 GB container (cold ECR cache) and warm up the ML models loaded
      // during container startup before /health can respond reliably. A
      // release whose database migration takes longer sets
      // `healthCheckGraceSeconds` (docs/UPGRADE_RUNBOOK.md): past the grace
      // the service stops a task whose target is not healthy yet, in the
      // middle of the migration.
      healthCheckGracePeriod: cdk.Duration.seconds(healthCheckGraceSeconds),
      // Automatic rollback to the previous task definition if the new
      // deployment fails to stabilize. Prevents the service from getting
      // stuck after a bad image or bad task definition revision.
      circuitBreaker: { rollback: true },
      // 2026-07-01 incident hardening: a deployment isn't "done" the moment
      // one task passes ELB checks — hold it for a bake window so a task that
      // boots, registers, then crash-loops (the IAM fe_sendauth mode) flips
      // the deployment to FAILED+rollback instead of COMPLETED followed by
      // 20+ minutes of churn.
      bakeTime: cdk.Duration.minutes(5),
    });

    // The first task starts only once the execution role holds everything
    // above. CloudFormation otherwise orders the service after the role but
    // not after the role's policy, and a task started in between cannot read
    // its secrets or pull the GuardDuty agent. The dependency is on the
    // service's construct, so its scaling target and policies carry it too.
    this.fargateService.node.addDependency(executionRole);

    // The app client's earlier secret goes once no task uses it. The Auth
    // stack's function adds a second secret to the client and leaves the
    // first, so that the tasks running then keep signing people in. This
    // resource comes after the service: CloudFormation reaches it when the
    // service is steady on the task definition above, whose tasks started
    // with the new value, and the function then deletes every secret of the
    // client but the one the Secrets Manager secret holds. It runs when the
    // resource is created and when the serial changes, and at no other
    // deployment. Its properties name the client and the secret, never a
    // value, and it has no attribute.
    const earlierSecretRetired = new cdk.CustomResource(this, 'AppClientEarlierSecretRetired', {
      resourceType: 'Custom::AppClientEarlierSecretRetired',
      serviceToken: props.appClientSecretFunctionArn,
      serviceTimeout: cdk.Duration.minutes(10),
      properties: {
        Action: 'retire',
        Serial: appClientSecretSerial,
        UserPoolId: props.userPool.userPoolId,
        ClientId: props.userPoolClient.userPoolClientId,
        SecretArn: props.appClientSecret.secretArn,
      },
    });
    earlierSecretRetired.node.addDependency(this.fargateService);

    const targetGroup = new elbv2.ApplicationTargetGroup(this, 'TargetGroup', {
      vpc,
      port: 8080,
      protocol: elbv2.ApplicationProtocol.HTTP,
      targetType: elbv2.TargetType.IP,
      healthCheck: { path: '/health', healthyHttpCodes: '200', interval: cdk.Duration.seconds(30), timeout: cdk.Duration.seconds(5) },
    });

    this.fargateService.attachToApplicationTargetGroup(targetGroup);

    // open: false. The default adds "0.0.0.0/0 on port 80" to the load
    // balancer's security group, beside the rule the Network stack wrote for
    // CloudFront's origin-facing prefix list: the load balancer is internal,
    // so that opened it to everything that can route to the VPC.
    this.alb.addListener('HTTPListener', {
      port: 80,
      open: false,
      defaultAction: elbv2.ListenerAction.forward([targetGroup]),
    });

    // 2026-07-01 incident hardening: alarm-gated deployments. Zero healthy
    // targets for a sustained window during a deployment (+ bake) triggers
    // rollback, catching the mode the circuit breaker is slow on: a task that
    // boots, registers, then stops serving.
    //
    // The window and the missing-data treatment are load-bearing, not taste.
    // This alarm is armed by ECS for the whole deployment, including the cold
    // start, and HealthyHostCount is "reported if there are registered
    // targets" — so a first create sees NO datapoints until the task's IP
    // registers, then a run of real `0` datapoints until the target passes the
    // ELB health checks. An earlier revision used 2x1min with
    // treatMissingData: BREACHING, which made the alarm self-trip ~2 minutes
    // after creation on an empty target group and failed every create-from-
    // nothing deploy ("ECS Deployment Alarm Detected") while the first task was
    // still pulling the image — the rollback then cancelled the in-flight
    // CloudFront VPC origin mid-CRUD and left the stack ROLLBACK_FAILED.
    //
    // So the window must exceed a worst-case cold start, and missing data must
    // not breach:
    //   image pull (~2-3 GB from ghcr over NAT, cold)            up to ~4 min
    //   Open WebUI first boot (migrations, pgvector, warmup)     up to ~4 min
    //   5 consecutive passing ELB checks at 30s (ALB default)         2.5 min
    //   ------------------------------------------------------------------
    //   worst-case time to first healthy target                      ~10 min
    // 15 consecutive breaching minutes leaves headroom on top of that while
    // still failing a deployment that never produces a healthy target. The
    // cost is a correspondingly longer ECS alarm-monitoring window (ECS derives
    // it from period x evaluationPeriods), which is the intended trade: a
    // spurious rollback here is far more expensive than a slow one.
    //
    // The 15 minutes are for the default grace. A longer grace is asked for
    // because a migration is expected to take that long, and the registered
    // target publishes 0 for every minute of it: the window is the larger of
    // 15 and the grace in minutes plus 5 (lib/service-settings.ts), so the
    // gate never rolls back a migration the grace allows.
    //
    // That trade also means this is a deployment gate, not a fast outage page —
    // it has no alarm action. A page wants a short window on a metric that a
    // starting task cannot breach, so give it its own alarm rather than
    // re-tightening this one.
    //
    // (Must come after the listener attaches the target group to the ALB, or
    // metricHealthyHostCount() throws TargetGroupNeedsAttachedLoad at synth.)
    this.deploymentGateAlarm = targetGroup
      .metricHealthyHostCount({ period: cdk.Duration.minutes(1), statistic: 'Minimum' })
      .createAlarm(this, 'HealthyHostAlarm', {
        alarmName: `${props.environmentPrefix ?? 'owui'}-open-webui-no-healthy-hosts`,
        alarmDescription:
          `No healthy Open WebUI targets behind the internal ALB for ${gateMinutes} consecutive minutes. `
          + 'Gates ECS deployments (rollback on alarm). Sized to tolerate a cold start: '
          + 'image pull + first boot + the ELB healthy-threshold ramp.',
        threshold: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
        evaluationPeriods: gateMinutes,
        datapointsToAlarm: gateMinutes,
        // An empty target group publishes no datapoints at all. That is a
        // not-yet-started service, not an outage — treating it as breaching is
        // what broke create.
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      });
    this.fargateService.enableDeploymentAlarms([this.deploymentGateAlarm.alarmName], {
      behavior: ecs.AlarmBehavior.ROLLBACK_ON_ALARM,
    });

    // The page the comment above asks for: HTTP 5xx at the load balancer.
    // Two counts added up, because they are the two halves of "the
    // application is failing requests": the 5xx a task answered
    // (HTTPCode_Target_5XX_Count) and the 502, 503 and 504 the load balancer
    // answers itself when a task closes the connection, times out or none is
    // healthy (HTTPCode_ELB_5XX_Count). Without the second, an application
    // that is down altogether would notify nobody.
    //
    // A starting task cannot breach it: both metrics count answers to
    // requests, and the deployment gate above is what watches a start.
    //
    // Threshold: 10 or more in each of two consecutive 5-minute periods. One
    // failed request, or the few a task replacement cuts off, is not news;
    // ten in five minutes, twice running, is a fault that has lasted ten
    // minutes at any size of deployment. A busy deployment that answers a
    // steady trickle of 5xx should raise the number rather than widen the
    // window. Each count is filled with 0 where it has no datapoint, so the
    // sum exists when only one of the two was published. With no requests
    // at all there is nothing to count, and missing data does not breach: an
    // idle deployment is not in ALARM.
    const fiveMinutes = cdk.Duration.minutes(5);
    new cloudwatch.Alarm(this, 'Http5xxAlarm', {
      alarmName: `${alarmNamePrefix(props.environmentPrefix)}-5xx`,
      alarmDescription:
        'Open WebUI answered 10 or more requests with HTTP 5xx in each of two consecutive 5-minute periods, '
        + 'counted at the internal load balancer: errors from the tasks, and the 502, 503 and 504 the load '
        + 'balancer returns when a task fails to answer or none is healthy. '
        + `Read the task log (/ecs/${envPrefix}open-webui) and the target group's health.`,
      metric: new cloudwatch.MathExpression({
        expression: 'FILL(target5xx, 0) + FILL(elb5xx, 0)',
        label: 'HTTP 5xx at the load balancer',
        period: fiveMinutes,
        usingMetrics: {
          target5xx: this.alb.metrics.httpCodeTarget(elbv2.HttpCodeTarget.TARGET_5XX_COUNT, {
            statistic: 'Sum', period: fiveMinutes,
          }),
          elb5xx: this.alb.metrics.httpCodeElb(elbv2.HttpCodeElb.ELB_5XX_COUNT, {
            statistic: 'Sum', period: fiveMinutes,
          }),
        },
      }),
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      threshold: 10,
      evaluationPeriods: 2,
      datapointsToAlarm: 2,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // =====================
    // CloudFront with VPC Origin (connects to internal ALB)
    // =====================
    const vpcOriginResource = new cloudfront.VpcOrigin(this, 'VpcOrigin', {
      endpoint: cloudfront.VpcOriginEndpoint.applicationLoadBalancer(this.alb),
      protocolPolicy: cloudfront.OriginProtocolPolicy.HTTP_ONLY,
    });

    const vpcOrigin = origins.VpcOrigin.withVpcOrigin(vpcOriginResource);

    // Response headers, access log, the optional web ACL, the optional
    // viewer-request function, and the TLS floor for a custom domain.
    const edge = appEdge(this, {
      waf: props.waf,
      webAclArn: props.webAclArn,
      edgeViewerRequestArn: props.edgeViewerRequestArn,
    });

    const distributionProps: cloudfront.DistributionProps = {
      defaultBehavior: {
        origin: vpcOrigin,
        viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
        cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
        originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER,
        responseHeadersPolicy: edge.responseHeadersPolicy,
        ...(edge.edgeLambdas ? { edgeLambdas: edge.edgeLambdas } : {}),
      },
      ...edge.distribution,
      ...(props.domainName && props.certificateArn
        ? {
            domainNames: [props.domainName],
            certificate: acm.Certificate.fromCertificateArn(this, 'Certificate', props.certificateArn),
            minimumProtocolVersion: edge.minimumProtocolVersion,
          }
        : {}),
    };

    this.distribution = new cloudfront.Distribution(this, 'Distribution', distributionProps);

    // =====================
    // Auto Scaling
    // =====================
    if (enableAutoScaling) {
      const scaling = this.fargateService.autoScaleTaskCount({ minCapacity: minCapacity, maxCapacity: maxCapacity });
      scaling.scaleOnCpuUtilization('CpuScaling', { targetUtilizationPercent: 70, scaleInCooldown: cdk.Duration.seconds(300), scaleOutCooldown: cdk.Duration.seconds(60) });
      scaling.scaleOnMemoryUtilization('MemoryScaling', { targetUtilizationPercent: 80, scaleInCooldown: cdk.Duration.seconds(300), scaleOutCooldown: cdk.Duration.seconds(60) });
    }

    // =====================
    // Outputs
    // =====================
    new cdk.CfnOutput(this, 'DistributionDomainName', { value: this.distribution.distributionDomainName });
    new cdk.CfnOutput(this, 'DistributionId', { value: this.distribution.distributionId });
    new cdk.CfnOutput(this, 'AppUrl', {
      value: props.domainName ? `https://${props.domainName}` : `https://${this.distribution.distributionDomainName}`,
    });
    new cdk.CfnOutput(this, 'AppImageUri', {
      value: imageUriForOutput,
      description: 'Container image URI deployed to ECS',
    });
    new cdk.CfnOutput(this, 'ServiceName', { value: this.fargateService.serviceName });
  }

  /**
   * The stack's own environment, the operator's checked settings, then the
   * default of each operator setting that has one and was not given
   * or was given empty (DEFAULT_USER_ROLE=pending). The defaults come last,
   * so a deployment whose `appEnv` already names them keeps its task
   * definition as it was.
   */
  private withAppEnv(appEnv: unknown, stackEnvironment: Record<string, string>): Record<string, string> {
    const operator = checkedAppEnv(appEnv, stackEnvironment);
    return { ...stackEnvironment, ...operator, ...operatorDefaultsFor(operator) };
  }
}
