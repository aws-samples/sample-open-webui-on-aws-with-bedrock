// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The served check (gateway/served-check/index.py) and its one setting,
// `servedCheck` (lib/served-check-settings.ts), held on the templates the
// REAL composition root (bin/app.ts) synthesizes:
//
//  1. Off is the default: not given, or `off`, the templates are the ones
//     without the setting, in every stack. No model is called on a schedule.
//  2. On, the Gateway stack and no other gains the check: a function with a
//     name of its own, an hourly schedule, no retry, a client, a group, a
//     password and two alarms. Nothing that was there changes but the
//     gateway's authorizer, which admits the check's client (and, with the
//     group check, the check's group).
//  3. That holds with metering off, with `detach` and with metering on: the
//     gateway admits the check's client in all three.
//  4. The check's client is one only the deployment signs in through, and
//     the function's role may find or make its user, sign it in, read its
//     password and write its metric: no Amazon Bedrock action, no table.
//  5. The lanes are `servedCanaryLanes`, the served canary's setting.
//  6. A value that is not on or off, or a pool the check cannot sign in to,
//     stops the synthesis and names the setting.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { permittedGroups } from '../lib/gateway-settings';
import { SERVED_CANARY_LANE_DEFAULTS } from '../lib/served-canary-settings';
import {
  SERVED_CHECK_GROUP, SERVED_CHECK_METRICS, SERVED_CHECK_NAMESPACE, SERVED_CHECK_RATE_MINUTES, SERVED_CHECK_USERNAME,
  checkedServedCheck,
} from '../lib/served-check-settings';
import { loadAppSettings } from '../lib/app-settings';
import { useConsolePlaceholder } from './console-placeholder';
import {
  ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, INFRA_DIR, OFFLINE_ARGS, Resource, Synthesis, Template, resourcesOfType,
  synthesize,
} from './offline';

const ALL_THREE = {
  'chat/completions': 'openai.gpt-oss-120b',
  responses: 'openai.gpt-oss-120b',
  messages: 'anthropic.claude-haiku-4-5',
};
const ON = ['-c', 'servedCheck=on'];

type Templates = Record<string, Template>;

function succeeded(synthesis: Synthesis): Templates {
  if (synthesis.status !== 0) throw new Error(`cdk synth failed:\n${synthesis.output}`);
  return synthesis.templates;
}

const list = <T>(value: T | T[]): T[] => (Array.isArray(value) ? value : [value]);

function one(template: Template, type: string, id: RegExp): { id: string; resource: Resource } {
  const found = resourcesOfType(template, type).filter((r) => id.test(r.id));
  if (found.length !== 1) throw new Error(`expected one ${type} matching ${id}, found ${found.map((r) => r.id).join(', ') || 'none'}`);
  return found[0];
}

function authorizer(gateway: Template): Record<string, any> {
  const [g] = resourcesOfType(gateway, 'AWS::BedrockAgentCore::Gateway');
  return g.resource.Properties.AuthorizerConfiguration.CustomJWTAuthorizer;
}

/** The ids of the app clients the gateway admits, as the template refers to them. */
function admitted(gateway: Template): string[] {
  return (authorizer(gateway).AllowedClients as any[]).map((c) => c.Ref ?? JSON.stringify(c));
}

/**
 * What the check adds to a Gateway template, and what it changes in what was
 * there: the added resources by id, and the ids of the ones that differ.
 */
function difference(before: Template, after: Template): { added: string[]; changed: string[]; removed: string[] } {
  const added = Object.keys(after.Resources).filter((id) => !(id in before.Resources)).sort();
  const removed = Object.keys(before.Resources).filter((id) => !(id in after.Resources)).sort();
  // CDKMetadata lists the construct library's modules a stack uses; the check's are new to it.
  const changed = Object.keys(before.Resources)
    .filter((id) => id !== 'CDKMetadata' && id in after.Resources && JSON.stringify(before.Resources[id]) !== JSON.stringify(after.Resources[id]))
    .sort();
  return { added, changed, removed };
}

