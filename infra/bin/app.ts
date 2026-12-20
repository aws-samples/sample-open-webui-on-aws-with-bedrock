#!/usr/bin/env node
// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import 'source-map-support/register';
import * as cdk from 'aws-cdk-lib';
import * as fs from 'fs';
import * as path from 'path';
import { NetworkStack } from '../lib/network-stack';
import { DataStack } from '../lib/data-stack';
import { AuthStack } from '../lib/auth-stack';
import { GatewayStack } from '../lib/gateway-stack';
import { ComputeStack } from '../lib/compute-stack';
import { MeteringStack } from '../lib/metering-stack';
import { absent, checkedDataSettings } from '../lib/data-settings';
import { checkedNetworkSettings } from '../lib/network-settings';
import { checkDefaultUserRole, checkedGatewaySettings, permittedGroups } from '../lib/gateway-settings';
import { checkedTerminationProtection, protectStacks } from '../lib/stack-settings';
import { checkedHealthCheckGraceSeconds, checkedServiceStopped } from '../lib/service-settings';
import { checkedAuthSettings } from '../lib/auth-settings';
import { checkedAppClientSecretSerial } from '../lib/app-client-secret-settings';
import { checkedAdminApiSettings } from '../lib/admin-api-settings';
import { checkedAppClientIdentityProviders } from '../lib/app-client-settings';
import { checkedCommandLineClient } from '../lib/command-line-client-settings';
import { checkedServedCanaryLanes } from '../lib/served-canary-settings';
import { checkedServedCheck } from '../lib/served-check-settings';
import { NotifyAlarms, alarmTopicArn, checkedAlarmNotification } from '../lib/alarm-notification';
import { EnvironmentConfig, getDevConfig, getProdConfig } from '../lib/environment-config';

const app = new cdk.App();

// Target environment: the CDK CLI's defaults (the caller's credentials and
// region). `-c account=… -c region=…` pin it instead, so that a synth for a
// placeholder environment needs no credentials and does not depend on the
// shell (`npm run synth:offline`). deploy.sh passes neither.
const account = (app.node.tryGetContext('account') as string | undefined)
  ?? process.env.CDK_DEFAULT_ACCOUNT;
const env = {
  account,
  region: (app.node.tryGetContext('region') as string | undefined)
    || process.env.CDK_DEFAULT_REGION || 'us-east-1',
};

// Load persistent deployment config (written by deploy.sh)
// CLI context overrides file values, file values override defaults.
// `-c deployConfig=<path>` names another file; one that does not exist is an
// empty config (the tests use this, so that a developer's own file is not read).
const configPath = (app.node.tryGetContext('deployConfig') as string | undefined)
  || path.join(__dirname, '..', 'deploy.config.json');
let fileConfig: Record<string, any> = {};
if (fs.existsSync(configPath)) {
  fileConfig = JSON.parse(fs.readFileSync(configPath, 'utf-8'));
}

function getConfig(key: string): string | undefined {
  return app.node.tryGetContext(key) || fileConfig[key] || undefined;
}

// Environment-aware configuration
const environment = app.node.tryGetContext('environment') as string | undefined;

// Opt-in metering module (docs/METERING.md). OFF unless -c metering=on
// (deploy.sh --metering). When off, nothing below references it and the base
// five stacks are unaffected.
//
// `detach` is the step between the two on a deployment that has the Metering
// stack (docs/METERING.md, "De-wire the module"). Every stack is what it is
// with metering off, and the Metering stack is not in the application, but
// the Auth and Gateway stacks keep the two exports that only the deployed
// Metering stack reads. CloudFormation refuses to delete an export a deployed
// stack imports, and those two stacks are updated before Compute, which reads
// the Metering stack in turn: without this step a deploy with metering off
// rolls back at the Auth stack, and the Metering stack cannot be deleted
// first. After it nothing reads the Metering stack, so it can be deleted, and
// the deploy with metering off then drops the two exports.
const meteringSetting = getConfig('metering') ?? 'off';
if (!['on', 'off', 'detach'].includes(meteringSetting)) {
  throw new Error(`metering must be on, off or detach, got ${JSON.stringify(meteringSetting)}.`);
}
const meteringEnabled = meteringSetting === 'on';
const meteringDetach = meteringSetting === 'detach';

// Self-registration in the Cognito pool. OFF unless -c selfSignUp=on
// (deploy.sh --self-signup): an administrator creates each account.
const selfSignUp = (getConfig('selfSignUp') ?? 'off') === 'on';

