// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Settings and names of the deployment, read from the templates of the REAL
// composition root (bin/app.ts): the groups the metering module attributes
// spend to are groups the pool has; the cluster's Container Insights level;
// the pool's password length and second factor, which are settings whose
// defaults leave the pool as it was; the admin API's request limits and its
// access log on both stages; the encryption of the debit function's
// dead-letter queue; and the names of the web search settings the task is
// given. The deployment guide names each setting, and these tests hold that.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { ADMIN_API_SETTING_DEFAULTS, checkedAdminApiSettings } from '../lib/admin-api-settings';
import { AUTH_SETTING_DEFAULTS, CANARY_PASSWORD_LENGTH, checkedAuthSettings } from '../lib/auth-settings';
import { useConsolePlaceholder } from './console-placeholder';
import {
  ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, INFRA_DIR, OFFLINE_ARGS, Synthesis, Template,
  appEnvironment, resourcesOfType, synthesize,
} from './offline';

const TIMEOUT = 240_000;
const REPO_DIR = path.join(INFRA_DIR, '..');
const read = (...parts: string[]) => fs.readFileSync(path.join(REPO_DIR, ...parts), 'utf-8');

function synthesized(args: string[]): Synthesis {
  const s = synthesize(args);
  if (s.status !== 0) throw new Error(s.output);
  return s;
}