/** The types the check adds, with how many of each. */
const ADDED_TYPES = {
  'AWS::CloudWatch::Alarm': 2,
  'AWS::Cognito::UserPoolClient': 1,
  'AWS::Cognito::UserPoolGroup': 1,
  'AWS::Events::Rule': 1,
  'AWS::IAM::Policy': 1,
  'AWS::IAM::Role': 1,
  'AWS::Lambda::EventInvokeConfig': 1,
  'AWS::Lambda::Function': 1,
  'AWS::Lambda::Permission': 1,
  'AWS::SecretsManager::Secret': 1,
  'Custom::LogRetention': 1,
};

function addedTypes(template: Template, ids: string[]): Record<string, number> {
  const count: Record<string, number> = {};
  for (const id of ids) count[template.Resources[id].Type] = (count[template.Resources[id].Type] ?? 0) + 1;
  return Object.fromEntries(Object.entries(count).sort(([a], [b]) => a.localeCompare(b)));
}

/** The statements of the policies attached to a role of a template. */
function statementsOf(template: Template, role: string): any[] {
  return resourcesOfType(template, 'AWS::IAM::Policy')
    .filter((p) => (p.resource.Properties.Roles ?? []).some((r: any) => r.Ref === role))
    .flatMap((p) => p.resource.Properties.PolicyDocument.Statement as any[]);
}

describe('the setting\'s values', () => {
  test('not given, empty or off is off; on is on', () => {
    for (const value of [undefined, null, '', 'off']) expect(checkedServedCheck(value)).toBe(false);
    expect(checkedServedCheck('on')).toBe(true);
  });

  test.each(['true', true, 'ON', 'yes', 1, 'detach', {}])('%p is refused, and the message names the setting', (value) => {
    expect(() => checkedServedCheck(value)).toThrow(`servedCheck must be 'on' or 'off', got ${JSON.stringify(value)}.`);
  });

  test('the names are the check\'s own', () => {
    expect(SERVED_CHECK_GROUP).toBe('served-check');
    expect(SERVED_CHECK_USERNAME).toBe('served-check@example.invalid');
    expect(SERVED_CHECK_NAMESPACE).toBe('OpenWebUI/ServedCheck');
    expect(SERVED_CHECK_METRICS).toEqual({ ok: 'ServedCheckOK', failure: 'ServedCheckFailure' });
    // Hourly: the guide's cost (one request an hour on each lane) and the
    // alarms' one-hour periods are written for this number.
    expect(SERVED_CHECK_RATE_MINUTES).toBe(60);
  });

  test('the group is no role of the application and no cost-center group', () => {
    expect(loadAppSettings().setByStack.OAUTH_ALLOWED_ROLES.split(',')).not.toContain(SERVED_CHECK_GROUP);
    const costCenters = JSON.parse(
      fs.readFileSync(path.join(INFRA_DIR, '..', 'config', 'metering-groups.json'), 'utf-8'),
    ).groups as string[];
    expect(costCenters).not.toContain(SERVED_CHECK_GROUP);
  });
});

