// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * `appClientSecretSerial`: which value of the app client's secret a
 * deployment is on, read from CDK context or deploy.config.json (bin/app.ts)
 * and checked here before any stack is made.
 *
 * The number is not the value and says nothing about it. A deployment with
 * the number it had changes nothing. One with another number has the Auth
 * stack's function make a new value (lib/auth-stack.ts), the service start
 * new tasks that read it, and the Compute stack delete the value before it
 * (lib/compute-stack.ts). Both stacks are given the number at synthesis, so
 * nothing about it crosses from one stack to the other as an export.
 */
import { absent } from './data-settings';

export const APP_CLIENT_SECRET_SERIAL_DEFAULT = 1;

export function checkedAppClientSecretSerial(value: unknown): number {
  if (absent(value)) return APP_CLIENT_SECRET_SERIAL_DEFAULT;
  // Context gives a string, the config file a number or a string.
  const text = typeof value === 'number' ? String(value) : value;
  const serial = typeof text === 'string' && /^[1-9][0-9]{0,8}$/.test(text) ? Number(text) : NaN;
  if (!Number.isInteger(serial)) {
    throw new Error(
      `appClientSecretSerial must be a whole number from 1 to 999999999, got ${JSON.stringify(value)}.`,
    );
  }
  return serial;
}