/** Synthesizes with a deploy.config.json of this content. */
function withConfigFile(content: Record<string, unknown>, extra: string[]): Synthesis {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-settings-test-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(content));
    return synthesize([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
      '-c', `deployConfig=${file}`, ...extra]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function one(t: Template, type: string) {
  const found = resourcesOfType(t, type);
  if (found.length !== 1) throw new Error(`expected one ${type}, found ${found.length}`);
  return found[0];
}

const pool = (auth: Template) => one(auth, 'AWS::Cognito::UserPool').resource.Properties;

/** The admin API's stages, by name. */
function stages(metering: Template): Record<string, Record<string, any>> {
  return Object.fromEntries(
    resourcesOfType(metering, 'AWS::ApiGatewayV2::Stage').map((s) => [s.resource.Properties.StageName, s.resource.Properties]),
  );
}

/** Every policy statement of a template, as text, in order. */
function statements(t: Template): string[] {
  const found: string[] = [];
  const walk = (node: any) => {
    if (Array.isArray(node)) { node.forEach(walk); return; }
    if (node === null || typeof node !== 'object') return;
    for (const [key, value] of Object.entries(node)) {
      if (key === 'Statement' && Array.isArray(value)) found.push(...value.map((s) => JSON.stringify(s)));
      else walk(value);
    }
  };
  walk(t.Resources);
  return found;
}

describe('with metering on and no setting given', () => {
  useConsolePlaceholder();
  let s: Synthesis;
  let auth: Template;
  let metering: Template;
  beforeAll(() => {
    s = synthesized([...OFFLINE_ARGS, '-c', 'metering=on']);
    auth = s.templates['OpenWebUI-Auth'];
    metering = s.templates['OpenWebUI-Metering'];
  }, TIMEOUT);

  // A group named in config/metering-groups.json that the pool does not
  // have attributes nobody's spend: its members count as `unassigned`.
  const configuredGroups: string[] = JSON.parse(read('config', 'metering-groups.json')).groups;

  test('every group spend is attributed to is a group the Auth stack creates', () => {
    const created = resourcesOfType(auth, 'AWS::Cognito::UserPoolGroup').map((g) => g.resource.Properties.GroupName);
    expect(created).toEqual(expect.arrayContaining(['admin', 'power-users', 'basic-users']));
    expect(configuredGroups.length).toBeGreaterThan(0);
    for (const group of configuredGroups) expect(created).toContain(group);
  });

  test('the interceptor, the projects and the debit function get the file\'s groups, in its order', () => {
    const order = JSON.stringify(configuredGroups);
    const groupOrders = [s.templates['OpenWebUI-Gateway'], metering].map((t) => Object.values(t.Resources)
      .map((r) => r.Properties?.Environment?.Variables?.GROUP_ORDER)
      .filter((value) => value !== undefined));
    expect(groupOrders).toEqual([[order], [order]]);
    const provisioned = Object.values(s.templates['OpenWebUI-Gateway'].Resources)
      .map((r) => r.Properties?.Groups)
      .filter((value) => value !== undefined);
    expect(provisioned).toEqual([order]);
  });

  test('the cluster has Container Insights at the level `enabled`, set by the property that is not deprecated', () => {
    const cluster = one(s.templates['OpenWebUI-Compute'], 'AWS::ECS::Cluster').resource.Properties;
    expect(cluster.ClusterSettings).toEqual([{ Name: 'containerInsights', Value: 'enabled' }]);
    // The synthesis names each deprecated property the app uses.
    expect(s.output).not.toMatch(/ClusterProps#containerInsights is deprecated/);
  });

  test('the defaults are the pool as it was: eight characters, a second factor by choice', () => {
    expect(AUTH_SETTING_DEFAULTS).toEqual({ passwordMinLength: 8, mfa: 'optional' });
    expect(checkedAuthSettings({}, { metering: true })).toEqual(AUTH_SETTING_DEFAULTS);
    expect(pool(auth).Policies.PasswordPolicy).toEqual({
      MinimumLength: 8,
      RequireLowercase: true,
      RequireUppercase: true,
      RequireNumbers: true,
      RequireSymbols: false,
    });
    expect(pool(auth).MfaConfiguration).toBe('OPTIONAL');
    expect(pool(auth).EnabledMfas).toEqual(['SOFTWARE_TOKEN_MFA']);
  });

  test('the canaries\' password is as long as the longest minimum metering takes', () => {
    const secret = resourcesOfType(metering, 'AWS::SecretsManager::Secret').filter((r) => r.id.startsWith('CanaryPassword'));
    expect(secret).toHaveLength(1);
    expect(secret[0].resource.Properties.GenerateSecretString.PasswordLength).toBe(CANARY_PASSWORD_LENGTH);
  });

  test('both stages of the admin API limit requests to 50 a second and a burst of 100', () => {
    expect(ADMIN_API_SETTING_DEFAULTS).toEqual({ adminApiRateLimit: 50, adminApiBurstLimit: 100 });
    const byName = stages(metering);
    expect(Object.keys(byName).sort()).toEqual(['$default', 'api']);
    for (const name of ['$default', 'api']) {
      expect(byName[name].DefaultRouteSettings).toEqual({ ThrottlingRateLimit: 50, ThrottlingBurstLimit: 100 });
      expect(byName[name].AutoDeploy).toBe(true);
    }
  });

  test('both stages write a line for each request to one log group kept a month', () => {
    const group = resourcesOfType(metering, 'AWS::Logs::LogGroup').filter((g) => g.id.startsWith('AdminApiAccessLog'));
    expect(group).toHaveLength(1);
    expect(group[0].resource.Properties).toEqual({
      LogGroupName: '/aws/vendedlogs/apigateway/open-webui-metering-admin',
      RetentionInDays: 30,
    });
    // The group has a fixed name: it goes with the stack, so that a
    // deployment made again can create it.
    expect(group[0].resource.DeletionPolicy).toBe('Delete');
    const byName = stages(metering);
    for (const name of ['$default', 'api']) {
      const log = byName[name].AccessLogSettings;
      expect(log.DestinationArn).toEqual({ 'Fn::GetAtt': [group[0].id, 'Arn'] });
      // What the line holds, and no more: nothing of a header, the query
      // string, the body, or of the token other than its subject.
      expect(JSON.parse(log.Format)).toEqual({
        requestId: '$context.requestId',
        requestTime: '$context.requestTime',
        stage: '$context.stage',
        routeKey: '$context.routeKey',
        status: '$context.status',
        sourceIp: '$context.identity.sourceIp',
        subject: '$context.authorizer.claims.sub',
        authorizerError: '$context.authorizer.error',
        integrationError: '$context.integrationErrorMessage',
        responseLength: '$context.responseLength',
        responseLatency: '$context.responseLatency',
      });
    }
  });

  test('the access log brings no policy of its own', () => {
    expect(resourcesOfType(metering, 'AWS::Logs::ResourcePolicy')).toHaveLength(0);
    expect(statements(metering).filter((st) => /vendedlogs|AdminApiAccessLog|logs:CreateLogDelivery|logs:PutResourcePolicy/.test(st)))
      .toEqual([]);
  });

  test('the debit function\'s dead-letter queue is encrypted with the key Amazon SQS manages', () => {
    const queues = resourcesOfType(metering, 'AWS::SQS::Queue');
    const dlq = queues.filter((q) => q.id.startsWith('DebitDlq'));
    expect(dlq).toHaveLength(1);
    expect(dlq[0].resource.Properties.QueueName).toBe('open-webui-metering-debit-dlq');
    expect(dlq[0].resource.Properties.SqsManagedSseEnabled).toBe(true);
    expect(dlq[0].resource.Properties.KmsMasterKeyId).toBeUndefined();
  });
});

describe('the pool\'s settings', () => {
  test('context sets the length and requires the second factor', () => {
    const auth = synthesized([...OFFLINE_ARGS, '-c', 'metering=off',
      '-c', 'passwordMinLength=14', '-c', 'mfa=required']).templates['OpenWebUI-Auth'];
    expect(pool(auth).Policies.PasswordPolicy.MinimumLength).toBe(14);
    expect(pool(auth).MfaConfiguration).toBe('ON');
    expect(pool(auth).EnabledMfas).toEqual(['SOFTWARE_TOKEN_MFA']);
  }, TIMEOUT);

  test('deploy.config.json sets them, as a number or as text', () => {
    const s = withConfigFile({ passwordMinLength: 12, mfa: 'required' }, ['-c', 'metering=off']);
    if (s.status !== 0) throw new Error(s.output);
    expect(pool(s.templates['OpenWebUI-Auth']).Policies.PasswordPolicy.MinimumLength).toBe(12);
    expect(pool(s.templates['OpenWebUI-Auth']).MfaConfiguration).toBe('ON');
  }, TIMEOUT);

  test('context is read before the file', () => {
    const s = withConfigFile({ passwordMinLength: '12', mfa: 'required' },
      ['-c', 'metering=off', '-c', 'mfa=optional', '-c', 'passwordMinLength=10']);
    if (s.status !== 0) throw new Error(s.output);
    expect(pool(s.templates['OpenWebUI-Auth']).Policies.PasswordPolicy.MinimumLength).toBe(10);
    expect(pool(s.templates['OpenWebUI-Auth']).MfaConfiguration).toBe('OPTIONAL');
  }, TIMEOUT);

  test('a named environment reads its own keys and not the plain ones', () => {
    const own = withConfigFile({ devPasswordMinLength: 16, devMfa: 'required', passwordMinLength: 12 },
      ['-c', 'metering=off', '-c', 'environment=dev']);
    if (own.status !== 0) throw new Error(own.output);
    expect(pool(own.templates['OpenWebUI-Dev-Auth']).Policies.PasswordPolicy.MinimumLength).toBe(16);
    expect(pool(own.templates['OpenWebUI-Dev-Auth']).MfaConfiguration).toBe('ON');

    const plain = withConfigFile({ passwordMinLength: 12, mfa: 'required' }, ['-c', 'metering=off', '-c', 'environment=dev']);
    if (plain.status !== 0) throw new Error(plain.output);
    expect(pool(plain.templates['OpenWebUI-Dev-Auth']).Policies.PasswordPolicy.MinimumLength).toBe(8);
    expect(pool(plain.templates['OpenWebUI-Dev-Auth']).MfaConfiguration).toBe('OPTIONAL');
  }, 2 * TIMEOUT);

  test('a required second factor is refused with metering on, and names the setting', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=on', '-c', 'mfa=required']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('mfa must be optional with metering=on');
  }, TIMEOUT);

  test('a length over the canaries\' password is refused with metering on, and names the setting', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=on', '-c', 'passwordMinLength=25']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('passwordMinLength must be 24 or less with metering=on');
  }, TIMEOUT);

  test.each([
    ['7', 'passwordMinLength must be a whole number from 8 to 99, got "7".'],
    [100, 'passwordMinLength must be a whole number from 8 to 99, got 100.'],
    ['12.5', 'passwordMinLength must be a whole number from 8 to 99, got "12.5".'],
    ['long', 'passwordMinLength must be a whole number from 8 to 99, got "long".'],
    ['08', 'passwordMinLength must be a whole number from 8 to 99, got "08".'],
    [' 12', 'passwordMinLength must be a whole number from 8 to 99, got " 12".'],
    [-12, 'passwordMinLength must be a whole number from 8 to 99, got -12.'],
    [[12], 'passwordMinLength must be a whole number from 8 to 99, got [12].'],
    [true, 'passwordMinLength must be a whole number from 8 to 99, got true.'],
  ])('a length of %p is refused', (value, message) => {
    expect(() => checkedAuthSettings({ passwordMinLength: value }, { metering: false })).toThrow(message);
  });

  test.each(['on', 'REQUIRED', 'off', true, 1])('a second factor of %p is refused', (value) => {
    expect(() => checkedAuthSettings({ mfa: value }, { metering: false }))
      .toThrow(`mfa must be optional or required, got ${JSON.stringify(value)}.`);
  });

  test('the range is the whole one, as a number or as text; an empty value is the default', () => {
    expect(checkedAuthSettings({ passwordMinLength: 8, mfa: 'required' }, { metering: false }))
      .toEqual({ passwordMinLength: 8, mfa: 'required' });
    expect(checkedAuthSettings({ passwordMinLength: '99' }, { metering: false }).passwordMinLength).toBe(99);
    expect(checkedAuthSettings({ passwordMinLength: '', mfa: '' }, { metering: false })).toEqual(AUTH_SETTING_DEFAULTS);
  });

  test('with metering on, the length stops at the canaries\' password', () => {
    expect(CANARY_PASSWORD_LENGTH).toBe(24);
    expect(checkedAuthSettings({ passwordMinLength: 24 }, { metering: true }).passwordMinLength).toBe(24);
    expect(() => checkedAuthSettings({ passwordMinLength: 25 }, { metering: true }))
      .toThrow('passwordMinLength must be 24 or less with metering=on');
    expect(checkedAuthSettings({ passwordMinLength: 25 }, { metering: false }).passwordMinLength).toBe(25);
  });

  test('with the served check on, the pool is one its user can sign in to with a password of 24', () => {
    const check = { metering: false, servedCheck: true };
    expect(checkedAuthSettings({ passwordMinLength: 24 }, check).passwordMinLength).toBe(24);
    expect(() => checkedAuthSettings({ passwordMinLength: 25 }, check))
      .toThrow('passwordMinLength must be 24 or less with servedCheck=on, the length of the served check\'s password, got 25.');
    expect(() => checkedAuthSettings({ mfa: 'required' }, check))
      .toThrow('mfa must be optional with servedCheck=on');
    // With metering on as well, the module's message comes first, as before.
    expect(() => checkedAuthSettings({ mfa: 'required' }, { metering: true, servedCheck: true }))
      .toThrow('mfa must be optional with metering=on');
    expect(checkedAuthSettings({ passwordMinLength: 25, mfa: 'required' }, { metering: false, servedCheck: false }))
      .toEqual({ passwordMinLength: 25, mfa: 'required' });
  });
});