let envConfig: EnvironmentConfig | undefined;
if (environment === 'dev') {
  envConfig = getDevConfig();
} else if (environment === 'prod') {
  envConfig = getProdConfig();
}

// Stack name prefix: "OpenWebUI-Dev-" / "OpenWebUI-Prod-" / "OpenWebUI-" (default)
const prefix = envConfig ? `${envConfig.stackPrefix}-` : 'OpenWebUI-';

const envKey = envConfig?.environment; // "dev" | "prod" | undefined

// What belongs to one deployment: its address, image and settings. On the
// command line the plain key (`-c appHost=…`) is this run's deployment. In the
// config file a named environment has keys of its own (`devAppHost`,
// `prodOpenWebuiImage`, …) and does not take the plain ones: those are the
// default deployment's, and one deployment's domain, distribution or image is
// not another's.
function getDeploymentConfig(key: string): any {
  const scopedKey = envKey ? `${envKey}${key[0].toUpperCase()}${key.slice(1)}` : undefined;
  const fromContext = (scopedKey ? app.node.tryGetContext(scopedKey) : undefined)
    || app.node.tryGetContext(key);
  return fromContext || fileConfig[scopedKey ?? key] || undefined;
}

// Domain/cert: from config factory, then this deployment's config
const domainName: string | undefined = envConfig?.domainName ?? getDeploymentConfig('domainName');
const certificateArn: string | undefined = envConfig?.certificateArn ?? getDeploymentConfig('certificateArn');
if (domainName && !certificateArn) {
  // The distribution takes the alias only with a certificate; the callback
  // and WEBUI_URL would name a host the distribution does not serve.
  throw new Error(`domainName "${domainName}" needs certificateArn (an ACM certificate in us-east-1).`);
}
const appUrl = domainName ? `https://${domainName}` : undefined;

// The application's host when there is no custom domain: the distribution's
// own name (the Compute stack's DistributionDomainName output). The app
// client's callback needs it in the Auth stack, which is deployed before the
// distribution exists, so it comes from context: `-c appHost=<host>`, or
// `appHost` (`devAppHost`, `prodAppHost`) in infra/deploy.config.json, where
// deploy.sh keeps it. `devUrl` is the earlier name of the same setting.
const appHost: string | undefined = getDeploymentConfig('appHost')
  ?? (envKey ? app.node.tryGetContext('devUrl') : getConfig('devUrl'));
// Lower case, as the distribution's name is: the callback is compared exactly.
const HOST_NAME = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$/;
if (appHost !== undefined && !HOST_NAME.test(appHost)) {
  throw new Error(`appHost must be a lower-case host name without scheme, port or path, got "${appHost}".`);
}
const effectiveAppUrl = appUrl ?? (appHost ? `https://${appHost}` : undefined);

// No address at all is refused: the callback would be written as localhost,
// and on a deployment that already runs that breaks sign-in. The one case
// with no address yet is the first deploy of a deployment without a custom
// domain; it says so with `-c appHostPending=true` (context only, never from
// the config file) and is followed by a second deploy that carries appHost.
const appHostPending = app.node.tryGetContext('appHostPending') === 'true'
  || app.node.tryGetContext('appHostPending') === true;
if (!effectiveAppUrl && !appHostPending) {
  throw new Error(
    'No application address: set a custom domain (domainName and certificateArn), '
    + 'or pass the distribution\'s name with -c appHost=<host> '
    + '(the Compute stack\'s DistributionDomainName output). '
    + 'Only for the first deploy of a new deployment without a domain: -c appHostPending=true, '
    + 'then deploy again with -c appHost=<host>.',
  );
}

// Operator settings for the task (lib/app-settings.ts): an object in
// deploy.config.json, or JSON in `-c appEnv='{"WEBUI_NAME":"…"}'`.
function getAppEnv(): unknown {
  const value = getDeploymentConfig('appEnv');
  if (typeof value !== 'string') return value;
  try {
    return JSON.parse(value);
  } catch {
    throw new Error('appEnv is not valid JSON.');
  }
}

// Cognito domain prefix — must be unique per environment
const cognitoDomainPrefix = envConfig
  ? `open-webui-${envConfig.environment}-${account}`
  : `open-webui-${account}`;

