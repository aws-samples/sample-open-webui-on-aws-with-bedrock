// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The gateway's group check, as bin/app.ts reads it (lib/gateway-settings.ts):
// the switch, the list, and the two things that stop a synthesis. The
// synthesized authorizer is held in test/sign-in-surface.test.ts.
import { AppSettings, loadAppSettings } from '../lib/app-settings';
import {
  GATEWAY_SETTING_DEFAULTS, METERING_CANARY_GROUP, checkDefaultUserRole, checkedGatewaySettings, permittedGroups,
} from '../lib/gateway-settings';

const settings = (roles: unknown): AppSettings => ({
  operatorSettings: [], derivedByStack: [],
  setByStack: roles === undefined ? {} : { OAUTH_ALLOWED_ROLES: roles as string },
});

describe('gatewayGroupCheck', () => {
  test('on by default, and for a value that is not given', () => {
    expect(GATEWAY_SETTING_DEFAULTS).toEqual({ groupCheck: true });
    for (const value of [undefined, null, '']) {
      expect(checkedGatewaySettings({ gatewayGroupCheck: value })).toEqual({ groupCheck: true });
    }
  });

  test('on and off, and nothing else', () => {
    expect(checkedGatewaySettings({ gatewayGroupCheck: 'on' })).toEqual({ groupCheck: true });
    expect(checkedGatewaySettings({ gatewayGroupCheck: 'off' })).toEqual({ groupCheck: false });
    for (const value of ['true', 'false', 'OFF', 'no', false, 0]) {
      expect(() => checkedGatewaySettings({ gatewayGroupCheck: value }))
        .toThrow(`gatewayGroupCheck must be 'on' or 'off', got ${JSON.stringify(value)}.`);
    }
  });
});

describe('the permitted groups', () => {
  test('the sample\'s own list: OAUTH_ALLOWED_ROLES of config/app-settings.json, split on commas', () => {
    const roles = loadAppSettings().setByStack.OAUTH_ALLOWED_ROLES;
    expect(permittedGroups(false)).toEqual(roles.split(','));
    expect(permittedGroups(false)).not.toContain(METERING_CANARY_GROUP);
  });

  test('the canaries\' group is last, and only with metering', () => {
    expect(METERING_CANARY_GROUP).toBe('metering-canary');
    expect(permittedGroups(true)).toEqual([...permittedGroups(false), 'metering-canary']);
    expect(permittedGroups(true, settings('admin,user'))).toEqual(['admin', 'user', 'metering-canary']);
    // A deployment whose own list already names it gets it once.
    expect(permittedGroups(true, settings('admin,metering-canary'))).toEqual(['admin', 'metering-canary']);
  });

  test('the served check\'s group is last, and only with the check on', () => {
    expect(permittedGroups(false, undefined, true)).toEqual([...permittedGroups(false), 'served-check']);
    expect(permittedGroups(true, undefined, true)).toEqual([...permittedGroups(false), 'metering-canary', 'served-check']);
    expect(permittedGroups(false, settings('admin,user'), false)).toEqual(['admin', 'user']);
    // The check's group is no role of the application: a list that names it
    // is refused with the check on, and is the deployment's own without it.
    expect(() => permittedGroups(false, settings('served-check,admin'), true))
      .toThrow('OAUTH_ALLOWED_ROLES names the group "served-check", which with servedCheck=on is the served check\'s own');
    expect(permittedGroups(false, settings('served-check,admin'), false)).toEqual(['served-check', 'admin']);
  });

  test('split as Open WebUI splits it: white space around a name and empty entries are dropped', () => {
    expect(permittedGroups(false, settings(' admin , user,,power-users, '))).toEqual(['admin', 'user', 'power-users']);
    expect(permittedGroups(false, settings('admin,admin'))).toEqual(['admin']);
  });

  test('every character the gateway takes in a match value passes', () => {
    expect(permittedGroups(false, settings('Team_1.eu:ops/a-b'))).toEqual(['Team_1.eu:ops/a-b']);
  });

  test.each([
    ['a space inside a name', 'admin,power users', 'power users'],
    ['a character outside the pattern', 'admin,ops@example', 'ops@example'],
    ['a non-ASCII letter', 'admin,équipe', 'équipe'],
  ])('%s stops the synthesis and the message says which name and why', (_case, roles, name) => {
    expect(() => permittedGroups(false, settings(roles))).toThrow(
      `OAUTH_ALLOWED_ROLES names the group ${JSON.stringify(name)}, which the gateway's group check cannot match: `
      + 'a name must fit ^[A-Za-z0-9_.:/-]+$. Rename the group, or turn the check off (gatewayGroupCheck=off).',
    );
  });

  test('no list, or a list that names nothing, stops the synthesis: the rule would refuse every token', () => {
    expect(() => permittedGroups(false, settings(undefined))).toThrow('OAUTH_ALLOWED_ROLES is not set');
    expect(() => permittedGroups(true, settings(' , '))).toThrow('names no group');
  });
});

describe('DEFAULT_USER_ROLE with the check on', () => {
  const on = { groupCheck: true };

  test.each(['user', 'admin'])('%j is refused, and the message names the two ways out', (role) => {
    expect(() => checkDefaultUserRole({ DEFAULT_USER_ROLE: role }, on)).toThrow(
      `appEnv.DEFAULT_USER_ROLE is ${JSON.stringify(role)} and the gateway's group check is on`,
    );
    expect(() => checkDefaultUserRole({ DEFAULT_USER_ROLE: role }, on)).toThrow('Drop DEFAULT_USER_ROLE from appEnv');
    expect(() => checkDefaultUserRole({ DEFAULT_USER_ROLE: role }, on)).toThrow('gatewayGroupCheck=off');
  });

  test('pending, an empty value, no value, and a value that is not one of the two roles as Open WebUI writes them pass', () => {
    for (const appEnv of [undefined, null, {}, { DEFAULT_USER_ROLE: 'pending' }, { DEFAULT_USER_ROLE: '' }, { WEBUI_NAME: 'user' }, { DEFAULT_USER_ROLE: 'User' }]) {
      expect(() => checkDefaultUserRole(appEnv, on)).not.toThrow();
    }
  });

  test('with the check off any role passes', () => {
    for (const role of ['user', 'admin']) {
      expect(() => checkDefaultUserRole({ DEFAULT_USER_ROLE: role }, { groupCheck: false })).not.toThrow();
    }
  });

  test('what is not an object of settings is left to the check that names it (lib/app-settings.ts)', () => {
    for (const appEnv of ['user', ['user'], 3]) {
      expect(() => checkDefaultUserRole(appEnv, on)).not.toThrow();
    }
  });
});