describe('with metering off', () => {
  useConsolePlaceholder();
  let without: Templates;
  let off: Templates;
  let on: Templates;

  beforeAll(() => {
    without = succeeded(synthesize(OFFLINE_ARGS));
    off = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'servedCheck=off']));
    on = succeeded(synthesize([...OFFLINE_ARGS, ...ON]));
  }, 720_000);

  test('off is the default: the templates are the ones without the setting, and nothing of the check is in them', () => {
    expect(off).toEqual(without);
    expect(JSON.stringify(without)).not.toMatch(/served-check|ServedCheck/);
  });

  test('on changes the Gateway stack and no other', () => {
    expect(Object.keys(on).sort()).toEqual(Object.keys(without).sort());
    for (const stack of Object.keys(without).filter((name) => name !== 'OpenWebUI-Gateway')) {
      expect({ stack, template: on[stack] }).toEqual({ stack, template: without[stack] });
    }
  });

  test('in the Gateway stack it adds the check, and changes the gateway\'s authorizer alone', () => {
    const before = without['OpenWebUI-Gateway'];
    const after = on['OpenWebUI-Gateway'];
    const { added, changed, removed } = difference(before, after);
    expect(removed).toEqual([]);
    expect(added.filter((id) => !id.startsWith('ServedCheck'))).toEqual([]);
    expect(addedTypes(after, added)).toEqual(ADDED_TYPES);
    expect(changed).toEqual(['InferenceGateway']);
    // The gateway differs in its authorizer and nowhere else.
    const strip = (t: Template) => {
      const copy = JSON.parse(JSON.stringify(t.Resources.InferenceGateway));
      delete copy.Properties.AuthorizerConfiguration;
      return copy;
    };
    expect(strip(after)).toEqual(strip(before));
    // One output more: the function's name.
    const outputs = Object.keys(after.Outputs ?? {}).filter((name) => !(name in (before.Outputs ?? {})));
    expect(outputs).toEqual(['ServedCheckFunctionName']);
  });

  test('the gateway admits the application\'s client and the check\'s, and the check\'s group passes the group check', () => {
    const gateway = on['OpenWebUI-Gateway'];
    const client = one(gateway, 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/);
    expect(admitted(without['OpenWebUI-Gateway'])).toHaveLength(1);
    expect(admitted(gateway)).toHaveLength(2);
    expect(admitted(gateway)[1]).toBe(client.id);
    const groups = (t: Template) => authorizer(t).CustomClaims[0].AuthorizingClaimMatchValue.ClaimMatchValue.MatchValueStringList;
    expect(groups(gateway)).toEqual([...groups(without['OpenWebUI-Gateway']), 'served-check']);
    expect(groups(gateway)).toEqual(permittedGroups(false, undefined, true));
  });

  test('the client is one only the deployment signs in through: the admin flow, no Managed Login, no secret to leak', () => {
    const { resource } = one(on['OpenWebUI-Gateway'], 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/);
    expect(resource.Properties.ClientName).toBe('served-check');
    expect([...resource.Properties.ExplicitAuthFlows].sort()).toEqual([
      'ALLOW_ADMIN_USER_PASSWORD_AUTH',
      'ALLOW_REFRESH_TOKEN_AUTH',
    ]);
    expect(resource.Properties.GenerateSecret).toBe(false);
    expect(resource.Properties.AllowedOAuthFlowsUserPoolClient).toBe(false);
    expect(resource.Properties.AllowedOAuthFlows).toBeUndefined();
    expect(resource.Properties.CallbackURLs).toBeUndefined();
  });

  test('the group is the check\'s own, on the deployment\'s pool', () => {
    const gateway = on['OpenWebUI-Gateway'];
    const group = one(gateway, 'AWS::Cognito::UserPoolGroup', /^ServedCheckGroup/);
    expect(group.resource.Properties.GroupName).toBe('served-check');
    // No role comes with it, and no precedence.
    expect(Object.keys(group.resource.Properties).sort()).toEqual(['Description', 'GroupName', 'UserPoolId']);
    const client = one(gateway, 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/);
    expect(group.resource.Properties.UserPoolId).toEqual(client.resource.Properties.UserPoolId);
    // The only group the stack makes without metering.
    expect(resourcesOfType(gateway, 'AWS::Cognito::UserPoolGroup')).toHaveLength(1);
  });

  test('the function has a name of its own, is told its client, its user, its group and the gateway, and runs the check\'s code', () => {
    const gateway = on['OpenWebUI-Gateway'];
    const fn = one(gateway, 'AWS::Lambda::Function', /^ServedCheck[0-9A-F]{8}$/);
    const p = fn.resource.Properties;
    expect(p.FunctionName).toBe('open-webui-served-check');
    expect(p.FunctionName).not.toMatch(/canary|metering/);
    expect([p.Runtime, p.Handler, p.Timeout, p.MemorySize]).toEqual(['python3.12', 'index.handler', 120, 256]);
    const env = p.Environment.Variables;
    expect(Object.keys(env).sort()).toEqual([
      'CLIENT_ID', 'GATEWAY_URL', 'GROUP', 'LANES', 'METRIC_NAMESPACE', 'PASSWORD_SECRET_ARN', 'TARGET_PREFIX',
      'USERNAME', 'USER_POOL_ID',
    ]);
    expect(env.CLIENT_ID).toEqual({ Ref: one(gateway, 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/).id });
    expect(env.PASSWORD_SECRET_ARN).toEqual({ Ref: one(gateway, 'AWS::SecretsManager::Secret', /^ServedCheckPassword/).id });
    expect(env.USERNAME).toBe('served-check@example.invalid');
    expect(env.GROUP).toBe('served-check');
    expect(env.TARGET_PREFIX).toBe('bedrock/');
    expect(env.METRIC_NAMESPACE).toBe('OpenWebUI/ServedCheck');
    // The inference address of this stack's gateway.
    const url = JSON.stringify(env.GATEWAY_URL);
    expect(url).toContain('"Fn::GetAtt":["InferenceGateway","GatewayIdentifier"]');
    expect(url).toMatch(/\.amazonaws\.com\/inference"/);
    // Without servedCanaryLanes: the two lanes an account calls without a step of its own.
    expect(JSON.parse(env.LANES)).toEqual(SERVED_CANARY_LANE_DEFAULTS);
    // The group is there before the function is.
    expect(list(fn.resource.DependsOn)).toContain(one(gateway, 'AWS::Cognito::UserPoolGroup', /^ServedCheckGroup/).id);
  });

  test('the password is a generated secret of 24 characters under the deployment\'s prefix', () => {
    const { resource } = one(on['OpenWebUI-Gateway'], 'AWS::SecretsManager::Secret', /^ServedCheckPassword/);
    expect(resource.Properties.Name).toBe('open-webui/served-check-password');
    expect(resource.Properties.GenerateSecretString).toEqual({ ExcludePunctuation: false, PasswordLength: 24 });
    expect(resource.Properties.SecretString).toBeUndefined();
  });

  test('the role: five actions on the pool, its password, its metric; no Amazon Bedrock action and no table', () => {
    const gateway = on['OpenWebUI-Gateway'];
    const fn = one(gateway, 'AWS::Lambda::Function', /^ServedCheck[0-9A-F]{8}$/);
    const role = fn.resource.Properties.Role['Fn::GetAtt'][0] as string;
    const statements = statementsOf(gateway, role);
    expect(statements.every((s) => s.Effect === 'Allow')).toBe(true);
    const actions = statements.flatMap((s) => list<string>(s.Action)).sort();
    expect(actions).toEqual([
      'cloudwatch:PutMetricData',
      'cognito-idp:AdminAddUserToGroup',
      'cognito-idp:AdminCreateUser',
      'cognito-idp:AdminGetUser',
      'cognito-idp:AdminInitiateAuth',
      'cognito-idp:AdminSetUserPassword',
      'secretsmanager:DescribeSecret',
      'secretsmanager:GetSecretValue',
    ]);
    const by = (prefix: string) => statements.filter((s) => list<string>(s.Action).some((a) => a.startsWith(prefix)));
    // The pool of the client, and nothing wider.
    expect(by('cognito-idp:')).toHaveLength(1);
    // Written from the pool's id, the one the client is made in: the Auth
    // stack exports nothing new for the check (held above: it is unchanged).
    const client = one(gateway, 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/);
    const poolArn = JSON.stringify(by('cognito-idp:')[0].Resource);
    expect(poolArn).toContain(':userpool/"');
    expect(poolArn).toContain(JSON.stringify(client.resource.Properties.UserPoolId));
    expect(poolArn).not.toContain('*');
    // The one secret.
    expect(by('secretsmanager:')).toHaveLength(1);
    expect(by('secretsmanager:')[0].Resource).toEqual({ Ref: one(gateway, 'AWS::SecretsManager::Secret', /^ServedCheckPassword/).id });
    // PutMetricData takes no resource: the namespace is the bound.
    expect(by('cloudwatch:')).toEqual([{
      Action: 'cloudwatch:PutMetricData',
      Condition: { StringEquals: { 'cloudwatch:namespace': 'OpenWebUI/ServedCheck' } },
      Effect: 'Allow',
      Resource: '*',
    }]);
    // The managed policy is the one that writes the function's log.
    const managed = JSON.stringify(gateway.Resources[role].Properties.ManagedPolicyArns);
    expect(gateway.Resources[role].Properties.ManagedPolicyArns).toHaveLength(1);
    expect(managed).toContain('service-role/AWSLambdaBasicExecutionRole');
  });

  test('it runs every hour, and a failed run is not tried again', () => {
    const gateway = on['OpenWebUI-Gateway'];
    const fn = one(gateway, 'AWS::Lambda::Function', /^ServedCheck[0-9A-F]{8}$/);
    const rule = one(gateway, 'AWS::Events::Rule', /^ServedCheckSchedule/);
    expect(rule.resource.Properties.ScheduleExpression).toBe('rate(1 hour)');
    expect(rule.resource.Properties.State).toBe('ENABLED');
    expect(rule.resource.Properties.Targets).toHaveLength(1);
    expect(rule.resource.Properties.Targets[0].Arn).toEqual({ 'Fn::GetAtt': [fn.id, 'Arn'] });
    const invoke = one(gateway, 'AWS::Lambda::EventInvokeConfig', /^ServedCheck/);
    expect(invoke.resource.Properties).toEqual({
      FunctionName: { Ref: fn.id },
      MaximumRetryAttempts: 0,
      Qualifier: '$LATEST',
    });
    // Only the schedule may invoke it.
    const permission = one(gateway, 'AWS::Lambda::Permission', /^ServedCheck/);
    expect(permission.resource.Properties.Principal).toBe('events.amazonaws.com');
    expect(permission.resource.Properties.SourceArn).toEqual({ 'Fn::GetAtt': [rule.id, 'Arn'] });
  });

  test('two alarms: a failed run, and a check that reports nothing', () => {
    const gateway = on['OpenWebUI-Gateway'];
    const failed = one(gateway, 'AWS::CloudWatch::Alarm', /^ServedCheckAlarm/).resource.Properties;
    expect(failed).toMatchObject({
      AlarmName: 'owui-open-webui-served-check',
      Namespace: 'OpenWebUI/ServedCheck',
      MetricName: 'ServedCheckFailure',
      Statistic: 'Sum',
      Period: 3600,
      Threshold: 1,
      EvaluationPeriods: 1,
      ComparisonOperator: 'GreaterThanOrEqualToThreshold',
      TreatMissingData: 'notBreaching',
    });
    expect(failed.Dimensions).toBeUndefined();
    const silent = one(gateway, 'AWS::CloudWatch::Alarm', /^ServedCheckSilentAlarm/).resource.Properties;
    expect(silent).toMatchObject({
      AlarmName: 'owui-open-webui-served-check-silent',
      ComparisonOperator: 'LessThanThreshold',
      Threshold: 1,
      EvaluationPeriods: 2,
      DatapointsToAlarm: 2,
      TreatMissingData: 'breaching',
    });
    const metrics = silent.Metrics as any[];
    expect(metrics.find((m) => m.Expression).Expression).toBe('FILL(ok, 0) + FILL(failure, 0)');
    expect(metrics.filter((m) => m.MetricStat).map((m) => [
      m.Id, m.MetricStat.Metric.Namespace, m.MetricStat.Metric.MetricName, m.MetricStat.Stat, m.MetricStat.Period,
    ]).sort()).toEqual([
      ['failure', 'OpenWebUI/ServedCheck', 'ServedCheckFailure', 'SampleCount', 3600],
      ['ok', 'OpenWebUI/ServedCheck', 'ServedCheckOK', 'SampleCount', 3600],
    ]);
    // Without alarmNotification neither notifies anybody, as the stack's other alarms.
    for (const alarm of [failed, silent]) expect(alarm.AlarmActions ?? []).toEqual([]);
    // Every text that reaches the template is ASCII.
    for (const alarm of [failed, silent]) expect(alarm.AlarmDescription).toMatch(/^[\x20-\x7e]+$/);
  });

  test('the function\'s log expires as the other functions\' do', () => {
    const gateway = on['OpenWebUI-Gateway'];
    const fn = one(gateway, 'AWS::Lambda::Function', /^ServedCheck[0-9A-F]{8}$/);
    const retention = one(gateway, 'Custom::LogRetention', /^ServedCheck/);
    expect(retention.resource.Properties.RetentionInDays).toBe(30);
    expect(JSON.stringify(retention.resource.Properties.LogGroupName)).toContain(fn.id);
  });
});

