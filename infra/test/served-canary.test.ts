// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The served canary (metering/canary/index.py, MODE=served) and its one
// setting, `servedCanaryLanes` (lib/served-canary-settings.ts), held on the
// templates the REAL composition root (bin/app.ts) synthesizes:
//
//  1. With metering on there is a third canary function. It is the block
//     and capture canaries' code with its own mode, user, role and hourly
//     schedule, and it is told its lanes. (Its two alarms are held with the
//     other canaries', test/metering-durability.test.ts; what its role may
//     do in the pool, test/sign-in-surface.test.ts.)
//  2. Without the setting the lanes are the two whose default models an
//     account calls without a step of its own. With it they are exactly the
//     ones named, and nothing else changes in any stack.
//  3. A value that is not lanes and model ids stops the synthesis and names
//     the setting.
//  4. With metering off there is no such function, and the setting is not read.

import {
  SERVED_CANARY_LANE_DEFAULTS, SERVED_CANARY_LANES, checkedServedCanaryLanes,
} from '../lib/served-canary-settings';
import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Resource, Synthesis, Template, resourcesOfType, synthesize } from './offline';

const SETTING = 'servedCanaryLanes';
const ALL_THREE = {
  'chat/completions': 'openai.gpt-oss-120b',
  responses: 'openai.gpt-oss-120b',
  messages: 'anthropic.claude-haiku-4-5',
};

function succeeded(synthesis: Synthesis): Record<string, Template> {
  if (synthesis.status !== 0) throw new Error(`cdk synth failed:\n${synthesis.output}`);
  return synthesis.templates;
}

function canaries(templates: Record<string, Template>): Record<string, { id: string; resource: Resource }> {
  const found: Record<string, { id: string; resource: Resource }> = {};
  for (const fn of resourcesOfType(templates['OpenWebUI-Metering'], 'AWS::Lambda::Function')) {
    const mode = /^open-webui-metering-(\w+)-canary$/.exec(String(fn.resource.Properties.FunctionName));
    if (mode) found[mode[1]] = fn;
  }
  return found;
}

/** The templates with the served canary's lanes taken out. */
function withoutLanes(templates: Record<string, Template>): Record<string, Template> {
  const copy: Record<string, Template> = JSON.parse(JSON.stringify(templates));
  delete canaries(copy).served.resource.Properties.Environment.Variables.SERVED_LANES;
  return copy;
}

describe('the setting\'s values', () => {
  test('not given, the lanes are chat/completions and responses on open-weight models', () => {
    expect(SERVED_CANARY_LANE_DEFAULTS).toEqual({
      'chat/completions': 'qwen.qwen3-32b',
      responses: 'openai.gpt-oss-20b',
    });
    for (const value of [undefined, null, '']) {
      expect(checkedServedCanaryLanes(value)).toEqual(SERVED_CANARY_LANE_DEFAULTS);
    }
  });

  test('the default models are in the checked-in capability matrix, each on its lane, and every id of it is taken', () => {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    const matrix: Record<string, string[]> = require('../../config/model-capabilities.json');
    expect(matrix.chat_completions).toContain(SERVED_CANARY_LANE_DEFAULTS['chat/completions']);
    expect(matrix.responses).toContain(SERVED_CANARY_LANE_DEFAULTS.responses);
    for (const [lane, key] of [['chat/completions', 'chat_completions'], ['responses', 'responses'], ['messages', 'messages']]) {
      expect(matrix[key].length).toBeGreaterThan(0);
      for (const model of matrix[key]) {
        expect(checkedServedCanaryLanes({ [lane]: model })).toEqual({ [lane]: model });
      }
    }
  });

  test('an object, or the JSON text of one, names the lanes; they come back in the gateway\'s order', () => {
    const given = { messages: 'anthropic.claude-haiku-4-5', 'chat/completions': 'qwen.qwen3-32b' };
    for (const value of [given, JSON.stringify(given)]) {
      const lanes = checkedServedCanaryLanes(value);
      expect(lanes).toEqual(given);
      expect(Object.keys(lanes)).toEqual(['chat/completions', 'messages']);
    }
    expect(Object.keys(checkedServedCanaryLanes(ALL_THREE))).toEqual([...SERVED_CANARY_LANES]);
  });

  test.each([
    ['text that is not JSON', 'chat/completions', 'servedCanaryLanes must be a JSON object of lane to model id'],
    ['a list', ['chat/completions'], 'servedCanaryLanes must be a JSON object of lane to model id'],
    ['a number', 3, 'servedCanaryLanes must be a JSON object of lane to model id'],
    ['no lane', {}, 'servedCanaryLanes names no lane'],
    ['no lane, as text', '{}', 'servedCanaryLanes names no lane'],
    ['a lane the gateway has not', { embeddings: 'amazon.titan-embed' }, '"embeddings" is not a lane of the gateway'],
    ['a lane written with its path', { '/v1/responses': 'openai.gpt-oss-20b' }, 'is not a lane of the gateway'],
    ['a model that is not text', { responses: 3 }, 'the model of responses must be a model id'],
    ['an empty model', { responses: '' }, 'the model of responses must be a model id'],
    ['a model with the target prefix', { messages: 'bedrock/anthropic.claude-haiku-4-5' }, 'the model of messages must be a model id'],
    ['a model with white space', { responses: 'openai.gpt oss' }, 'the model of responses must be a model id'],
    ['a model without a provider', { responses: 'gpt-oss-20b' }, 'the model of responses must be a model id'],
    ['a model id of 129 characters', { responses: `openai.${'a'.repeat(122)}` }, 'the model of responses must be a model id'],
  ])('%s is refused', (_what, value, message) => {
    expect(() => checkedServedCanaryLanes(value)).toThrow(message);
  });
});

