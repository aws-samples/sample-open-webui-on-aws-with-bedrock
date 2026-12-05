// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// What an operator may set on the Open WebUI task, and how the image is named.
// The names live in config/app-settings.json, which deploy.sh reads too, so
// the script and the stack cannot disagree (test/deploy-by-cloudformation.test.ts holds
// the file against the synthesized task definition).
import * as fs from 'fs';
import * as path from 'path';

/**
 * An image reference pinned by digest: `name@sha256:<64 hex>`. A tag is not
 * accepted, because a task definition that carries a tag resolves it again at
 * every task launch, and Open WebUI migrates its database when it starts.
 */
export const IMAGE_BY_DIGEST = /^[a-z0-9][a-z0-9._\/:-]*@sha256:[0-9a-f]{64}$/;

/**
 * A URL that carries credentials: `scheme://user:password@host`, or a key in
 * the query (`?api_key=…`, `&token=…`). The same pattern as
 * scripts/deploy-settings.py, because a bare `cdk deploy` has only this check.
 * A check of the usual forms, not a proof that a value holds no credential.
 */
const URL_WITH_CREDENTIALS = /:\/\/[^\/@\s]*@|[?&][^=&\s]*(key|token|secret|password|passwd|credential)[^=&\s]*=/i;

export interface AppSettings {
  /** Names an operator may set (context `appEnv`). */
  operatorSettings: string[];
  /** Names the stack sets to a fixed value. */
  setByStack: Record<string, string>;
  /** Names the stack sets from its own resources. */
  derivedByStack: string[];
}

export function loadAppSettings(): AppSettings {
  const file = path.join(__dirname, '..', '..', 'config', 'app-settings.json');
  return JSON.parse(fs.readFileSync(file, 'utf-8')) as AppSettings;
}

/**
 * The operator's settings, checked. Throws on anything that is not a plain
 * setting: a name outside the list, a name the stack sets itself, a value that
 * is not a string, or a URL with credentials in it. Credentials never travel
 * as task environment: it is readable in the task definition.
 */
export function checkedAppEnv(
  appEnv: unknown,
  stackEnvironment: Record<string, string>,
  settings: AppSettings = loadAppSettings(),
): Record<string, string> {
  if (appEnv === undefined || appEnv === null) return {};
  if (typeof appEnv !== 'object' || Array.isArray(appEnv)) {
    throw new Error('appEnv must be an object of setting names and string values.');
  }
  const allowed = new Set(settings.operatorSettings);
  const checked: Record<string, string> = {};
  for (const [name, value] of Object.entries(appEnv as Record<string, unknown>)) {
    if (Object.prototype.hasOwnProperty.call(stackEnvironment, name)) {
      throw new Error(`appEnv.${name}: the stack sets ${name} itself; it cannot be overridden.`);
    }
    if (!allowed.has(name)) {
      throw new Error(
        `appEnv.${name}: not a setting this sample passes to the task `
        + `(allowed: ${settings.operatorSettings.join(', ')}). `
        + 'A credential is never passed as task environment.',
      );
    }
    if (typeof value !== 'string') {
      throw new Error(`appEnv.${name}: the value must be a string.`);
    }
    if (URL_WITH_CREDENTIALS.test(value)) {
      throw new Error(`appEnv.${name}: the value is a URL with credentials in it; task environment is not secret.`);
    }
    checked[name] = value;
  }
  return checked;
}
