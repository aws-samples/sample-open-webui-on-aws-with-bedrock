// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * A deployment by CloudFormation alone is a working one.
 *
 * Nothing runs after `cdk deploy` (test/deploy-script.test.ts), so the
 * templates carry what a script used to add afterwards: the application's
 * address in the task definition, the real callback on the app client, the
 * operator's settings, and names that keep two environments in one account
 * apart. These tests synthesize the real app (bin/app.ts) and read the
 * templates.
 */
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { useConsolePlaceholder } from './console-placeholder';
import {
  ADDRESS_ARGS, BASE_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, PLACEHOLDER_HOST, PLACEHOLDER_IMAGE,
  Synthesis, Template, appEnvironment, resourcesOfType, synthesize,
} from './offline';

const SETTINGS = JSON.parse(
  fs.readFileSync(path.join(__dirname, '..', '..', 'config', 'app-settings.json'), 'utf-8'),
) as {
  operatorSettings: string[]; operatorDefaults: Record<string, string>;
  setByStack: Record<string, string>; derivedByStack: string[];
};

const appClient = (auth: Template) => {
  const clients = resourcesOfType(auth, 'AWS::Cognito::UserPoolClient');
  expect(clients).toHaveLength(1);
  return clients[0].resource.Properties;
};
const output = (template: Template, key: string) => template.Outputs?.[key]?.Value;

/** `https://<the distribution's name><suffix>`, as CloudFormation resolves it. */
function expectDistributionUrl(compute: Template, value: any, suffix = ''): void {
  const parts = value?.['Fn::Join']?.[1] as any[];
  expect(value?.['Fn::Join']?.[0]).toBe('');
  expect(parts[0]).toBe('https://');
  const [id, attribute] = parts[1]['Fn::GetAtt'];
  expect(compute.Resources[id].Type).toBe('AWS::CloudFront::Distribution');
  expect(attribute).toBe('DomainName');
  expect(parts.slice(2).join('')).toBe(suffix);
}