describe('with metering on', () => {
  useConsolePlaceholder();
  let without: Record<string, Template>;
  let withSetting: Record<string, Template>;

  beforeAll(() => {
    without = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'metering=on']));
    withSetting = succeeded(synthesize([
      ...OFFLINE_ARGS, '-c', 'metering=on', '-c', `${SETTING}=${JSON.stringify(ALL_THREE)}`,
    ]));
  }, 480_000);

  test('there are three canaries, and the served one is the others\' code with its own mode, user and role', () => {
    const found = canaries(without);
    expect(Object.keys(found).sort()).toEqual(['block', 'capture', 'served']);
    const { block, served } = found;
    expect(served.resource.Properties.Code).toEqual(block.resource.Properties.Code);
    for (const property of ['Handler', 'Runtime', 'Timeout', 'MemorySize']) {
      expect(served.resource.Properties[property]).toEqual(block.resource.Properties[property]);
    }
    const { MODE, USERNAME, SERVED_LANES, ...shared } = served.resource.Properties.Environment.Variables;
    expect(MODE).toBe('served');
    expect(USERNAME).toBe('metering-served-canary@example.invalid');
    const { MODE: blockMode, USERNAME: blockUser, ...blockShared } = block.resource.Properties.Environment.Variables;
    expect([blockMode, blockUser]).toEqual(['block', 'metering-block-canary@example.invalid']);
    expect(shared).toEqual(blockShared);
    expect(SERVED_LANES).toBeDefined();
    // Only the served canary is told lanes.
    expect(block.resource.Properties.Environment.Variables.SERVED_LANES).toBeUndefined();
    expect(found.capture.resource.Properties.Environment.Variables.SERVED_LANES).toBeUndefined();
    // A role of its own.
    const roles = Object.values(found).map((fn) => fn.resource.Properties.Role['Fn::GetAtt'][0]);
    expect(new Set(roles).size).toBe(3);
  });

  test('its role is granted what the block canary\'s is, and nothing on Bedrock', () => {
    const statementsOf = (mode: string) => {
      const role = canaries(without)[mode].resource.Properties.Role['Fn::GetAtt'][0];
      return resourcesOfType(without['OpenWebUI-Metering'], 'AWS::IAM::Policy')
        .filter((p) => (p.resource.Properties.Roles ?? []).some((r: any) => r.Ref === role))
        .flatMap((p) => p.resource.Properties.PolicyDocument.Statement as any[]);
    };
    const served = statementsOf('served');
    expect(served).toEqual(statementsOf('block'));
    // The request is the gateway's to send on: the canary calls the gateway
    // with its user's token, never a model with its role.
    const actions = served.flatMap((s) => [s.Action].flat() as string[]);
    expect(actions.filter((a) => /^(bedrock|bedrock-mantle|bedrock-agentcore)/.test(a))).toEqual([]);
  });

  test('a failed run of it is not tried again; the other canaries keep Lambda\'s retries', () => {
    const found = canaries(without);
    const configs = resourcesOfType(without['OpenWebUI-Metering'], 'AWS::Lambda::EventInvokeConfig')
      .map((c) => c.resource.Properties);
    expect(configs.filter((c) => c.FunctionName?.Ref === found.served.id)).toEqual([
      { FunctionName: { Ref: found.served.id }, MaximumRetryAttempts: 0, Qualifier: '$LATEST' },
    ]);
    for (const mode of ['block', 'capture']) {
      expect(configs.filter((c) => c.FunctionName?.Ref === found[mode].id)).toEqual([]);
    }
  });

  test('without the setting it calls the default lanes', () => {
    expect(JSON.parse(canaries(without).served.resource.Properties.Environment.Variables.SERVED_LANES))
      .toEqual(SERVED_CANARY_LANE_DEFAULTS);
  });

  test('with it, exactly the lanes named, and nothing else changes in any stack', () => {
    expect(JSON.parse(canaries(withSetting).served.resource.Properties.Environment.Variables.SERVED_LANES))
      .toEqual(ALL_THREE);
    expect(withoutLanes(withSetting)).toEqual(withoutLanes(without));
  });

  test('the dashboard shows its failures beside the other canaries\'', () => {
    const dashboards = resourcesOfType(without['OpenWebUI-Metering'], 'AWS::CloudWatch::Dashboard');
    expect(dashboards).toHaveLength(1);
    const body = JSON.stringify(dashboards[0].resource.Properties.DashboardBody);
    for (const metric of ['BlockCanaryFailure', 'CaptureCanaryFailure', 'ServedCanaryFailure']) {
      expect(body).toContain(metric);
    }
  });
});

describe('what stops the synthesis, and what does not', () => {
  useConsolePlaceholder();

  test('lanes that are not lanes, with metering on', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=on', '-c', `${SETTING}={"embeddings":"amazon.titan-embed"}`]);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('servedCanaryLanes: "embeddings" is not a lane of the gateway (chat/completions, responses, messages).');
  }, 240_000);

  test('with metering off there is no canary and the setting is not read', () => {
    const templates = succeeded(synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', `${SETTING}=not-lanes`]));
    expect(templates['OpenWebUI-Metering']).toBeUndefined();
  }, 240_000);
});