describe('with the other settings', () => {
  useConsolePlaceholder();

  test('metering=detach: the check is the same, and the gateway admits the application and the check, not the canaries', () => {
    const detach = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'metering=detach']));
    const withCheck = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'metering=detach', ...ON]));
    for (const stack of Object.keys(detach).filter((name) => name !== 'OpenWebUI-Gateway')) {
      expect({ stack, template: withCheck[stack] }).toEqual({ stack, template: detach[stack] });
    }
    const gateway = withCheck['OpenWebUI-Gateway'];
    const { added, changed, removed } = difference(detach['OpenWebUI-Gateway'], gateway);
    expect(removed).toEqual([]);
    expect(addedTypes(gateway, added)).toEqual(ADDED_TYPES);
    expect(changed).toEqual(['InferenceGateway']);
    const canary = one(gateway, 'AWS::Cognito::UserPoolClient', /^MeteringCanaryClient/);
    const check = one(gateway, 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/);
    expect(admitted(gateway)).toHaveLength(2);
    expect(admitted(gateway)).toContain(check.id);
    expect(admitted(gateway)).not.toContain(canary.id);
    expect(authorizer(gateway).CustomClaims[0].AuthorizingClaimMatchValue.ClaimMatchValue.MatchValueStringList)
      .toEqual(permittedGroups(false, undefined, true));
  }, 480_000);

  test('metering=on: the Gateway stack gains the same, the other five are as they were, and the lanes are the served canary\'s', () => {
    const lanes = ['-c', `servedCanaryLanes=${JSON.stringify(ALL_THREE)}`];
    const metering = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'metering=on', ...lanes]));
    const withCheck = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'metering=on', ...lanes, ...ON]));
    expect(Object.keys(metering)).toHaveLength(6);
    for (const stack of Object.keys(metering).filter((name) => name !== 'OpenWebUI-Gateway')) {
      expect({ stack, template: withCheck[stack] }).toEqual({ stack, template: metering[stack] });
    }
    const gateway = withCheck['OpenWebUI-Gateway'];
    const { added, changed, removed } = difference(metering['OpenWebUI-Gateway'], gateway);
    expect(removed).toEqual([]);
    expect(addedTypes(gateway, added)).toEqual(ADDED_TYPES);
    expect(changed).toEqual(['InferenceGateway']);
    // Three clients: the application's, the canaries', the check's.
    expect(admitted(gateway)).toEqual([
      ...admitted(metering['OpenWebUI-Gateway']),
      one(gateway, 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/).id,
    ]);
    expect(admitted(gateway)).toHaveLength(3);
    expect(authorizer(gateway).CustomClaims[0].AuthorizingClaimMatchValue.ClaimMatchValue.MatchValueStringList)
      .toEqual([...permittedGroups(true), 'served-check']);
    // The check and the canary are told the same lanes.
    const fn = one(gateway, 'AWS::Lambda::Function', /^ServedCheck[0-9A-F]{8}$/);
    expect(JSON.parse(fn.resource.Properties.Environment.Variables.LANES)).toEqual(ALL_THREE);
    const canary = resourcesOfType(withCheck['OpenWebUI-Metering'], 'AWS::Lambda::Function')
      .find((f) => f.resource.Properties.FunctionName === 'open-webui-metering-served-canary')!;
    expect(JSON.parse(canary.resource.Properties.Environment.Variables.SERVED_LANES)).toEqual(ALL_THREE);
    // A function of its own: the canary's name is still the canary's alone.
    expect(fn.resource.Properties.FunctionName).not.toBe(canary.resource.Properties.FunctionName);
  }, 480_000);

  test('a named environment with the group check off: the names carry the environment, and the client alone admits', () => {
    const { templates, status, output } = synthesize([
      ...OFFLINE_ARGS, '-c', 'environment=dev', '-c', 'gatewayGroupCheck=off', ...ON,
      '-c', `servedCanaryLanes=${JSON.stringify({ messages: 'anthropic.claude-haiku-4-5' })}`,
    ]);
    expect({ status, output: status === 0 ? '' : output }).toEqual({ status: 0, output: '' });
    const gateway = templates['OpenWebUI-Dev-Gateway'];
    const fn = one(gateway, 'AWS::Lambda::Function', /^ServedCheck[0-9A-F]{8}$/);
    expect(fn.resource.Properties.FunctionName).toBe('dev-open-webui-served-check');
    expect(JSON.parse(fn.resource.Properties.Environment.Variables.LANES)).toEqual({ messages: 'anthropic.claude-haiku-4-5' });
    expect(one(gateway, 'AWS::Cognito::UserPoolClient', /^ServedCheckClient/).resource.Properties.ClientName)
      .toBe('dev-served-check');
    expect(one(gateway, 'AWS::SecretsManager::Secret', /^ServedCheckPassword/).resource.Properties.Name)
      .toBe('open-webui/dev-served-check-password');
    expect(resourcesOfType(gateway, 'AWS::CloudWatch::Alarm').map((a) => a.resource.Properties.AlarmName)
      .filter((name) => /served-check/.test(name)).sort())
      .toEqual(['dev-open-webui-served-check', 'dev-open-webui-served-check-silent']);
    // The group is made in both states of the group check: the function puts its user in it either way.
    expect(one(gateway, 'AWS::Cognito::UserPoolGroup', /^ServedCheckGroup/).resource.Properties.GroupName).toBe('served-check');
    expect(Object.keys(authorizer(gateway)).sort()).toEqual(['AllowedClients', 'DiscoveryUrl']);
    expect(admitted(gateway)).toHaveLength(2);
  }, 240_000);

  test('alarmNotification reaches the check\'s two alarms', () => {
    const topic = 'arn:aws:sns:us-east-1:111111111111:alarms';
    const { templates, status, output } = synthesize([...OFFLINE_ARGS, ...ON, '-c', `alarmNotification=${topic}`]);
    expect({ status, output: status === 0 ? '' : output }).toEqual({ status: 0, output: '' });
    const alarms = resourcesOfType(templates['OpenWebUI-Gateway'], 'AWS::CloudWatch::Alarm')
      .filter((a) => a.id.startsWith('ServedCheck'));
    expect(alarms).toHaveLength(2);
    for (const { resource } of alarms) expect(resource.Properties.AlarmActions).toEqual([topic]);
  }, 240_000);
});

