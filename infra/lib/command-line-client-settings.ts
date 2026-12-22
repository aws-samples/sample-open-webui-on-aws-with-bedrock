// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The one setting `commandLineClientPort` (CDK context or
 * deploy.config.json, bin/app.ts), checked here before any stack is made: a
 * second app client of the pool, for a tool that signs a person in from a
 * terminal (lib/auth-stack.ts, `open-webui-cli`).
 *
 *  - not given: no such client, and the Auth stack's template is what it is
 *    without this setting.
 *  - a port, 1024 to 65535: the client is made, and its one callback is
 *    `http://localhost:<port>/callback`. The tool listens there for the
 *    answer of the sign-in.
 *
 * Such a client has no secret: a program on a person's machine cannot keep
 * one. So it offers only identity providers of the organization, the list
 * of `appClientIdentityProviders`, and is refused where that list is not
 * given or names the pool's own directory (`COGNITO`): the sample puts no
 * password form behind a client that anyone can use.
 *
 * The client is in no list of the inference gateway's authorizer: its
 * tokens are for a service the operator points at this pool.
 */
import { COGNITO_PROVIDER } from './app-client-settings';
import { absent } from './data-settings';

const SETTING = 'commandLineClientPort';
const PROVIDERS_SETTING = 'appClientIdentityProviders';

/** Ports below 1024 need privileges to listen on; 65535 is the last one. */
export const COMMAND_LINE_CLIENT_PORT_RANGE = { min: 1024, max: 65535 };

export interface CommandLineClient {
  /** The loopback port the tool listens on. */
  port: number;
  /** The one callback of the client. */
  callbackUrl: string;
  /** The providers the client offers: `appClientIdentityProviders`, as given. */
  identityProviders: string[];
}

/**
 * @param rawPort the setting's value: a number, or its text (context gives text).
 * @param appClientIdentityProviders the checked list of the application's client.
 * @returns the client to make, or undefined when the setting is not given.
 */
export function checkedCommandLineClient(
  rawPort: unknown,
  appClientIdentityProviders: string[] | undefined,
): CommandLineClient | undefined {
  if (absent(rawPort)) return undefined;
  const text = typeof rawPort === 'number' ? String(rawPort) : rawPort;
  const port = typeof text === 'string' && /^[1-9][0-9]*$/.test(text) ? Number(text) : NaN;
  const { min, max } = COMMAND_LINE_CLIENT_PORT_RANGE;
  if (!(port >= min && port <= max)) {
    throw new Error(
      `${SETTING} must be a whole number from ${min} to ${max}, got ${JSON.stringify(rawPort)}.`,
    );
  }
  if (!appClientIdentityProviders) {
    throw new Error(
      `${SETTING} needs ${PROVIDERS_SETTING}: the command-line client has no secret and offers only `
      + `the identity providers that list names, never the pool's own directory.`,
    );
  }
  if (appClientIdentityProviders.includes(COGNITO_PROVIDER)) {
    throw new Error(
      `${SETTING} is refused while ${PROVIDERS_SETTING} names ${COGNITO_PROVIDER}: the command-line `
      + `client has no secret, and the sample puts no password form behind such a client.`,
    );
  }
  return {
    port,
    callbackUrl: `http://localhost:${port}/callback`,
    identityProviders: [...appClientIdentityProviders],
  };
}