// The data layer's settings (lib/data-settings.ts) and `alarmNotification`
// (lib/alarm-notification.ts), each one this deployment's own: context, or
// deploy.config.json under the same key
// (`devRedisFailover`, … for a named environment). Read with ?? and not ||:
// 0 is a value of redisSnapshotRetentionDays.
function getDataSetting(key: string): unknown {
  const scopedKey = envKey ? `${envKey}${key[0].toUpperCase()}${key.slice(1)}` : undefined;
  const candidates = [
    scopedKey ? app.node.tryGetContext(scopedKey) : undefined,
    app.node.tryGetContext(key),
    fileConfig[scopedKey ?? key],
  ];
  return candidates.find((value) => !absent(value));
}
const dataSettings = checkedDataSettings({
  auroraBackupRetentionDays: getDataSetting('auroraBackupRetentionDays'),
  redisSnapshotRetentionDays: getDataSetting('redisSnapshotRetentionDays'),
  redisSnapshotNode: getDataSetting('redisSnapshotNode'),
  redisFailover: getDataSetting('redisFailover'),
  redisAccessControl: getDataSetting('redisAccessControl'),
  redisPasswordSerial: getDataSetting('redisPasswordSerial'),
});

// Where every alarm of this deployment notifies (lib/alarm-notification.ts):
// an e-mail address, or the ARN of a topic the operator has. Not given, the
// alarms exist and notify nobody new.
const alarmNotification = checkedAlarmNotification(getDataSetting('alarmNotification'), env.region);

// The identity providers of the application's app client
// (lib/app-client-settings.ts): a JSON list of names, this deployment's own
// like the settings above. Not given, the client names the pool's own
// directory alone.
const appClientIdentityProviders = checkedAppClientIdentityProviders(
  getDataSetting('appClientIdentityProviders'),
);

// A second app client for a tool that signs a person in from a terminal
// (lib/command-line-client-settings.ts): `commandLineClientPort`, this
// deployment's own like the settings above. Not given, there is none.
const commandLineClient = checkedCommandLineClient(
  getDataSetting('commandLineClientPort'),
  appClientIdentityProviders,
);

// Network Stack. `natGateways` (lib/network-settings.ts) is this deployment's
// own, read like the data layer's settings.
const networkSettings = checkedNetworkSettings({ natGateways: getDataSetting('natGateways') });
const networkStack = new NetworkStack(app, `${prefix}Network`, {
  env,
  natGateways: networkSettings.natGateways,
});

// Data Stack
const dataStack = new DataStack(app, `${prefix}Data`, {
  env,
  vpc: networkStack.vpc,
  ecsSecurityGroup: networkStack.ecsSecurityGroup,
  auroraMinCapacity: envConfig?.auroraMinCapacity,
  auroraMaxCapacity: envConfig?.auroraMaxCapacity,
  auroraDeletionProtection: envConfig?.auroraDeletionProtection,
  auroraBackupRetentionDays: dataSettings.auroraBackupRetentionDays,
  redisSnapshotRetentionDays: dataSettings.redisSnapshotRetentionDays,
  redisSnapshotNode: dataSettings.redisSnapshotNode,
  redisFailover: dataSettings.redisFailover,
  redisAccessControl: dataSettings.redisAccessControl,
  redisPasswordSerial: dataSettings.redisPasswordSerial,
  environmentPrefix: envConfig?.environment,
  alarmEmail: alarmNotification.kind === 'email' ? alarmNotification.address : undefined,
});
dataStack.addDependency(networkStack);

// The served check (lib/served-check-settings.ts), opt-in and off unless
// asked for: a scheduled request on each lane of the gateway, made by the
// Gateway stack, with the metering module or without it.
const servedCheck = checkedServedCheck(getDataSetting('servedCheck'));

// Auth Stack. `passwordMinLength` and `mfa` (lib/auth-settings.ts) are this
// deployment's own, read like the data layer's settings; neither given, the
// pool is what it was.
const authSettings = checkedAuthSettings(
  { passwordMinLength: getDataSetting('passwordMinLength'), mfa: getDataSetting('mfa') },
  { metering: meteringEnabled, servedCheck },
);
// Which value of the app client's secret the deployment is on
// (lib/app-client-secret-settings.ts). The Auth and the Compute stack are
// both given it here.
const appClientSecretSerial = checkedAppClientSecretSerial(getDataSetting('appClientSecretSerial'));
const authStack = new AuthStack(app, `${prefix}Auth`, {
  env,
  callbackUrls: effectiveAppUrl
    ? [`${effectiveAppUrl}/oauth/oidc/callback`]
    : ['https://localhost/oauth/oidc/callback'],
  logoutUrls: effectiveAppUrl
    ? [`${effectiveAppUrl}/auth`]
    : ['https://localhost/auth'],
  cognitoDomainPrefix,
  selfSignUp,
  appClientIdentityProviders,
  commandLineClient,
  passwordMinLength: authSettings.passwordMinLength,
  mfa: authSettings.mfa,
  appClientSecretSerial,
  environmentPrefix: envConfig?.environment,
});
if (meteringDetach) {
  // The user pool's ARN, under the name CDK gave the reference when the
  // Metering stack read it (infra/test/cleanup-guide.test.ts holds the name).
  authStack.exportValue(authStack.userPool.userPoolArn);
}