describe('the admin API\'s limits', () => {
  useConsolePlaceholder();

  test('deploy.config.json sets them on both stages, and a named environment reads its own keys', () => {
    const s = withConfigFile(
      { devAdminApiRateLimit: 5, devAdminApiBurstLimit: '20', adminApiRateLimit: 7, adminApiBurstLimit: 9 },
      ['-c', 'metering=on', '-c', 'environment=dev'],
    );
    if (s.status !== 0) throw new Error(s.output);
    const metering = s.templates['OpenWebUI-Dev-Metering'];
    const byName = stages(metering);
    for (const name of ['$default', 'api']) {
      expect(byName[name].DefaultRouteSettings).toEqual({ ThrottlingRateLimit: 5, ThrottlingBurstLimit: 20 });
    }
    // The log group carries the environment's name, like the stack's other names.
    const group = resourcesOfType(metering, 'AWS::Logs::LogGroup').filter((g) => g.id.startsWith('AdminApiAccessLog'));
    expect(group.map((g) => g.resource.Properties.LogGroupName))
      .toEqual(['/aws/vendedlogs/apigateway/dev-open-webui-metering-admin']);
  }, TIMEOUT);

  test.each([
    ['adminApiRateLimit', '0'],
    ['adminApiRateLimit', '050'],
    ['adminApiBurstLimit', -1],
    ['adminApiBurstLimit', { limit: 5 }],
    ['adminApiRateLimit', 10001],
    ['adminApiBurstLimit', '1.5'],
    ['adminApiBurstLimit', 'many'],
  ])('%s of %p is refused', (name, value) => {
    expect(() => checkedAdminApiSettings({ [name]: value }))
      .toThrow(`${name} must be a whole number from 1 to 10000, got ${JSON.stringify(value)}.`);
  });

  test('a burst under the rate is refused', () => {
    expect(() => checkedAdminApiSettings({ adminApiRateLimit: 200 }))
      .toThrow('adminApiBurstLimit must be adminApiRateLimit (200) or more, got 100.');
    expect(checkedAdminApiSettings({ adminApiRateLimit: '200', adminApiBurstLimit: 200 }))
      .toEqual({ adminApiRateLimit: 200, adminApiBurstLimit: 200 });
  });

  test('a bad limit stops the synthesis and names the setting', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=on', '-c', 'adminApiRateLimit=fast']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('adminApiRateLimit must be a whole number from 1 to 10000, got "fast".');
  }, TIMEOUT);
});

