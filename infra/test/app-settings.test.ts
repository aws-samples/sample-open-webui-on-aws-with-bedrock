// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The defaults of operator settings (config/app-settings.json,
 * `operatorDefaults`): given when `appEnv` leaves the name out, and only for
 * a name an operator may set. The synthesized task definition is read in
 * test/deploy-by-cloudformation.test.ts.
 */
import { AppSettings, checkedAppEnv, loadAppSettings, operatorDefaultsFor } from '../lib/app-settings';

const settings = (operatorDefaults?: Record<string, unknown>): AppSettings => ({
  operatorSettings: ['WEBUI_NAME', 'DEFAULT_USER_ROLE'],
  operatorDefaults: operatorDefaults as Record<string, string> | undefined,
  setByStack: { WEBUI_AUTH: 'true' },
  derivedByStack: ['WEBUI_URL'],
});

describe('operatorDefaultsFor', () => {
  test('the file as committed: DEFAULT_USER_ROLE=pending when the operator gives none', () => {
    expect(operatorDefaultsFor({})).toEqual({ DEFAULT_USER_ROLE: 'pending' });
    expect(operatorDefaultsFor({ WEBUI_NAME: 'Team Chat' })).toEqual({ DEFAULT_USER_ROLE: 'pending' });
    expect(loadAppSettings().operatorSettings).toContain('DEFAULT_USER_ROLE');
  });

  test('a name the operator gave a value gets no default', () => {
    expect(operatorDefaultsFor({ DEFAULT_USER_ROLE: 'user' })).toEqual({});
    expect(operatorDefaultsFor({ DEFAULT_USER_ROLE: 'pending' })).toEqual({});
  });

  // Open WebUI reads an empty DEFAULT_USER_ROLE as the role itself, and
  // deploy.sh drops an empty .env line: bare `-c appEnv` behaves the same.
  test('an empty value is not a value: the default stands, in the operator\'s place', () => {
    const operator = { DEFAULT_USER_ROLE: '', WEBUI_NAME: 'Team Chat' };
    expect(operatorDefaultsFor(operator)).toEqual({ DEFAULT_USER_ROLE: 'pending' });
    const merged = { ...operator, ...operatorDefaultsFor(operator) };
    expect(Object.entries(merged)).toEqual([['DEFAULT_USER_ROLE', 'pending'], ['WEBUI_NAME', 'Team Chat']]);
  });

  test('a file without operatorDefaults gives none', () => {
    expect(operatorDefaultsFor({}, settings())).toEqual({});
  });

  test.each([
    ['a name the stack sets', { WEBUI_AUTH: 'false' }, 'WEBUI_AUTH'],
    ['a name the stack derives', { WEBUI_URL: 'https://other.example.com' }, 'WEBUI_URL'],
    ['a name on no list', { ENABLE_PERSISTENT_CONFIG: 'false' }, 'ENABLE_PERSISTENT_CONFIG'],
  ])('a default for %s is refused: appEnv could not replace it', (_what, defaults, name) => {
    expect(() => operatorDefaultsFor({}, settings(defaults))).toThrow(`operatorDefaults.${name} is not under operatorSettings`);
  });

  test('a default that is not a string is refused', () => {
    expect(() => operatorDefaultsFor({}, settings({ DEFAULT_USER_ROLE: true }))).toThrow('must be a string');
  });
});

// Open WebUI reads CORS_ALLOW_ORIGIN from the environment only (config.py at
// v0.14.1): `;`-separated origins, `*` when unset. The sample passes the
// value as given and sets no default; Open WebUI itself checks each origin
// when it starts.
describe('CORS_ALLOW_ORIGIN', () => {
  test('the shipped file lists it as an operator setting, with no default', () => {
    const shipped = loadAppSettings();
    expect(shipped.operatorSettings).toContain('CORS_ALLOW_ORIGIN');
    expect(shipped.operatorDefaults ?? {}).not.toHaveProperty('CORS_ALLOW_ORIGIN');
    expect(shipped.setByStack).not.toHaveProperty('CORS_ALLOW_ORIGIN');
    expect(shipped.derivedByStack).not.toContain('CORS_ALLOW_ORIGIN');
  });

  test.each([
    ['one origin', 'https://chat.example.com'],
    ['a list', 'https://chat.example.com;https://chat.example.org'],
    ['a list, passed as written', 'a;b'],
  ])('checkedAppEnv passes %s unchanged', (_what, value) => {
    expect(checkedAppEnv({ CORS_ALLOW_ORIGIN: value }, {})).toEqual({ CORS_ALLOW_ORIGIN: value });
  });

  test('an origin with credentials in it is refused, as for any operator setting', () => {
    expect(() => checkedAppEnv({ CORS_ALLOW_ORIGIN: 'https://user:example-value@chat.example.com' }, {}))
      .toThrow('appEnv.CORS_ALLOW_ORIGIN: the value is a URL with credentials in it');
  });
});