// Gateway Stack — AgentCore inference gateway fronting bedrock-mantle, trusting
// the Auth stack's Cognito pool for per-user (system_oauth) model access.
//
// `gatewayGroupCheck` (lib/gateway-settings.ts), this deployment's own and
// read like the data layer's settings: on unless it says `off`. On, the
// gateway refuses a token in none of the application's groups, and a
// DEFAULT_USER_ROLE that would open the application to such an account is
// refused here.
const gatewaySettings = checkedGatewaySettings({ gatewayGroupCheck: getDataSetting('gatewayGroupCheck') });
checkDefaultUserRole(getAppEnv(), gatewaySettings);
const gatewayStack = new GatewayStack(app, `${prefix}Gateway`, {
  env,
  userPool: authStack.userPool,
  userPoolClient: authStack.userPoolClient,
  environmentPrefix: envConfig?.environment,
  metering: meteringEnabled,
  meteringDetach,
  permittedGroups: gatewaySettings.groupCheck ? permittedGroups(meteringEnabled, undefined, servedCheck) : undefined,
  // The check's lanes are the served canary's setting, read only when one of
  // the two is asked for.
  servedCheck: servedCheck
    ? { lanes: checkedServedCanaryLanes(getDataSetting('servedCanaryLanes')) }
    : undefined,
});
gatewayStack.addDependency(authStack);
if (!effectiveAppUrl) {
  cdk.Annotations.of(authStack).addWarning(
    'appHostPending: the app client\'s callback is a placeholder, so sign-in does not work yet. '
    + 'Deploy this stack again with -c appHost=<the Compute stack\'s DistributionDomainName>.',
  );
}

// Metering Stack — opt-in; synthesized only when the flag is on. Created
// before Compute so the compute stack can wire the seeded filter to the
// metering bus/table.
let meteringStack: MeteringStack | undefined;
if (meteringEnabled) {
  // The served canary's lanes and models (lib/served-canary-settings.ts):
  // this deployment's own, read like the data layer's settings.
  const servedCanaryLanes = checkedServedCanaryLanes(getDataSetting('servedCanaryLanes'));
  // The admin API's request limits (lib/admin-api-settings.ts), this
  // deployment's own like the settings above.
  const adminApiSettings = checkedAdminApiSettings({
    adminApiRateLimit: getDataSetting('adminApiRateLimit'),
    adminApiBurstLimit: getDataSetting('adminApiBurstLimit'),
  });
  meteringStack = new MeteringStack(app, `${prefix}Metering`, {
    env,
    userPool: authStack.userPool,
    userPoolClient: authStack.userPoolClient,
    canaryClient: gatewayStack.canaryClient!,
    gatewayId: gatewayStack.gatewayId,
    gatewayInferenceUrl: gatewayStack.gatewayInferenceUrl,
    userPoolDomainName: `${cognitoDomainPrefix}.auth.${env.region}.amazoncognito.com`,
    environmentPrefix: envConfig?.environment,
    servedCanaryLanes,
    adminApiRateLimit: adminApiSettings.adminApiRateLimit,
    adminApiBurstLimit: adminApiSettings.adminApiBurstLimit,
  });
  meteringStack.addDependency(gatewayStack);
}

// A function of the operator's on the distribution's viewer requests
// (lib/app-edge.ts). Everywhere else an empty value is a setting left out;
// here that would take the function off a distribution that has one, so an
// empty value is refused wherever this deployment would read it.
for (const key of ['edgeViewerRequestArn', ...(envKey ? [`${envKey}EdgeViewerRequestArn`] : [])]) {
  const scopedInFile = envKey ? key !== 'edgeViewerRequestArn' : true;
  if (app.node.tryGetContext(key) === '' || (scopedInFile && fileConfig[key] === '')) {
    throw new Error(`${key} is empty: give a function version ARN, or leave the setting out for no function.`);
  }
}
const edgeViewerRequestArn = getDeploymentConfig('edgeViewerRequestArn');

// Open WebUI container image, pinned by digest: -c openWebuiImage=…@sha256:…
// or `openWebuiImage` in deploy.config.json. Required; there is no default.
const openWebuiImage: string | undefined = getDeploymentConfig('openWebuiImage');

