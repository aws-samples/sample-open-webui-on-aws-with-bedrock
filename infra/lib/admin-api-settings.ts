// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The request limits of the metering module's admin API, read from CDK
 * context or deploy.config.json (bin/app.ts) and checked here, before any
 * stack is made: a value that is not what the setting takes stops the
 * synthesis and names the setting.
 */
import { absent } from './data-settings';

export interface AdminApiSettings {
  /** Requests a second, held over time: the default of each stage's routes. */
  adminApiRateLimit: number;
  /** The burst of requests above the rate: the default of each stage's routes. */
  adminApiBurstLimit: number;
}

// The console asks for a handful of things when a page opens and one for
// each action after that: a person, or several at once, stays far under
// these.
export const ADMIN_API_SETTING_DEFAULTS: AdminApiSettings = {
  adminApiRateLimit: 50,
  adminApiBurstLimit: 100,
};

export const ADMIN_API_LIMIT_RANGE = { min: 1, max: 10000 };

export function checkedAdminApiSettings(
  raw: { adminApiRateLimit?: unknown; adminApiBurstLimit?: unknown },
): AdminApiSettings {
  const settings: AdminApiSettings = {
    adminApiRateLimit: limit('adminApiRateLimit', raw.adminApiRateLimit),
    adminApiBurstLimit: limit('adminApiBurstLimit', raw.adminApiBurstLimit),
  };
  if (settings.adminApiBurstLimit < settings.adminApiRateLimit) {
    throw new Error(
      `adminApiBurstLimit must be adminApiRateLimit (${settings.adminApiRateLimit}) or more, `
      + `got ${settings.adminApiBurstLimit}.`,
    );
  }
  return settings;
}

function limit(name: keyof AdminApiSettings, value: unknown): number {
  if (absent(value)) return ADMIN_API_SETTING_DEFAULTS[name];
  // Context gives a string, the config file a number or a string.
  const text = typeof value === 'number' ? String(value) : value;
  const count = typeof text === 'string' && /^[1-9][0-9]*$/.test(text) ? Number(text) : NaN;
  const { min, max } = ADMIN_API_LIMIT_RANGE;
  if (!(count >= min && count <= max)) {
    throw new Error(`${name} must be a whole number from ${min} to ${max}, got ${JSON.stringify(value)}.`);
  }
  return count;
}