describe('the web search settings', () => {
  const settings = JSON.parse(read('config', 'app-settings.json'));

  test('the names are the ones the application reads', () => {
    expect(settings.operatorSettings).toEqual(expect.arrayContaining(['ENABLE_WEB_SEARCH', 'WEB_SEARCH_ENGINE']));
    for (const name of settings.operatorSettings) expect(name).not.toMatch(/^(ENABLE_)?RAG_WEB_SEARCH/);
  });

  test('appEnv gives them to the task', () => {
    const appEnv = JSON.stringify({ ENABLE_WEB_SEARCH: 'true', WEB_SEARCH_ENGINE: 'duckduckgo' });
    const compute = synthesized([...OFFLINE_ARGS, '-c', 'metering=off', '-c', `appEnv=${appEnv}`])
      .templates['OpenWebUI-Compute'];
    expect(appEnvironment(compute)).toMatchObject({ ENABLE_WEB_SEARCH: 'true', WEB_SEARCH_ENGINE: 'duckduckgo' });
  }, TIMEOUT);

  test('a name the application does not read is refused, by name', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=off',
      '-c', `appEnv=${JSON.stringify({ ENABLE_RAG_WEB_SEARCH: 'true' })}`]);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('ENABLE_RAG_WEB_SEARCH');
  }, TIMEOUT);
});

