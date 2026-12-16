// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The command-line client is a setting, `commandLineClientPort`
// (lib/command-line-client-settings.ts), held on the synthesized templates
// of the REAL composition root (bin/app.ts):
//
//  1. Without the setting there is no such client and no output of it: the
//     Auth stack has the application's client alone.
//  2. With it the Auth stack gains one client, whose every property is
//     pinned here, its Managed Login style (Cognito's own values) and two
//     outputs. Nothing else changes in any stack (but CDK's own record of
//     the Auth stack's constructs, `CDKMetadata`): the
//     application's client, the pool, the other clients and the inference
//     gateway's authorizer, which does not name the new client.
//  3. Taking the setting out gives the templates of (1) again.
//  4. It is refused where the client would offer the pool's own directory:
//     without `appClientIdentityProviders`, or with `COGNITO` in that list.
//  5. It is one deployment's own, read like the other settings.
//
// The provider names here are invented: the sample creates no provider.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { checkedCommandLineClient } from '../lib/command-line-client-settings';
import { useConsolePlaceholder } from './console-placeholder';
import {
  ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS,
  Synthesis, Template, resourcesOfType, synthesize,
} from './offline';

const SETTING = 'commandLineClientPort';
const PROVIDERS = 'appClientIdentityProviders';
const CLIENT = 'AWS::Cognito::UserPoolClient';
const APP_CLIENT_ID = 'OpenWebUIClient5DCC942E';
const CLI_CLIENT_ID = 'CommandLineClient';
const CLI_STYLE_ID = 'CommandLineClientManagedLoginBranding';
const STYLE = 'AWS::Cognito::ManagedLoginBranding';
const CLI_OUTPUTS = ['CommandLineClientId', 'CommandLineClientCallbackUrl'];

/** Every property of the command-line client. A property more or less fails. */
const COMMAND_LINE_CLIENT = (clientName: string, port: number, providers: string[]) => ({
  AccessTokenValidity: 60,
  AllowedOAuthFlows: ['code'],
  AllowedOAuthFlowsUserPoolClient: true,
  AllowedOAuthScopes: ['openid'],
  CallbackURLs: [`http://localhost:${port}/callback`],
  ClientName: clientName,
  EnableTokenRevocation: true,
  ExplicitAuthFlows: ['ALLOW_REFRESH_TOKEN_AUTH'],
  GenerateSecret: false,
  IdTokenValidity: 60,
  PreventUserExistenceErrors: 'ENABLED',
  RefreshTokenValidity: 1,
  SupportedIdentityProviders: providers,
  TokenValidityUnits: { AccessToken: 'minutes', IdToken: 'minutes', RefreshToken: 'days' },
  UserPoolId: { Ref: 'OpenWebUIUserPoolFE4CF4A0' },
});

function succeeded(synthesis: Synthesis): Record<string, Template> {
  if (synthesis.status !== 0) throw new Error(`cdk synth failed:\n${synthesis.output}`);
  return synthesis.templates;
}

function authClientIds(templates: Record<string, Template>, authStack = 'OpenWebUI-Auth'): string[] {
  return resourcesOfType(templates[authStack], CLIENT).map((c) => c.id).sort();
}

/** The templates with the command-line client, its style and its outputs taken out. */
function withoutCommandLineClient(
  templates: Record<string, Template>, authStack = 'OpenWebUI-Auth',
): Record<string, Template> {
  const copy: Record<string, Template> = JSON.parse(JSON.stringify(templates));
  delete copy[authStack].Resources[CLI_CLIENT_ID];
  delete copy[authStack].Resources[CLI_STYLE_ID];
  for (const name of CLI_OUTPUTS) delete copy[authStack].Outputs?.[name];
  return copy;
}

/**
 * The templates without the one line the style changes outside itself: the
 * Auth stack's `CDKMetadata` is CDK's packed list of the constructs in the
 * stack, and the style's is one more. It is no resource of the account.
 */
function withoutAuthAnalytics(
  templates: Record<string, Template>, authStack = 'OpenWebUI-Auth',
): Record<string, Template> {
  const copy: Record<string, Template> = JSON.parse(JSON.stringify(templates));
  const metadata = copy[authStack].Resources.CDKMetadata;
  expect(metadata.Type).toBe('AWS::CDK::Metadata');
  expect(Object.keys(metadata.Properties)).toEqual(['Analytics']);
  delete metadata.Properties.Analytics;
  return copy;
}

