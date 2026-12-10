// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The one setting `servedCanaryLanes` (CDK context or deploy.config.json,
 * bin/app.ts), checked here before any stack is made: the lanes the served
 * canary (metering/canary/index.py, MODE=served) sends its hourly request
 * on, and the model it asks on each. It is read only with metering on.
 *
 *  - not given: `chat/completions` and `responses`, each on an open-weight
 *    model that an account calls without a step of its own, so the canary
 *    reports OK on a new deployment.
 *  - a JSON object, lane to model id: exactly these lanes are called. The
 *    `messages` lane is named here by a deployment whose account can call an
 *    Anthropic model (the account's one-time use-case form is submitted).
 *
 * A lane whose model the account cannot call is answered 403 or 404 by the
 * gateway: the canary reports Failure every hour, with the lane, the status
 * and the error code in its log, until the lane is given a model the account
 * has or is left out.
 */
import { absent } from './data-settings';

/** The gateway's lanes (gateway/metering-interceptor/index.py). */
export const SERVED_CANARY_LANES = ['chat/completions', 'responses', 'messages'] as const;
export type ServedCanaryLane = (typeof SERVED_CANARY_LANES)[number];
export type ServedCanaryLanes = Partial<Record<ServedCanaryLane, string>>;

export const SERVED_CANARY_LANE_DEFAULTS: ServedCanaryLanes = {
  'chat/completions': 'qwen.qwen3-32b',
  responses: 'openai.gpt-oss-20b',
};

/** A model id as config/model-capabilities.json writes them, without the gateway's target prefix. */
const MODEL_ID = /^[a-z0-9][a-z0-9-]*\.[A-Za-z0-9][A-Za-z0-9._:-]*$/;
const MAX_MODEL_ID_LENGTH = 128;

const SETTING = 'servedCanaryLanes';
const FORM = 'a JSON object of lane to model id, such as '
  + `'${JSON.stringify({ ...SERVED_CANARY_LANE_DEFAULTS, messages: 'anthropic.claude-haiku-4-5' })}'`;

/**
 * @param raw an object, or the JSON text of one (context gives text).
 * @returns the lanes in the gateway's order, each with its model id.
 */
export function checkedServedCanaryLanes(raw: unknown): ServedCanaryLanes {
  if (absent(raw)) return { ...SERVED_CANARY_LANE_DEFAULTS };
  let given: unknown = raw;
  if (typeof raw === 'string') {
    try {
      given = JSON.parse(raw);
    } catch {
      throw new Error(`${SETTING} must be ${FORM}, got ${JSON.stringify(raw)}.`);
    }
  }
  if (given === null || typeof given !== 'object' || Array.isArray(given)) {
    throw new Error(`${SETTING} must be ${FORM}, got ${JSON.stringify(raw)}.`);
  }
  const entries = Object.entries(given as Record<string, unknown>);
  if (entries.length === 0) {
    throw new Error(
      `${SETTING} names no lane: the served canary would call nothing and report OK. `
      + 'Name at least one lane, or leave the setting out for the default lanes.',
    );
  }
  for (const [lane, model] of entries) {
    if (!(SERVED_CANARY_LANES as readonly string[]).includes(lane)) {
      throw new Error(
        `${SETTING}: ${JSON.stringify(lane)} is not a lane of the gateway (${SERVED_CANARY_LANES.join(', ')}).`,
      );
    }
    if (typeof model !== 'string' || model.length > MAX_MODEL_ID_LENGTH || !MODEL_ID.test(model)) {
      throw new Error(
        `${SETTING}: the model of ${lane} must be a model id as the catalog writes it `
        + `(provider.model, such as ${SERVED_CANARY_LANE_DEFAULTS['chat/completions']}; no bedrock/ prefix), `
        + `got ${JSON.stringify(model)}.`,
      );
    }
  }
  const lanes: ServedCanaryLanes = {};
  for (const lane of SERVED_CANARY_LANES) {
    const model = (given as Record<string, unknown>)[lane];
    if (model !== undefined) lanes[lane] = model as string;
  }
  return lanes;
}
