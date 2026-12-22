// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The gateway's group check, read from CDK context or deploy.config.json
 * (bin/app.ts) and checked here, before any stack is made.
 *
 * With the check on (the default) the gateway's authorizer refuses a token
 * whose `cognito:groups` claim holds none of the permitted groups: the
 * application's own roles (`OAUTH_ALLOWED_ROLES`) and, with metering, the
 * canary's group. Without it the gateway authorizes by app client alone, and
 * the group line is held by the application only.
 */
import { AppSettings, loadAppSettings } from './app-settings';
import { absent } from './data-settings';
import { SERVED_CHECK_GROUP } from './served-check-settings';

/** The group the metering canaries' users pass the check through (lib/gateway-stack.ts makes it). */
export const METERING_CANARY_GROUP = 'metering-canary';

/** What the gateway takes as a claim match value. */
const GROUP_NAME = /^[A-Za-z0-9_.:\/-]+$/;
/** The pattern as CloudFormation's reference and the README write it. */
const GROUP_NAME_SHOWN = '^[A-Za-z0-9_.:/-]+$';

/** Open WebUI roles that open the application to an account in no group. */
const ROLES_WITH_ACCESS = ['user', 'admin'];

export interface GatewaySettings {
  /** The authorizer carries the claim rule on `cognito:groups`. */
  groupCheck: boolean;
}

export const GATEWAY_SETTING_DEFAULTS: GatewaySettings = { groupCheck: true };

export function checkedGatewaySettings(raw: { gatewayGroupCheck?: unknown }): GatewaySettings {
  const value = raw.gatewayGroupCheck;
  if (absent(value)) return { ...GATEWAY_SETTING_DEFAULTS };
  if (value === 'on') return { groupCheck: true };
  if (value === 'off') return { groupCheck: false };
  throw new Error(`gatewayGroupCheck must be 'on' or 'off', got ${JSON.stringify(value)}.`);
}

/**
 * The groups the gateway permits: `OAUTH_ALLOWED_ROLES` of
 * config/app-settings.json, split on commas as Open WebUI splits it, and the
 * canary's group when metering is on, and the served check's group when the
 * check is on (lib/served-check-settings.ts). The gateway takes no list of its own:
 * the Compute stack's value is held equal to this file's by
 * test/deploy-by-cloudformation.test.ts and test/sign-in-surface.test.ts.
 */
export function permittedGroups(
  metering: boolean,
  settings: AppSettings = loadAppSettings(),
  servedCheck = false,
): string[] {
  const roles = settings.setByStack?.OAUTH_ALLOWED_ROLES;
  if (typeof roles !== 'string') {
    throw new Error('config/app-settings.json: setByStack.OAUTH_ALLOWED_ROLES is not set; the gateway\'s group check has no list.');
  }
  const groups = roles.split(',').map((name) => name.trim()).filter((name) => name !== '');
  if (groups.length === 0) {
    throw new Error('config/app-settings.json: setByStack.OAUTH_ALLOWED_ROLES names no group; the gateway\'s group check would refuse every token.');
  }
  for (const name of groups) {
    if (!GROUP_NAME.test(name)) {
      throw new Error(
        `config/app-settings.json: OAUTH_ALLOWED_ROLES names the group ${JSON.stringify(name)}, `
        + `which the gateway's group check cannot match: a name must fit ${GROUP_NAME_SHOWN}. `
        + 'Rename the group, or turn the check off (gatewayGroupCheck=off).',
      );
    }
  }
  if (servedCheck && groups.includes(SERVED_CHECK_GROUP)) {
    throw new Error(
      `config/app-settings.json: OAUTH_ALLOWED_ROLES names the group ${JSON.stringify(SERVED_CHECK_GROUP)}, `
      + 'which with servedCheck=on is the served check\'s own: its user would hold a role of the application. '
      + 'Rename the role, or leave servedCheck off.',
    );
  }
  return [...new Set([
    ...groups,
    ...(metering ? [METERING_CANARY_GROUP] : []),
    ...(servedCheck ? [SERVED_CHECK_GROUP] : []),
  ])];
}

/**
 * With the check on, a DEFAULT_USER_ROLE of `user` or `admin` is refused: a
 * new account would open the application with that role and, being in no
 * permitted group, get no model from the gateway.
 */
export function checkDefaultUserRole(appEnv: unknown, settings: GatewaySettings): void {
  if (!settings.groupCheck) return;
  if (appEnv === undefined || appEnv === null || typeof appEnv !== 'object' || Array.isArray(appEnv)) return;
  const role = (appEnv as Record<string, unknown>).DEFAULT_USER_ROLE;
  if (typeof role !== 'string' || !ROLES_WITH_ACCESS.includes(role)) return;
  throw new Error(
    `appEnv.DEFAULT_USER_ROLE is ${JSON.stringify(role)} and the gateway's group check is on: `
    + 'a new account would open the application with that role and, in no permitted group, '
    + 'be refused every model by the gateway. '
    + 'Drop DEFAULT_USER_ROLE from appEnv (new accounts then wait as pending until they are put in a group), '
    + 'or turn the check off (gatewayGroupCheck=off; with deploy.sh, --no-gateway-group-check or GATEWAY_GROUP_CHECK=off in .env).',
  );
}