/** Synthesis with a deploy.config.json of exactly this content. */
function synthesizeWithConfig(config: Record<string, unknown>, extra: string[]): Synthesis {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-cli-client-config-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(config));
    return synthesize([
      ...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
      '-c', `deployConfig=${file}`, '-c', 'metering=off', ...extra,
    ]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe('with metering and the served check on, so that every app client and authorizer is there', () => {
  useConsolePlaceholder();
  const base = [
    ...OFFLINE_ARGS, '-c', 'metering=on', '-c', 'servedCheck=on', '-c', `${PROVIDERS}=["ExampleProvider"]`,
  ];
  let without: Record<string, Template>;
  let withSetting: Record<string, Template>;

  beforeAll(() => {
    without = succeeded(synthesize(base));
    withSetting = succeeded(synthesize([...base, '-c', `${SETTING}=8976`]));
  }, 480_000);

  test('without the setting the Auth stack has the application\'s client alone, and no output of another', () => {
    expect(authClientIds(without)).toEqual([APP_CLIENT_ID]);
    for (const name of CLI_OUTPUTS) expect(without['OpenWebUI-Auth'].Outputs).not.toHaveProperty(name);
  });

  test('with it the Auth stack gains one client', () => {
    expect(authClientIds(withSetting)).toEqual([CLI_CLIENT_ID, APP_CLIENT_ID].sort());
  });

  test('whose every property is pinned', () => {
    const client = withSetting['OpenWebUI-Auth'].Resources[CLI_CLIENT_ID];
    expect(client.Type).toBe(CLIENT);
    expect(client.Properties).toEqual(COMMAND_LINE_CLIENT('open-webui-cli', 8976, ['ExampleProvider']));
    // Nothing beside the properties and CDK's path: no condition, policy or dependency.
    expect(Object.keys(client).sort()).toEqual(['Metadata', 'Properties', 'Type']);
  });

  test('and one Managed Login style, of Cognito\'s own values, beside the application\'s', () => {
    const styles = (t: Record<string, Template>) =>
      resourcesOfType(t['OpenWebUI-Auth'], STYLE).map((r) => r.id).sort();
    expect(styles(withSetting)).toEqual([...styles(without), CLI_STYLE_ID].sort());
    expect(styles(without)).toHaveLength(1);
    const style = withSetting['OpenWebUI-Auth'].Resources[CLI_STYLE_ID];
    expect(style.Properties).toEqual({
      UserPoolId: withSetting['OpenWebUI-Auth'].Resources[CLI_CLIENT_ID].Properties.UserPoolId,
      ClientId: { Ref: CLI_CLIENT_ID },
      UseCognitoProvidedValues: true,
    });
    expect(Object.keys(style).sort()).toEqual(['Metadata', 'Properties', 'Type']);
  });

  test('it has no secret, so nothing reads one: no secret resource and no attribute of it', () => {
    const text = JSON.stringify(withSetting);
    expect(text).not.toContain(`"${CLI_CLIENT_ID}","ClientSecret"`);
    const secrets = (t: Record<string, Template>) =>
      Object.values(t).flatMap((s) => resourcesOfType(s, 'AWS::SecretsManager::Secret').map((r) => r.id)).sort();
    expect(secrets(withSetting)).toEqual(secrets(without));
  });

  test('its id and its callback are outputs of the Auth stack', () => {
    const outputs = withSetting['OpenWebUI-Auth'].Outputs!;
    expect(outputs.CommandLineClientId.Value).toEqual({ Ref: CLI_CLIENT_ID });
    expect(outputs.CommandLineClientCallbackUrl.Value).toBe('http://localhost:8976/callback');
    // Not exported: no other stack reads either.
    expect(outputs.CommandLineClientId.Export).toBeUndefined();
    expect(outputs.CommandLineClientCallbackUrl.Export).toBeUndefined();
  });

  test('and nothing else changes in any stack: taking the setting out gives the same templates', () => {
    // The application's client, the pool, the canary's, the served check's
    // and the metering console's clients are in this comparison.
    const names = Object.values(without)
      .flatMap((t) => resourcesOfType(t, CLIENT).map((c) => c.resource.Properties.ClientName));
    expect(names.sort()).toEqual(['metering-canary', 'metering-console', 'open-webui-app', 'served-check']);
    // One line is left out on both sides, and it is the only one that
    // differs: CDK's own record of the stack's constructs.
    expect(withoutAuthAnalytics(withoutCommandLineClient(withSetting))).toEqual(withoutAuthAnalytics(without));
    expect(withSetting['OpenWebUI-Auth'].Resources.CDKMetadata.Properties.Analytics)
      .not.toEqual(without['OpenWebUI-Auth'].Resources.CDKMetadata.Properties.Analytics);
  });

  test('the lists of clients the gateway and the admin API accept are the same, and neither is empty', () => {
    // The comparison above holds it too; this one reads the lists.
    const accepted = (templates: Record<string, Template>): unknown[] => {
      const found: unknown[] = [];
      const walk = (value: unknown): void => {
        if (Array.isArray(value)) value.forEach(walk);
        else if (value && typeof value === 'object') {
          for (const [key, inner] of Object.entries(value)) {
            if (key === 'AllowedClients' || key === 'Audience') found.push(inner);
            walk(inner);
          }
        }
      };
      walk(templates);
      return found;
    };
    const lists = accepted(withSetting);
    expect(lists.length).toBeGreaterThanOrEqual(2);
    for (const list of lists) expect((list as unknown[]).length).toBeGreaterThan(0);
    expect(lists).toEqual(accepted(without));
    // No stack but Auth holds a reference to the client, by id or by export.
    for (const [stack, template] of Object.entries(withSetting)) {
      if (stack !== 'OpenWebUI-Auth') expect(JSON.stringify(template)).not.toContain(CLI_CLIENT_ID);
    }
    expect(JSON.stringify(withoutCommandLineClient(withSetting)['OpenWebUI-Auth'])).not.toContain(CLI_CLIENT_ID);
  });
});

describe('the setting is refused where the client would offer the pool\'s own directory', () => {
  test('without appClientIdentityProviders, from context', () => {
    const synthesis = synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', `${SETTING}=8976`]);
    expect(synthesis.status).not.toBe(0);
    expect(synthesis.output).toContain(`${SETTING} needs ${PROVIDERS}`);
    expect(synthesis.templates).toEqual({});
  }, 240_000);

  test('with COGNITO in the list, from deploy.config.json', () => {
    const synthesis = synthesizeWithConfig({ [SETTING]: 8976, [PROVIDERS]: ['ExampleProvider', 'COGNITO'] }, []);
    expect(synthesis.status).not.toBe(0);
    expect(synthesis.output).toContain(`${SETTING} is refused while ${PROVIDERS} names COGNITO`);
    expect(synthesis.templates).toEqual({});
  }, 240_000);

  test('a port that is none stops the synthesis and names the setting', () => {
    const synthesis = synthesize([
      ...OFFLINE_ARGS, '-c', 'metering=off', '-c', `${PROVIDERS}=["ExampleProvider"]`, '-c', `${SETTING}=on`,
    ]);
    expect(synthesis.status).not.toBe(0);
    expect(synthesis.output).toContain(`${SETTING} must be a whole number from 1024 to 65535, got "on"`);
    expect(synthesis.templates).toEqual({});
  }, 240_000);
});

describe('the setting is one deployment\'s own', () => {
  test('deploy.config.json: the plain key, a number, for the default deployment', () => {
    const templates = succeeded(synthesizeWithConfig({ [SETTING]: 8976, [PROVIDERS]: ['ExampleProvider'] }, []));
    expect(templates['OpenWebUI-Auth'].Resources[CLI_CLIENT_ID].Properties)
      .toEqual(COMMAND_LINE_CLIENT('open-webui-cli', 8976, ['ExampleProvider']));
  }, 240_000);

  test('a named environment reads its own keys, and the client carries its name and its providers', () => {
    const templates = succeeded(synthesizeWithConfig(
      {
        [SETTING]: 1111,
        devCommandLineClientPort: 49152,
        devAppClientIdentityProviders: ['ProviderOne', 'ProviderTwo'],
      },
      ['-c', 'environment=dev'],
    ));
    expect(authClientIds(templates, 'OpenWebUI-Dev-Auth')).toEqual([CLI_CLIENT_ID, APP_CLIENT_ID].sort());
    expect(templates['OpenWebUI-Dev-Auth'].Resources[CLI_CLIENT_ID].Properties)
      .toEqual(COMMAND_LINE_CLIENT('dev-open-webui-cli', 49152, ['ProviderOne', 'ProviderTwo']));
  }, 240_000);

  test('a named environment: its own context key, then the plain context key, then the file', () => {
    const config = { devCommandLineClientPort: 2001, devAppClientIdentityProviders: ['ExampleProvider'] };
    const port = (templates: Record<string, Template>) =>
      templates['OpenWebUI-Dev-Auth'].Resources[CLI_CLIENT_ID].Properties.CallbackURLs;
    const plain = succeeded(synthesizeWithConfig(config, ['-c', 'environment=dev', '-c', `${SETTING}=2002`]));
    expect(port(plain)).toEqual(['http://localhost:2002/callback']);
    const scoped = succeeded(synthesizeWithConfig(config, [
      '-c', 'environment=dev', '-c', `${SETTING}=2002`, '-c', 'devCommandLineClientPort=2003',
    ]));
    expect(port(scoped)).toEqual(['http://localhost:2003/callback']);
  }, 480_000);

  test('and not the plain key, which is the default deployment\'s', () => {
    const templates = succeeded(synthesizeWithConfig(
      { [SETTING]: 8976, devAppClientIdentityProviders: ['ExampleProvider'] },
      ['-c', 'environment=dev'],
    ));
    expect(authClientIds(templates, 'OpenWebUI-Dev-Auth')).toEqual([APP_CLIENT_ID]);
  }, 240_000);
});

describe('the check of the value (lib/command-line-client-settings.ts)', () => {
  const providers = ['ExampleProvider'];

  test.each([
    ['not given', undefined],
    ['null', null],
    ['an empty text', ''],
  ])('%s is no client, whatever the providers', (_name, value) => {
    expect(checkedCommandLineClient(value, providers)).toBeUndefined();
    expect(checkedCommandLineClient(value, undefined)).toBeUndefined();
    expect(checkedCommandLineClient(value, ['COGNITO'])).toBeUndefined();
  });

  test.each([
    ['a number', 8976, 8976],
    ['the text of a number', '8976', 8976],
    ['the first port offered', 1024, 1024],
    ['the last port', '65535', 65535],
  ])('%s is the port of the one callback', (_name, value, port) => {
    expect(checkedCommandLineClient(value, providers)).toEqual({
      port, callbackUrl: `http://localhost:${port}/callback`, identityProviders: ['ExampleProvider'],
    });
  });

  test('the providers are the application\'s list, in its order, as a copy', () => {
    const list = ['ProviderTwo', 'ProviderOne'];
    const client = checkedCommandLineClient(8976, list)!;
    expect(client.identityProviders).toEqual(['ProviderTwo', 'ProviderOne']);
    expect(client.identityProviders).not.toBe(list);
  });

  test.each([
    ['a privileged port', 1023],
    ['a port past the last', 65536],
    ['zero', 0],
    ['a negative number', -8976],
    ['a fraction', 8976.5],
    ['a leading zero', '08976'],
    ['a sign', '+8976'],
    ['a space', ' 8976'],
    ['hexadecimal', '0x2310'],
    ['an exponent', '1e4'],
    ['on', 'on'],
    ['true', true],
    ['a list', [8976]],
    ['an object', { port: 8976 }],
    ['a callback URL', 'http://localhost:8976/callback'],
  ])('%s is refused as a port', (_name, value) => {
    expect(() => checkedCommandLineClient(value, providers))
      .toThrow(`${SETTING} must be a whole number from 1024 to 65535`);
  });

  test('a port without appClientIdentityProviders is refused', () => {
    expect(() => checkedCommandLineClient(8976, undefined)).toThrow(`${SETTING} needs ${PROVIDERS}`);
  });

  test.each([
    ['COGNITO alone', ['COGNITO']],
    ['COGNITO first', ['COGNITO', 'ExampleProvider']],
    ['COGNITO last', ['ExampleProvider', 'COGNITO']],
  ])('a port with %s in the list is refused', (_name, list) => {
    expect(() => checkedCommandLineClient(8976, list))
      .toThrow(`${SETTING} is refused while ${PROVIDERS} names COGNITO`);
  });
});