describe('where the setting is read', () => {
  useConsolePlaceholder();

  test('the config file\'s key, and for a named environment its own key and not the plain one', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-served-check-'));
    try {
      const file = path.join(dir, 'deploy.config.json');
      const functions = (config: Record<string, unknown>, extra: string[] = []) => {
        fs.writeFileSync(file, JSON.stringify(config));
        const templates = succeeded(synthesize([
          ...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS, '-c', `deployConfig=${file}`, ...extra,
        ]));
        return Object.values(templates)
          .flatMap((t) => resourcesOfType(t, 'AWS::Lambda::Function'))
          .map((f) => f.resource.Properties.FunctionName)
          .filter((name) => typeof name === 'string' && name.endsWith('served-check'));
      };
      expect(functions({})).toEqual([]);
      expect(functions({ servedCheck: 'on' })).toEqual(['open-webui-served-check']);
      // dev takes devServedCheck: the default deployment's key says nothing to it.
      expect(functions({ servedCheck: 'on' }, ['-c', 'environment=dev'])).toEqual([]);
      expect(functions({ devServedCheck: 'on' }, ['-c', 'environment=dev'])).toEqual(['dev-open-webui-served-check']);
      // Context wins over the file.
      expect(functions({ servedCheck: 'on' }, ['-c', 'servedCheck=off'])).toEqual([]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }, 900_000);
});

describe('what stops the synthesis', () => {
  useConsolePlaceholder();

  test.each([
    ['a value that is neither on nor off', ['-c', 'servedCheck=true'], 'servedCheck must be \'on\' or \'off\', got "true".'],
    ['a pool that requires a second factor', [...ON, '-c', 'mfa=required'], 'mfa must be optional with servedCheck=on'],
    ['a least password length above the check\'s password', [...ON, '-c', 'passwordMinLength=25'],
      'passwordMinLength must be 24 or less with servedCheck=on'],
    ['lanes that are not lanes', [...ON, '-c', 'servedCanaryLanes={"embeddings":"amazon.titan-embed"}'],
      '"embeddings" is not a lane of the gateway'],
  ])('%s', (_what, args, message) => {
    const { status, output } = synthesize([...OFFLINE_ARGS, ...args]);
    expect(status).not.toBe(0);
    expect(output).toContain(message);
  }, 240_000);

  test('with the check off, neither the pool\'s settings nor the lanes are held to it', () => {
    const { status, output } = synthesize([
      ...OFFLINE_ARGS, '-c', 'mfa=required', '-c', 'passwordMinLength=25',
      '-c', 'servedCanaryLanes={"embeddings":"amazon.titan-embed"}',
    ]);
    expect({ status, output: status === 0 ? '' : output }).toEqual({ status: 0, output: '' });
  }, 240_000);
});
