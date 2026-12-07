// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The identity providers of the application's app client are a setting,
// `appClientIdentityProviders` (lib/app-client-settings.ts), held on the
// synthesized templates of the REAL composition root (bin/app.ts):
//
//  1. Without the setting the client is what it was before the setting
//     existed: every property is pinned, the pool's own directory alone.
//  2. With it the client names exactly the list, in its order, and nothing
//     else changes in any stack: the other properties of the client, the
//     canary's and the metering console's clients, and no provider resource.
//  3. It is one deployment's own: context, or deploy.config.json, where a
//     named environment reads its own key and not the plain one. Context
//     comes before the file, and a named environment's own context key
//     before the plain one.
//  4. A value that is not a list of distinct names stops the synthesis and
//     names the setting, from context and from the file alike.
//
// CloudFormation writes every property of an app client on each update, so
// (1) is also what an update makes of a client that was changed by hand.
//
// The provider names here are invented: the sample creates no provider.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { checkedAppClientIdentityProviders } from '../lib/app-client-settings';
import { useConsolePlaceholder } from './console-placeholder';
import {
  ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, PLACEHOLDER_HOST,
  Resource, Synthesis, Template, resourcesOfType, synthesize,
} from './offline';

const SETTING = 'appClientIdentityProviders';
const CLIENT = 'AWS::Cognito::UserPoolClient';

/** The app client's properties as they were before the setting existed. */
const CLIENT_WITHOUT_THE_SETTING = (clientName: string) => ({
  AllowedOAuthFlows: ['code'],
  AllowedOAuthFlowsUserPoolClient: true,
  AllowedOAuthScopes: ['openid', 'email', 'profile'],
  CallbackURLs: [`https://${PLACEHOLDER_HOST}/oauth/oidc/callback`],
  ClientName: clientName,
  ExplicitAuthFlows: ['ALLOW_USER_SRP_AUTH', 'ALLOW_REFRESH_TOKEN_AUTH'],
  GenerateSecret: true,
  LogoutURLs: [`https://${PLACEHOLDER_HOST}/auth`],
  PreventUserExistenceErrors: 'ENABLED',
  SupportedIdentityProviders: ['COGNITO'],
  UserPoolId: { Ref: 'OpenWebUIUserPoolFE4CF4A0' },
});

function succeeded(synthesis: Synthesis): Record<string, Template> {
  if (synthesis.status !== 0) throw new Error(`cdk synth failed:\n${synthesis.output}`);
  return synthesis.templates;
}

/** The application's app client: the one client of the Auth stack. */
function appClient(templates: Record<string, Template>, authStack = 'OpenWebUI-Auth'): Resource {
  const clients = resourcesOfType(templates[authStack], CLIENT);
  expect(clients.map((c) => c.id)).toEqual(['OpenWebUIClient5DCC942E']);
  return clients[0].resource;
}

/** The templates with the app client's provider list taken out. */
function withoutProviderList(templates: Record<string, Template>): Record<string, Template> {
  const copy: Record<string, Template> = JSON.parse(JSON.stringify(templates));
  delete appClient(copy).Properties.SupportedIdentityProviders;
  return copy;
}

/** Synthesis with a deploy.config.json of exactly this content. */
function synthesizeWithConfig(config: Record<string, unknown>, extra: string[]): Synthesis {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-idp-config-'));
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

describe('with metering on, so that every app client of the deployment is there', () => {
  useConsolePlaceholder();
  let without: Record<string, Template>;
  let withSetting: Record<string, Template>;

  beforeAll(() => {
    without = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'metering=on']));
    withSetting = succeeded(synthesize([
      ...OFFLINE_ARGS, '-c', 'metering=on', '-c', `${SETTING}=["ExampleProvider","COGNITO"]`,
    ]));
  }, 480_000);

  test('without the setting the app client is as it was: the pool\'s own directory alone', () => {
    expect(appClient(without).Properties).toEqual(CLIENT_WITHOUT_THE_SETTING('open-webui-app'));
  });

  test('with it the client names exactly the list, in its order', () => {
    expect(appClient(withSetting).Properties.SupportedIdentityProviders).toEqual(['ExampleProvider', 'COGNITO']);
  });

  test('and nothing else changes in any stack', () => {
    // The deployment's other app clients, the canary's and the metering
    // console's, are in this comparison.
    const names = Object.values(without)
      .flatMap((t) => resourcesOfType(t, CLIENT).map((c) => c.resource.Properties.ClientName));
    expect(names.sort()).toEqual(['metering-canary', 'metering-console', 'open-webui-app']);
    expect(withoutProviderList(withSetting)).toEqual(withoutProviderList(without));
  });

  test('the sample creates no identity provider, with the setting or without', () => {
    for (const templates of [without, withSetting]) {
      const types = Object.values(templates).flatMap((t) => Object.values(t.Resources).map((r) => r.Type));
      expect(types).not.toContain('AWS::Cognito::UserPoolIdentityProvider');
    }
  });
});