describe('the default deployment, its address given with appHost', () => {
  let s: Synthesis;
  beforeAll(() => {
    s = synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', 'appEnv={"WEBUI_NAME":"Team Chat","ENABLE_SIGNUP":"false"}']);
  }, 240_000);

  test('synthesizes', () => {
    expect(s.output).toContain('Successfully synthesized');
    expect(s.status).toBe(0);
  });

  test('the task definition carries the application\'s address: the distribution\'s own name', () => {
    const compute = s.templates['OpenWebUI-Compute'];
    const env = appEnvironment(compute);
    expectDistributionUrl(compute, env.WEBUI_URL);
    expectDistributionUrl(compute, env.OPENID_REDIRECT_URI, '/oauth/oidc/callback');
    // Sign-out returns to the same host, at /auth.
    const signOut = JSON.stringify(env.WEBUI_AUTH_SIGNOUT_REDIRECT_URL);
    expect(signOut).toContain('&logout_uri=https://');
    expect(signOut).toContain(JSON.stringify(env.WEBUI_URL['Fn::Join'][1][1]));
    expect(signOut).toMatch(/\/auth"\]\]\}$/);
    // Never the placeholder the app client had before its first real address.
    expect(JSON.stringify(env)).not.toContain('localhost');
  });

  test('the task definition takes the client secret by reference to the Auth stack\'s secret', () => {
    const compute = s.templates['OpenWebUI-Compute'];
    const container = resourcesOfType(compute, 'AWS::ECS::TaskDefinition')[0].resource.Properties.ContainerDefinitions[0];
    const secret = (container.Secrets as any[]).find((x) => x.Name === 'OAUTH_CLIENT_SECRET');
    const exportName = secret.ValueFrom['Fn::ImportValue'] as string;
    const exported = Object.values(s.templates['OpenWebUI-Auth'].Outputs ?? {}).find((o) => o.Export?.Name === exportName);
    expect(exported).toBeDefined();
    const target = s.templates['OpenWebUI-Auth'].Resources[exported!.Value.Ref];
    expect(target.Type).toBe('AWS::SecretsManager::Secret');
    expect(target.Properties.Name).toBe('open-webui/app-client-secret');
    expect(appEnvironment(compute).OAUTH_CLIENT_SECRET).toBeUndefined();
  });

  test('the app client has the real callback and sign-out address, and the Auth stack shows it', () => {
    const auth = s.templates['OpenWebUI-Auth'];
    expect(appClient(auth).CallbackURLs).toEqual([`https://${PLACEHOLDER_HOST}/oauth/oidc/callback`]);
    expect(appClient(auth).LogoutURLs).toEqual([`https://${PLACEHOLDER_HOST}/auth`]);
    expect(output(auth, 'AppCallbackUrl')).toBe(`https://${PLACEHOLDER_HOST}/oauth/oidc/callback`);
    expect(s.warnings.filter((w) => w.includes('appHostPending'))).toEqual([]);
  });

  test('operator settings (appEnv) reach the task definition', () => {
    const env = appEnvironment(s.templates['OpenWebUI-Compute']);
    expect(env.WEBUI_NAME).toBe('Team Chat');
    expect(env.ENABLE_SIGNUP).toBe('false');
  });

  // Registration is open with selfSignUp=on and ENABLE_OAUTH_SIGNUP is true, so
  // the role of an account in no permitted group is this setting. The stack
  // names the value itself, whatever the image's own default is (pending, at
  // v0.11.3 and v0.13.5).
  test('an appEnv without DEFAULT_USER_ROLE: the task definition says pending, after the operator\'s settings', () => {
    expect(appEnvironment(s.templates['OpenWebUI-Compute']).DEFAULT_USER_ROLE).toBe('pending');
    const container = resourcesOfType(s.templates['OpenWebUI-Compute'], 'AWS::ECS::TaskDefinition')[0]
      .resource.Properties.ContainerDefinitions[0];
    expect((container.Environment as any[]).slice(-3).map((e) => e.Name))
      .toEqual(['WEBUI_NAME', 'ENABLE_SIGNUP', 'DEFAULT_USER_ROLE']);
    expect(SETTINGS.operatorDefaults).toEqual({ DEFAULT_USER_ROLE: 'pending' });
  });

  test('a default is given to operator settings only, so appEnv can replace each', () => {
    for (const name of Object.keys(SETTINGS.operatorDefaults)) expect(SETTINGS.operatorSettings).toContain(name);
  });

  // With WEBUI_AUTH off, Open WebUI signs every visitor in as an administrator.
  test('sign-in is on in the task definition, and is no operator setting', () => {
    expect(appEnvironment(s.templates['OpenWebUI-Compute']).WEBUI_AUTH).toBe('true');
    expect(SETTINGS.setByStack.WEBUI_AUTH).toBe('true');
    expect(SETTINGS.operatorSettings).not.toContain('WEBUI_AUTH');
  });

  // On, the orjson library parses each request body and renders each JSON
  // response; the image's default is on from v0.12.0 (PYSEC-2026-4403 to 4406).
  test('orjson is off in the task definition, and is no operator setting', () => {
    expect(appEnvironment(s.templates['OpenWebUI-Compute']).ENABLE_ORJSON).toBe('false');
    expect(SETTINGS.setByStack.ENABLE_ORJSON).toBe('false');
    expect(SETTINGS.operatorSettings).not.toContain('ENABLE_ORJSON');
  });

  // deploy.sh reads config/app-settings.json to tell a setting it may pass
  // from one the stack owns. The file is held to the template here, so the
  // script and the stack cannot drift apart.
  test('config/app-settings.json names exactly what the stack sets', () => {
    const env = appEnvironment(s.templates['OpenWebUI-Compute']);
    delete env.WEBUI_NAME;
    delete env.ENABLE_SIGNUP;
    for (const [name, value] of Object.entries(env)) {
      if (name in SETTINGS.setByStack) {
        expect({ [name]: value }).toEqual({ [name]: SETTINGS.setByStack[name] });
      } else if (name in SETTINGS.operatorDefaults) {
        expect({ [name]: value }).toEqual({ [name]: SETTINGS.operatorDefaults[name] });
      } else {
        expect(SETTINGS.derivedByStack).toContain(name);
      }
    }
    for (const name of Object.keys(SETTINGS.setByStack)) expect(Object.keys(env)).toContain(name);
    for (const name of SETTINGS.operatorSettings) {
      expect(Object.keys(SETTINGS.setByStack)).not.toContain(name);
      expect(SETTINGS.derivedByStack).not.toContain(name);
      // Not given in appEnv, an operator setting is in the task only by its default.
      if (!(name in SETTINGS.operatorDefaults)) expect(Object.keys(env)).not.toContain(name);
    }
  });
});

describe('a custom domain is the address', () => {
  let s: Synthesis;
  beforeAll(() => {
    s = synthesize([
      ...BASE_ARGS, ...IMAGE_ARGS, '-c', 'metering=off', '-c', 'domainName=chat.example.com',
      '-c', 'certificateArn=arn:aws:acm:us-east-1:111111111111:certificate/00000000-0000-0000-0000-000000000000',
    ]);
  }, 240_000);

  test('task definition and app client both name the domain, with no appHost given', () => {
    expect(s.output).toContain('Successfully synthesized');
    const env = appEnvironment(s.templates['OpenWebUI-Compute']);
    expect(env.WEBUI_URL).toBe('https://chat.example.com');
    expect(env.OPENID_REDIRECT_URI).toBe('https://chat.example.com/oauth/oidc/callback');
    expect(appClient(s.templates['OpenWebUI-Auth']).CallbackURLs).toEqual(['https://chat.example.com/oauth/oidc/callback']);
    expect(appClient(s.templates['OpenWebUI-Auth']).LogoutURLs).toEqual(['https://chat.example.com/auth']);
  });
});

describe('no address', () => {
  test.each([
    ['the default deployment', [] as string[]],
    ['a named environment', ['-c', 'environment=dev']],
    ['appHostPending that is not exactly true', ['-c', 'appHostPending=yes']],
  ])('%s: synth refuses and says what to pass', (_what, extra) => {
    const s = synthesize([...BASE_ARGS, ...IMAGE_ARGS, '-c', 'metering=off', ...extra]);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('No application address');
    expect(s.output).toContain('appHost');
  }, 240_000);

  test.each(['https://app.example.com/', 'App.Example.com', 'app..example.com'])(
    'appHost %s is refused: a lower-case host name, as the callback is compared exactly',
    (host) => {
      const s = synthesize([...BASE_ARGS, ...IMAGE_ARGS, '-c', 'metering=off', '-c', `appHost=${host}`]);
      expect(s.status).not.toBe(0);
      expect(s.output).toContain(`appHost must be a lower-case host name without scheme, port or path, got "${host}"`);
    },
    240_000,
  );

  // The distribution takes the alias only with a certificate: the callback
  // would name a host that the distribution does not serve.
  test('a domain without a certificate is refused', () => {
    const s = synthesize([...BASE_ARGS, ...IMAGE_ARGS, '-c', 'metering=off', '-c', 'domainName=chat.example.com']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('domainName "chat.example.com" needs certificateArn');
  }, 240_000);

  test('the first run of a new deployment says so (appHostPending=true): placeholder callback and a warning', () => {
    const s = synthesize([...BASE_ARGS, ...IMAGE_ARGS, '-c', 'metering=off', '-c', 'appHostPending=true']);
    expect(s.output).toContain('Successfully synthesized');
    const auth = s.templates['OpenWebUI-Auth'];
    expect(appClient(auth).CallbackURLs).toEqual(['https://localhost/oauth/oidc/callback']);
    expect(output(auth, 'AppCallbackUrl')).toBe('https://localhost/oauth/oidc/callback');
    const warnings = s.warnings.filter((w) => w.includes('appHostPending'));
    expect(warnings).toHaveLength(1);
    expect(warnings[0]).toContain('OpenWebUI-Auth');
    expect(warnings[0]).toContain('sign-in does not work yet');
    // The task definition does not wait for the second run: it has the address already.
    const compute = s.templates['OpenWebUI-Compute'];
    expectDistributionUrl(compute, appEnvironment(compute).WEBUI_URL);
  }, 240_000);
});

// deploy.sh keeps a deployment's image, address and settings in
// infra/deploy.config.json and bin/app.ts reads them there: the same route as
// a bare `cdk deploy` after it. `-c deployConfig=<file>` names a copy here.
describe('the config file: each deployment has its own image, address and settings', () => {
  const DEV_IMAGE = `ghcr.io/open-webui/open-webui@sha256:${'1'.repeat(64)}`;
  let dir: string;
  const withConfig = (config: Record<string, unknown>, extra: string[] = []) => {
    const file = path.join(dir, `config-${Object.keys(config).length}-${extra.length}.json`);
    fs.writeFileSync(file, JSON.stringify(config));
    return synthesize([...CREDENTIAL_FREE_ARGS, '-c', `deployConfig=${file}`, '-c', 'metering=off', ...extra]);
  };
  const BOTH = {
    openWebuiImage: PLACEHOLDER_IMAGE, appHost: 'default.example.net', appEnv: { WEBUI_NAME: 'Default Chat' },
    devOpenWebuiImage: DEV_IMAGE, devAppHost: 'dev.example.net', devAppEnv: { WEBUI_NAME: 'Dev Chat', DEFAULT_USER_ROLE: 'user' },
    // A deployment that gives new accounts the role `user` has the gateway's
    // group check off: with it on that role stops the synthesis
    // (lib/gateway-settings.ts, test/sign-in-surface.test.ts).
    devGatewayGroupCheck: 'off',
  };
  const read = (s: Synthesis, prefix: string) => {
    expect(s.output).toContain('Successfully synthesized');
    const compute = s.templates[`${prefix}Compute`];
    const taskDefs = resourcesOfType(compute, 'AWS::ECS::TaskDefinition');
    return {
      image: taskDefs[0].resource.Properties.ContainerDefinitions[0].Image,
      name: appEnvironment(compute).WEBUI_NAME,
      role: appEnvironment(compute).DEFAULT_USER_ROLE,
      callback: appClient(s.templates[`${prefix}Auth`]).CallbackURLs,
    };
  };
  beforeAll(() => { dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-config-test-')); });
  afterAll(() => fs.rmSync(dir, { recursive: true, force: true }));

  test('the default deployment reads the plain keys', () => {
    expect(read(withConfig(BOTH), 'OpenWebUI-')).toEqual({
      image: PLACEHOLDER_IMAGE, name: 'Default Chat', role: 'pending',
      callback: ['https://default.example.net/oauth/oidc/callback'],
    });
  }, 240_000);

  // devAppEnv gives DEFAULT_USER_ROLE: the operator's value, not the stack's default.
  test('a named environment reads its own keys, and its DEFAULT_USER_ROLE wins over the default', () => {
    const s = withConfig(BOTH, ['-c', 'environment=dev']);
    expect(read(s, 'OpenWebUI-Dev-')).toEqual({
      image: DEV_IMAGE, name: 'Dev Chat', role: 'user', callback: ['https://dev.example.net/oauth/oidc/callback'],
    });
    const container = resourcesOfType(s.templates['OpenWebUI-Dev-Compute'], 'AWS::ECS::TaskDefinition')[0]
      .resource.Properties.ContainerDefinitions[0];
    expect((container.Environment as any[]).filter((e) => e.Name === 'DEFAULT_USER_ROLE')).toHaveLength(1);
    // The operator's settings close the environment in the order given, as
    // before there were defaults: a deployment that names the setting gets
    // the task definition it had.
    expect((container.Environment as any[]).slice(-2)).toEqual([
      { Name: 'WEBUI_NAME', Value: 'Dev Chat' }, { Name: 'DEFAULT_USER_ROLE', Value: 'user' },
    ]);
  }, 240_000);

  test('the command line wins over the file, for a named environment too', () => {
    const s = withConfig(BOTH, ['-c', 'environment=dev', '-c', 'appHost=corrected.example.net']);
    expect(read(s, 'OpenWebUI-Dev-').callback).toEqual(['https://corrected.example.net/oauth/oidc/callback']);
  }, 240_000);

  test('a named environment does not take the default deployment\'s address, domain or image', () => {
    const defaults = { openWebuiImage: PLACEHOLDER_IMAGE, appHost: 'default.example.net', appEnv: { WEBUI_NAME: 'Default Chat' } };
    const noAddress = withConfig(defaults, ['-c', 'environment=dev']);
    expect(noAddress.status).not.toBe(0);
    expect(noAddress.output).toContain('No application address');

    const withDomain = {
      ...defaults, domainName: 'chat.example.com',
      certificateArn: 'arn:aws:acm:us-east-1:111111111111:certificate/00000000-0000-0000-0000-000000000000',
    };
    const noImage = withConfig(withDomain, ['-c', 'environment=dev', '-c', 'appHost=dev.example.net']);
    expect(noImage.status).not.toBe(0);
    expect(noImage.output).toContain('No Open WebUI image given');

    const s = withConfig(withDomain, ['-c', 'environment=dev', '-c', 'appHost=dev.example.net', '-c', `openWebuiImage=${DEV_IMAGE}`]);
    expect(read(s, 'OpenWebUI-Dev-')).toEqual({
      image: DEV_IMAGE, name: undefined, role: 'pending', callback: ['https://dev.example.net/oauth/oidc/callback'],
    });
    expect(JSON.stringify(s.templates['OpenWebUI-Dev-Compute'])).not.toContain('chat.example.com');
  }, 480_000);
});

describe('appEnv is held to the list of operator settings', () => {
  test.each([
    ['a name the stack sets', '{"OAUTH_ALLOWED_ROLES":"admin"}', 'OAUTH_ALLOWED_ROLES'],
    ['a name the stack derives', '{"WEBUI_URL":"https://other.example.com"}', 'WEBUI_URL'],
    ['a name outside the list', '{"OPENAI_API_KEYS":"example-value"}', 'OPENAI_API_KEYS'],
    ['a value that is not a string', '{"ENABLE_SIGNUP":false}', 'ENABLE_SIGNUP'],
    ['a URL that carries credentials', '{"OPENAI_API_BASE_URLS":"https://user:example-value@proxy.example.com/v1"}', 'OPENAI_API_BASE_URLS'],
    ['a URL with a key in its query', '{"OPENAI_API_BASE_URLS":"https://proxy.example.com/v1?api_key=example-value"}', 'OPENAI_API_BASE_URLS'],
    // Off, the application signs every visitor in as an administrator.
    ['sign-in switched off', '{"WEBUI_AUTH":"False"}', 'WEBUI_AUTH'],
    // On, orjson parses every request body (PYSEC-2026-4403 to 4406).
    ['orjson switched on', '{"ENABLE_ORJSON":"true"}', 'ENABLE_ORJSON'],
    ['something that is not an object', '["WEBUI_NAME"]', 'appEnv'],
  ])('%s: synth refuses, names it and does not print the value', (_what, appEnv, name) => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', `appEnv=${appEnv}`]);
    expect(s.status).not.toBe(0);
    // The refusal itself (cdk also echoes its own command line).
    const refusal = s.output.split('\n').filter((line) => line.startsWith('Error: '));
    expect(refusal).toHaveLength(1);
    expect(refusal[0]).toContain(name);
    expect(refusal[0]).not.toContain('example-value');
  }, 240_000);
});

describe('a named environment (-c environment=dev) with metering on', () => {
  useConsolePlaceholder();
  let s: Synthesis;
  beforeAll(() => {
    s = synthesize([...OFFLINE_ARGS, '-c', 'environment=dev', '-c', 'metering=on']);
  }, 240_000);

  // Properties that hold a name without being the resource's own name in the
  // account: a metric, a name inside another resource, a service's fixed name.
  const NOT_A_PHYSICAL_NAME = new Set([
    'AWS::CloudWatch::Alarm.MetricName',
    'AWS::IAM::Policy.PolicyName',
    'AWS::EC2::VPCEndpoint.ServiceName',
    'AWS::RDS::DBCluster.DatabaseName',
    'AWS::RDS::DBCluster.DBClusterParameterGroupName',
    'AWS::CodeDeploy::DeploymentGroup.DeploymentConfigName',
    'AWS::CloudFormation::CustomResource.TargetName',
    // The inference target's name is unique on its gateway only, and is the
    // prefix of the model ids (test/inference-target.test.ts holds it).
    'AWS::BedrockAgentCore::GatewayTarget.Name',
    'AWS::Cognito::UserPoolGroup.GroupName',
    'AWS::Lambda::Alias.Name',
    'AWS::ApiGatewayV2::Stage.StageName',
    'AWS::ApiGatewayV2::Authorizer.Name',
    'AWS::EC2::EIP.Domain',
  ]);
  const isReference = (v: any) => v && typeof v === 'object' && ('Ref' in v || 'Fn::GetAtt' in v || 'Fn::ImportValue' in v);
  // `dev-` at the start of the name or of one of its parts, or the stack's name.
  const CARRIES_PREFIX = /(^|["/-])dev-|OpenWebUI-?Dev/;

  test('every stack is named with the prefix', () => {
    expect(s.output).toContain('Successfully synthesized');
    expect(Object.keys(s.templates).sort()).toEqual(
      ['Auth', 'Compute', 'Data', 'Gateway', 'Metering', 'Network'].map((n) => `OpenWebUI-Dev-${n}`),
    );
  });

  test('no resource has a name without the prefix', () => {
    const named: string[] = [];
    const bare: string[] = [];
    for (const [stack, template] of Object.entries(s.templates)) {
      for (const [id, resource] of Object.entries(template.Resources)) {
        for (const [key, value] of Object.entries(resource.Properties ?? {})) {
          if (!/Name$|^Family$|^Domain$|Identifier$|^ReplicationGroupId$/.test(key)) continue;
          if (NOT_A_PHYSICAL_NAME.has(`${resource.Type}.${key}`) || isReference(value)) continue;
          // A log group named after a function it refers to.
          if (resource.Type === 'Custom::LogRetention' && key === 'LogGroupName') continue;
          const text = JSON.stringify(value);
          named.push(text);
          if (!CARRIES_PREFIX.test(text)) bare.push(`${stack} ${id} ${resource.Type}.${key} = ${text}`);
        }
      }
    }
    expect(bare).toEqual([]);
    // The walk found the names it is about.
    expect(named).toEqual(expect.arrayContaining([
      '"dev-open-webui-users"', '"dev-open-webui-app"', '"dev-metering-console"', '"dev-open-webui-cluster"',
      '"open-webui-dev-111111111111"',
    ]));
  });

  test('no export has a name without the prefix', () => {
    const exports = Object.values(s.templates).flatMap((t) => Object.values(t.Outputs ?? {}))
      .map((o) => o.Export?.Name).filter((n) => n !== undefined);
    expect(exports.length).toBeGreaterThan(10);
    for (const name of exports) expect(name).toMatch(/^OpenWebUI-Dev-/);
  });

  test('the client secret keeps its name: a deployed secret is not renamed', () => {
    const names = resourcesOfType(s.templates['OpenWebUI-Dev-Auth'], 'AWS::SecretsManager::Secret')
      .map((r) => r.resource.Properties.Name);
    expect(names).toEqual(['open-webui/dev-app-client-secret']);
  });

  test('with metering on, config/app-settings.json still covers every name the stack sets', () => {
    const env = appEnvironment(s.templates['OpenWebUI-Dev-Compute']);
    // No appEnv here: the only operator settings in the task are the defaults.
    expect(env.DEFAULT_USER_ROLE).toBe('pending');
    for (const name of Object.keys(env)) {
      if (name in SETTINGS.operatorDefaults) continue;
      expect([...Object.keys(SETTINGS.setByStack), ...SETTINGS.derivedByStack]).toContain(name);
      expect(SETTINGS.operatorSettings).not.toContain(name);
    }
    expect(Object.keys(env)).toEqual(expect.arrayContaining(['METERING_BUS', 'METERING_TABLE']));
  });
});
