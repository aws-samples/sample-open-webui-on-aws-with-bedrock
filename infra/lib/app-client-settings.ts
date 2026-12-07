// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The one setting `appClientIdentityProviders` (CDK context or
 * deploy.config.json, bin/app.ts), checked here before any stack is made:
 * the identity providers people may sign in with through the application's
 * app client (`open-webui-app`).
 *
 *  - not given: the client names the pool's own directory alone, `COGNITO`,
 *    as it always has.
 *  - a list of names: the client names exactly these. `COGNITO` is the
 *    pool's own directory (user name and password); any other name is an
 *    identity provider that already exists in the pool under that name
 *    (OIDC, SAML or social). The sample creates no provider: one that is
 *    named here and is not in the pool fails the Auth stack's update, and on
 *    a first deploy, where the pool is new and has none, its creation.
 *
 * CloudFormation writes every property of an app client on each update of
 * it, so a provider enabled on the client by hand is removed by the next
 * deploy that changes the client, unless it is named here.
 */
import { absent } from './data-settings';

/** The pool's own directory, as Cognito names it on an app client. */
export const COGNITO_PROVIDER = 'COGNITO';
/** Cognito's limit for a provider's name. */
const MAX_NAME_LENGTH = 32;

const SETTING = 'appClientIdentityProviders';
const FORM = `a JSON list of provider names, such as '["${COGNITO_PROVIDER}","MyProvider"]'`;

/**
 * @param raw a list, or the JSON text of one (context gives text).
 * @returns the names in the order given, or undefined when the setting is not given.
 */
export function checkedAppClientIdentityProviders(raw: unknown): string[] | undefined {
  if (absent(raw)) return undefined;
  let list: unknown = raw;
  if (typeof raw === 'string') {
    try {
      list = JSON.parse(raw);
    } catch {
      throw new Error(`${SETTING} must be ${FORM}, got ${JSON.stringify(raw)}.`);
    }
  }
  if (!Array.isArray(list)) {
    throw new Error(`${SETTING} must be ${FORM}, got ${JSON.stringify(raw)}.`);
  }
  if (list.length === 0) {
    throw new Error(
      `${SETTING} is an empty list: nobody could sign in through the app client. `
      + `Name at least one provider, or leave the setting out for ${COGNITO_PROVIDER} alone.`,
    );
  }
  const seen = new Set<string>();
  for (const name of list) {
    if (typeof name !== 'string') {
      throw new Error(`${SETTING}: each provider name is a string, got ${JSON.stringify(name)}.`);
    }
    if (name.length === 0 || name.length > MAX_NAME_LENGTH || /\s/.test(name)) {
      throw new Error(
        `${SETTING}: a provider name has 1 to ${MAX_NAME_LENGTH} characters and no white space, `
        + `got ${JSON.stringify(name)}.`,
      );
    }
    if (name !== COGNITO_PROVIDER && name.toUpperCase() === COGNITO_PROVIDER) {
      throw new Error(
        `${SETTING}: the pool's own directory is written ${COGNITO_PROVIDER}, got ${JSON.stringify(name)}.`,
      );
    }
    if (seen.has(name)) {
      throw new Error(`${SETTING} names ${JSON.stringify(name)} twice.`);
    }
    seen.add(name);
  }
  return list as string[];
}