// Fargate task sizing — deploy.sh forwards its --cpu/--memory flags here.
const fargateCpu = getConfig('fargateCpu');
const fargateMemory = getConfig('fargateMemory');

// The service's two settings (lib/service-settings.ts).
//
// `serviceStopped` is said by one run and never kept: `-c serviceStopped=on`
// (deploy.sh --stopped) deploys the service with no task, and the next deploy
// that does not say it starts the service again. In the config file it would
// stop the service on every later deploy until someone found it, so there it
// is refused under each of its names.
for (const key of ['serviceStopped', 'devServiceStopped', 'prodServiceStopped']) {
  if (!absent(fileConfig[key])) {
    throw new Error(
      `${key} is in the deployment's config file. A stop is given for one run only: `
      + 'remove the key, and pass -c serviceStopped=on (deploy.sh --stopped) to the deploy that stops the service.',
    );
  }
}
// The one key stops the service of whichever environment the run names. An
// environment's own key would be passed over without a word, and the operator
// would take a running service for a stopped one.
for (const key of ['devServiceStopped', 'prodServiceStopped']) {
  if (!absent(app.node.tryGetContext(key))) {
    throw new Error(`${key} is not a setting: the stop is -c serviceStopped=on in every environment (deploy.sh --stopped).`);
  }
}
const serviceStopped = checkedServiceStopped(app.node.tryGetContext('serviceStopped'));
// `healthCheckGraceSeconds` is this deployment's own and read like the data
// layer's settings.
const healthCheckGraceSeconds = checkedHealthCheckGraceSeconds(getDataSetting('healthCheckGraceSeconds'));

// Compute Stack
const computeStack = new ComputeStack(app, `${prefix}Compute`, {
  env,
  vpc: networkStack.vpc,
  ecsSecurityGroup: networkStack.ecsSecurityGroup,
  albSecurityGroup: networkStack.albSecurityGroup,
  auroraCluster: dataStack.auroraCluster,
  uploadBucket: dataStack.uploadBucket,
  redisEndpoint: dataStack.redisEndpoint,
  // The tasks sign in to Redis from `optional` on (lib/data-settings.ts).
  // Before that the Compute stack is given no password and is what it was.
  redisPassword: dataSettings.redisAccessControl === 'optional' || dataSettings.redisAccessControl === 'required'
    ? dataStack.redisPassword
    : undefined,
  userPool: authStack.userPool,
  userPoolClient: authStack.userPoolClient,
  userPoolDomainName: `${cognitoDomainPrefix}.auth.${env.region}.amazoncognito.com`,
  appClientSecret: authStack.appClientSecret,
  appClientSecretFunctionArn: authStack.appClientSecretFunction.functionArn,
  appClientSecretSerial,
  domainName,
  certificateArn,
  waf: getDeploymentConfig('waf'),
  webAclArn: getDeploymentConfig('webAclArn'),
  edgeViewerRequestArn,
  openWebuiImage,
  appEnv: getAppEnv(),
  cpu: fargateCpu ? Number(fargateCpu) : undefined,
  memoryLimitMiB: fargateMemory ? Number(fargateMemory) : undefined,
  ecsDesiredCount: envConfig?.ecsDesiredCount,
  ecsMinCapacity: envConfig?.ecsMinCapacity,
  ecsMaxCapacity: envConfig?.ecsMaxCapacity,
  enableAutoScaling: envConfig?.enableAutoScaling,
  serviceStopped,
  healthCheckGraceSeconds,
  environmentPrefix: envConfig?.environment,
  gatewayInferenceUrl: gatewayStack.gatewayInferenceUrl,
  metering: meteringStack
    ? { busName: meteringStack.bus.eventBusName, tableName: meteringStack.table.tableName }
    : undefined,
});
computeStack.addDependency(dataStack);
computeStack.addDependency(authStack);
computeStack.addDependency(gatewayStack);
if (meteringStack) {
  computeStack.addDependency(meteringStack);
}

// CloudFormation's termination protection, on every stack of this deployment
// or on none (lib/stack-settings.ts): `-c terminationProtection=on`, or the
// key in deploy.config.json, this deployment's own like the settings above.
// Off unless asked for: a deployment made to try the sample out is deleted
// with one command.
protectStacks(app, checkedTerminationProtection(getDataSetting('terminationProtection')));

// The notification target, on every alarm of every stack but the one that
// gates ECS deployments, which stays as it was: no action.
const notifyArn = alarmTopicArn(alarmNotification, envConfig?.environment);
if (notifyArn) {
  cdk.Aspects.of(app).add(new NotifyAlarms(notifyArn, [computeStack.deploymentGateAlarm]));
}

app.synth();