describe('the setting is one deployment\'s own', () => {
  test('deploy.config.json: a list under the plain key, for the default deployment', () => {
    const templates = succeeded(synthesizeWithConfig({ [SETTING]: ['ExampleProvider'] }, []));
    expect(appClient(templates).Properties).toEqual({
      ...CLIENT_WITHOUT_THE_SETTING('open-webui-app'),
      SupportedIdentityProviders: ['ExampleProvider'],
    });
  }, 240_000);

  test('a named environment reads its own key', () => {
    const templates = succeeded(synthesizeWithConfig(
      { [SETTING]: ['PlainKeyProvider'], devAppClientIdentityProviders: ['COGNITO', 'ExampleProvider'] },
      ['-c', 'environment=dev'],
    ));
    expect(appClient(templates, 'OpenWebUI-Dev-Auth').Properties).toEqual({
      ...CLIENT_WITHOUT_THE_SETTING('dev-open-webui-app'),
      SupportedIdentityProviders: ['COGNITO', 'ExampleProvider'],
    });
  }, 240_000);

  test('and not the plain key, which is the default deployment\'s', () => {
    const templates = succeeded(synthesizeWithConfig(
      { [SETTING]: ['PlainKeyProvider'] },
      ['-c', 'environment=dev'],
    ));
    expect(appClient(templates, 'OpenWebUI-Dev-Auth').Properties)
      .toEqual(CLIENT_WITHOUT_THE_SETTING('dev-open-webui-app'));
  }, 240_000);

  test('context comes before the file', () => {
    const templates = succeeded(synthesizeWithConfig(
      { [SETTING]: ['FileProvider'] },
      ['-c', `${SETTING}=["ContextProvider"]`],
    ));
    expect(appClient(templates).Properties.SupportedIdentityProviders).toEqual(['ContextProvider']);
  }, 240_000);

  test('a named environment: its own context key, then the plain context key, then the file', () => {
    const config = { devAppClientIdentityProviders: ['FileProvider'] };
    const plain = succeeded(synthesizeWithConfig(
      config, ['-c', 'environment=dev', '-c', `${SETTING}=["PlainContextProvider"]`],
    ));
    expect(appClient(plain, 'OpenWebUI-Dev-Auth').Properties.SupportedIdentityProviders)
      .toEqual(['PlainContextProvider']);
    const scoped = succeeded(synthesizeWithConfig(config, [
      '-c', 'environment=dev', '-c', `${SETTING}=["PlainContextProvider"]`,
      '-c', 'devAppClientIdentityProviders=["ScopedContextProvider"]',
    ]));
    expect(appClient(scoped, 'OpenWebUI-Dev-Auth').Properties.SupportedIdentityProviders)
      .toEqual(['ScopedContextProvider']);
  }, 480_000);
});

describe('a value that is not a list of distinct provider names stops the synthesis', () => {
  test('from context, and the message names the setting', () => {
    const synthesis = synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', `${SETTING}=[]`]);
    expect(synthesis.status).not.toBe(0);
    expect(synthesis.output).toContain(`${SETTING} is an empty list`);
    expect(synthesis.templates).toEqual({});
  }, 240_000);

  test('from deploy.config.json', () => {
    const synthesis = synthesizeWithConfig({ [SETTING]: ['ExampleProvider', 'ExampleProvider'] }, []);
    expect(synthesis.status).not.toBe(0);
    expect(synthesis.output).toContain(`${SETTING} names "ExampleProvider" twice`);
    expect(synthesis.templates).toEqual({});
  }, 240_000);
});

describe('the check of the value (lib/app-client-settings.ts)', () => {
  test.each([
    ['an empty list', [], /is an empty list/],
    ['the text of an empty list', '[]', /is an empty list/],
    ['a name that is not a string', ['COGNITO', 7], /each provider name is a string, got 7/],
    ['a list inside the list', [['ExampleProvider']], /each provider name is a string/],
    ['a null name', [null], /each provider name is a string, got null/],
    ['a duplicate', ['ExampleProvider', 'COGNITO', 'ExampleProvider'], /names "ExampleProvider" twice/],
    ['a duplicate, as text', '["COGNITO","COGNITO"]', /names "COGNITO" twice/],
    ['an empty name', [''], /1 to 32 characters/],
    ['a name with a space before it', [' ExampleProvider'], /no white space/],
    ['a name with a space after it', ['ExampleProvider '], /no white space/],
    ['a name with a space in it', ['Example Provider'], /no white space/],
    ['a name with a tab in it', ['Example\tProvider'], /no white space/],
    ['a name longer than Cognito takes', ['P'.repeat(33)], /1 to 32 characters/],
    ['the pool\'s own directory in another case', ['Cognito'], /is written COGNITO/],
    ['a bare name', 'ExampleProvider', /must be a JSON list of provider names/],
    ['names with commas', 'COGNITO,ExampleProvider', /must be a JSON list of provider names/],
    ['an object', { ExampleProvider: true }, /must be a JSON list of provider names/],
    ['the text of an object', '{"a":1}', /must be a JSON list of provider names/],
    ['a number', 3, /must be a JSON list of provider names/],
    ['true', true, /must be a JSON list of provider names/],
  ])('%s is refused', (_name, value, message) => {
    expect(() => checkedAppClientIdentityProviders(value)).toThrow(message);
    expect(() => checkedAppClientIdentityProviders(value)).toThrow(SETTING);
  });

  test.each([
    ['not given', undefined],
    ['null', null],
    ['an empty text', ''],
  ])('%s is no setting', (_name, value) => {
    expect(checkedAppClientIdentityProviders(value)).toBeUndefined();
  });

  test.each([
    ['a list', ['ExampleProvider'], ['ExampleProvider']],
    ['the text of a list', '["COGNITO","ExampleProvider"]', ['COGNITO', 'ExampleProvider']],
    ['a name of 32 characters', ['P'.repeat(32)], ['P'.repeat(32)]],
  ])('%s is taken as it is', (_name, value, expected) => {
    expect(checkedAppClientIdentityProviders(value)).toEqual(expected);
  });
});