describe('the browser origin setting (CORS_ALLOW_ORIGIN)', () => {
  test('appEnv gives it to the task as written', () => {
    const value = 'https://chat.example.com;https://chat.example.org';
    const compute = synthesized([...OFFLINE_ARGS, '-c', 'metering=off', '-c', `appEnv=${JSON.stringify({ CORS_ALLOW_ORIGIN: value })}`])
      .templates['OpenWebUI-Compute'];
    expect(appEnvironment(compute).CORS_ALLOW_ORIGIN).toBe(value);
  }, TIMEOUT);
});

describe('the guides', () => {
  const guide = read('docs', 'AWS_DEPLOYMENT_GUIDE.md');
  const infraReadme = read('infra', 'README.md');

  test.each(['passwordMinLength', 'mfa', 'adminApiRateLimit', 'adminApiBurstLimit', 'commandLineClientPort'])(
    'the deployment guide and the infra README name the setting %s',
    (name) => {
      expect(guide).toContain(`\`${name}\``);
      expect(infraReadme).toContain(`| \`${name}\` |`);
    },
  );

  test('the deployment guide names the web search settings, the metering guide the admin API\'s log group', () => {
    expect(guide).toContain('`ENABLE_WEB_SEARCH=true`');
    expect(guide).toContain('`WEB_SEARCH_ENGINE=<engine>`');
    expect(read('docs', 'METERING.md')).toContain('/aws/vendedlogs/apigateway/open-webui-metering-admin');
  });

  test('the deployment guide names the browser origin setting and where its value is read', () => {
    expect(guide).toContain('`CORS_ALLOW_ORIGIN=https://<your application\'s address>`');
    expect(guide).toContain('Compute\nstack\'s `AppUrl` output');
  });

  test('the metering guide names the groups of the file', () => {
    const configured: string[] = JSON.parse(read('config', 'metering-groups.json')).groups;
    expect(configured).toEqual(['admin', 'power-users', 'basic-users']);
    const section = read('docs', 'METERING.md').split('## ').find((part) => part.includes('config/metering-groups.json')) ?? '';
    for (const group of configured) expect(section).toContain(`\`${group}\``);
  });
});
