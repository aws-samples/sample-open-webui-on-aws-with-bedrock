// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The user pool's settings an operator chooses, read from CDK context or
 * deploy.config.json (bin/app.ts) and checked here, before any stack is
 * made: a value that is not what the setting takes stops the synthesis and
 * names the setting.
 */
import { absent } from './data-settings';

/**
 * The length of the password the metering canaries' user is given
 * (lib/metering-stack.ts), and the served check's (lib/gateway-stack.ts).
 */
export const CANARY_PASSWORD_LENGTH = 24;

export interface AuthSettings {
  /**
   * The least number of characters of a password in the pool's own
   * directory. It is the rule for a password set from now on.
   */
  passwordMinLength: number;
  /**
   * `optional`: a person may add an authenticator app as a second factor.
   * `required`: every person of the pool's own directory signs in with one,
   * and a person who has none sets one up at the next sign-in. A person who
   * signs in through an external identity provider is not asked by the pool.
   */
  mfa: 'optional' | 'required';
}

// What the pool had before these were settings: a deployment that sets
// neither gets the same pool.
export const AUTH_SETTING_DEFAULTS: AuthSettings = {
  passwordMinLength: 8,
  mfa: 'optional',
};

/** The pool takes 6 to 99; less than the default is not offered. */
export const PASSWORD_MIN_LENGTH_RANGE = { min: AUTH_SETTING_DEFAULTS.passwordMinLength, max: 99 };

export function checkedAuthSettings(
  raw: { passwordMinLength?: unknown; mfa?: unknown },
  options: { metering: boolean; servedCheck?: boolean },
): AuthSettings {
  const settings: AuthSettings = {
    passwordMinLength: passwordMinLength(raw.passwordMinLength),
    mfa: mfa(raw.mfa),
  };
  // The metering canaries sign in to the pool's own directory with a
  // password alone, of a fixed length (lib/metering-stack.ts).
  if (options.metering && settings.mfa === 'required') {
    throw new Error(
      'mfa must be optional with metering=on: the metering canaries sign in with a password alone, '
      + 'and a pool that requires a second factor refuses them.',
    );
  }
  if (options.metering && settings.passwordMinLength > CANARY_PASSWORD_LENGTH) {
    throw new Error(
      `passwordMinLength must be ${CANARY_PASSWORD_LENGTH} or less with metering=on, the length of the `
      + `metering canaries' password, got ${JSON.stringify(raw.passwordMinLength)}.`,
    );
  }
  // The served check's user signs in the same way (lib/gateway-stack.ts).
  if (options.servedCheck && settings.mfa === 'required') {
    throw new Error(
      'mfa must be optional with servedCheck=on: the served check signs in with a password alone, '
      + 'and a pool that requires a second factor refuses it.',
    );
  }
  if (options.servedCheck && settings.passwordMinLength > CANARY_PASSWORD_LENGTH) {
    throw new Error(
      `passwordMinLength must be ${CANARY_PASSWORD_LENGTH} or less with servedCheck=on, the length of the `
      + `served check's password, got ${JSON.stringify(raw.passwordMinLength)}.`,
    );
  }
  return settings;
}

function passwordMinLength(value: unknown): number {
  if (absent(value)) return AUTH_SETTING_DEFAULTS.passwordMinLength;
  // Context gives a string, the config file a number or a string.
  const text = typeof value === 'number' ? String(value) : value;
  const length = typeof text === 'string' && /^[1-9][0-9]*$/.test(text) ? Number(text) : NaN;
  const { min, max } = PASSWORD_MIN_LENGTH_RANGE;
  if (!(length >= min && length <= max)) {
    throw new Error(
      `passwordMinLength must be a whole number from ${min} to ${max}, got ${JSON.stringify(value)}.`,
    );
  }
  return length;
}

function mfa(value: unknown): AuthSettings['mfa'] {
  if (absent(value)) return AUTH_SETTING_DEFAULTS.mfa;
  if (value !== 'optional' && value !== 'required') {
    throw new Error(`mfa must be optional or required, got ${JSON.stringify(value)}.`);
  }
  return value;
}
