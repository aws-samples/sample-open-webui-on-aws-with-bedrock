// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The scheduled model refresher (`-c enableModelRefresh=true`), held on the
// templates the REAL composition root (bin/app.ts) synthesizes with the
// metering module off and on:
//
//  1. What the refresher may do, action by action. Base sample: read and
//     update the configuration of the models filter, on the function alone.
//     Metering module: read and write one partition of the metering table,
//     and NOTHING of Lambda: it cannot change the interceptor's code,
//     configuration, versions or alias, which change only by a deployment,
//     behind the canary.
//  2. The pricing refresher reads no function.
//  3. The interceptor and the pricing refresher are told the same thing about
//     the refresher's row, in both states of the flag.
//  4. The gateway stack still exports what earlier metering stacks imported:
//     without these two a deployment from such a version fails at the gateway
//     stack's update ("export … cannot be deleted as it is in use").
//
// Credential-free, the same way as `npm run synth:offline`.

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Resource, Template, synthesize } from './offline';

type Statement = { Action: string | string[]; Resource: any; Effect: string; Condition?: any };

const GATEWAY = 'OpenWebUI-Gateway';
const METERING = 'OpenWebUI-Metering';
const TABLE_ARN = {
  'Fn::Join': ['', [
    'arn:', { Ref: 'AWS::Partition' }, ':dynamodb:', { Ref: 'AWS::Region' }, ':', { Ref: 'AWS::AccountId' },
    ':table/open-webui-metering',
  ]],
};

function synth(...extra: string[]): Record<string, Template> {
  const s = synthesize([...OFFLINE_ARGS, ...extra]);
  if (s.status !== 0) throw new Error(s.output);
  return s.templates;
}

/** The one resource of `type` whose logical id starts with `prefix`. */
function one(template: Template, type: string, prefix: string): [string, Resource] {
  const found = Object.entries(template.Resources).filter(([id, r]) => r.Type === type && id.startsWith(prefix));
  expect(found.map(([id]) => id)).toHaveLength(1);
  return found[0];
}

/** Every statement of every policy attached to the role of function `prefix`. */
function statementsOf(template: Template, prefix: string): Statement[] {
  const [, fn] = one(template, 'AWS::Lambda::Function', prefix);
  const role = fn.Properties.Role['Fn::GetAtt'][0];
  expect(template.Resources[role].Properties.Policies ?? []).toEqual([]);
  if (prefix === 'ModelRefresher') {
    // And no managed policy but the one for the function's own logs.
    const managed = template.Resources[role].Properties.ManagedPolicyArns as unknown[];
    expect(managed).toHaveLength(1);
    expect(JSON.stringify(managed[0])).toMatch(/:iam::aws:policy\/service-role\/AWSLambdaBasicExecutionRole"/);
  }
  return Object.values(template.Resources)
    .filter((r) => r.Type === 'AWS::IAM::Policy' && (r.Properties.Roles as any[]).some((x) => x.Ref === role))
    .flatMap((r) => r.Properties.PolicyDocument.Statement as Statement[]);
}

const actions = (s: Statement) => ([] as string[]).concat(s.Action);
const service = (statements: Statement[], prefix: string) =>
  statements.filter((s) => actions(s).some((a) => a.startsWith(`${prefix}:`)));
const env = (template: Template, prefix: string) =>
  one(template, 'AWS::Lambda::Function', prefix)[1].Properties.Environment.Variables as Record<string, any>;

describe('the model refresher and the capability list', () => {
  useConsolePlaceholder();

  let off: Record<string, Template>;
  let on: Record<string, Template>;
  let onNoRefresh: Record<string, Template>;
  beforeAll(() => {
    off = synth('-c', 'enableModelRefresh=true');
    on = synth('-c', 'enableModelRefresh=true', '-c', 'metering=on');
    onNoRefresh = synth('-c', 'metering=on');
  }, 720_000);

  test('every statement of the refresher is allow, and the set of services is as expected', () => {
    for (const [templates, services] of [
      [off, ['bedrock-agentcore', 'bedrock-mantle', 'lambda', 'sns']],
      [on, ['bedrock-agentcore', 'bedrock-mantle', 'dynamodb', 'sns']],
    ] as const) {
      const statements = statementsOf(templates[GATEWAY], 'ModelRefresher');
      expect(statements.every((s) => s.Effect === 'Allow')).toBe(true);
      const seen = new Set(statements.flatMap(actions).map((a) => a.split(':')[0]));
      expect([...seen].sort()).toEqual(services);
    }
  });

  test('base sample: the refresher reads and updates the configuration of the models filter, and nothing else of Lambda', () => {
    const template = off[GATEWAY];
    const [filter] = one(template, 'AWS::Lambda::Function', 'ModelsFilter');
    const lambdaStatements = service(statementsOf(template, 'ModelRefresher'), 'lambda');
    expect(lambdaStatements).toEqual([{
      Action: ['lambda:GetFunctionConfiguration', 'lambda:UpdateFunctionConfiguration'],
      Effect: 'Allow',
      // The function alone: no version, no alias.
      Resource: { 'Fn::GetAtt': [filter, 'Arn'] },
    }]);

    const variables = env(template, 'ModelRefresher');
    expect(variables.INTERCEPTOR_FUNCTION_NAME).toEqual({ Ref: filter });
    expect(variables).not.toHaveProperty('CAPS_TABLE');
    expect(variables).not.toHaveProperty('INTERCEPTOR_ALIAS');
    // The models filter is the function the base sample has always had.
    expect(env(template, 'ModelsFilter')).not.toHaveProperty('MODEL_CAPS_ROW');
    expect(JSON.parse(env(template, 'ModelsFilter').MODEL_CAPS).chat_completions.length).toBeGreaterThan(0);
  });

  test('metering module: the refresher reads and writes one partition of the table, and nothing of Lambda', () => {
    const template = on[GATEWAY];
    const statements = statementsOf(template, 'ModelRefresher');
    expect(service(statements, 'lambda')).toEqual([]);
    expect(service(statements, 'dynamodb')).toEqual([{
      Action: ['dynamodb:GetItem', 'dynamodb:PutItem'],
      Effect: 'Allow',
      Resource: TABLE_ARN,
      Condition: { 'ForAllValues:StringEquals': { 'dynamodb:LeadingKeys': ['CONFIG#MODEL_CAPS'] } },
    }]);

    const variables = env(template, 'ModelRefresher');
    expect(variables.CAPS_TABLE).toBe('open-webui-metering');
    expect(variables).not.toHaveProperty('INTERCEPTOR_FUNCTION_NAME');
    expect(variables).not.toHaveProperty('INTERCEPTOR_ALIAS');
    // Nothing of the refresher names the interceptor, its versions or its alias.
    const [id, fn] = one(template, 'AWS::Lambda::Function', 'ModelRefresher');
    const role = fn.Properties.Role['Fn::GetAtt'][0];
    const mine = Object.entries(template.Resources)
      .filter(([rid, r]) => rid === id || rid === role
        || (r.Type === 'AWS::IAM::Policy' && (r.Properties.Roles as any[]).some((x) => x.Ref === role)));
    expect(JSON.stringify(mine)).not.toContain('MeteringInterceptor');
  });

  test('the table the refresher is granted is the metering table', () => {
    const [, table] = one(on[METERING], 'AWS::DynamoDB::Table', '');
    expect(table.Properties.TableName).toBe('open-webui-metering');
    expect(table.Properties.KeySchema).toEqual([
      { AttributeName: 'pk', KeyType: 'HASH' },
      { AttributeName: 'sk', KeyType: 'RANGE' },
    ]);
  });

  test('the other grants of the refresher are the same in both modes', () => {
    const rest = (templates: Record<string, Template>) =>
      statementsOf(templates[GATEWAY], 'ModelRefresher')
        .filter((s) => !actions(s).some((a) => a.startsWith('lambda:') || a.startsWith('dynamodb:')));
    expect(rest(on)).toEqual(rest(off));
    expect(rest(off).map(actions)).toEqual([
      ['bedrock-mantle:ListModels', 'bedrock-mantle:CreateInference'],
      ['bedrock-agentcore:ListGatewayTargets', 'bedrock-agentcore:GetGatewayTarget', 'bedrock-agentcore:UpdateGatewayTarget'],
      ['sns:Publish'],
    ]);
    // In both modes the first is on the account's bedrock-mantle projects, not on `*`.
    expect(rest(off)[0].Resource).toEqual({
      'Fn::Join': ['', [
        'arn:', { Ref: 'AWS::Partition' }, ':bedrock-mantle:', { Ref: 'AWS::Region' }, ':',
        { Ref: 'AWS::AccountId' }, ':project/*',
      ]],
    });
  });

  test('the pricing refresher reads no function', () => {
    for (const templates of [on, onNoRefresh]) {
      expect(service(statementsOf(templates[METERING], 'PricingRefresherFn'), 'lambda')).toEqual([]);
      expect(env(templates[METERING], 'PricingRefresherFn')).not.toHaveProperty('INTERCEPTOR_FUNCTION_NAME');
      expect(JSON.stringify(templates[METERING])).not.toContain('MeteringInterceptor');
    }
  });

  test('the interceptor and the pricing refresher are told the same about the row', () => {
    for (const [templates, value] of [[on, 'on'], [onNoRefresh, 'off']] as const) {
      const interceptor = env(templates[GATEWAY], 'MeteringInterceptorA');
      expect(interceptor.MODEL_CAPS_ROW).toBe(value);
      expect(env(templates[METERING], 'PricingRefresherFn').MODEL_CAPS_ROW).toBe(value);
      // The list is not in the interceptor's environment.
      expect(interceptor).not.toHaveProperty('MODEL_CAPS');
      expect(interceptor.TABLE).toBe('open-webui-metering');
    }
    // The interceptor already reads the table it reads the row from.
    const reads = service(statementsOf(on[GATEWAY], 'MeteringInterceptorA'), 'dynamodb');
    expect(reads).toHaveLength(1);
    expect(actions(reads[0])).toContain('dynamodb:GetItem');
    expect(reads[0].Condition).toBeUndefined();
  });

  test('the gateway stack still exports the function name and ARN that earlier metering stacks import', () => {
    // The names in the template of the version before this change. They are
    // written out: a name that changes is an export deleted.
    const kept: Record<string, any> = {
      'OpenWebUI-Gateway:ExportsOutputFnGetAttMeteringInterceptorA70D5E32Arn287A7601':
        { 'Fn::GetAtt': ['MeteringInterceptorA70D5E32', 'Arn'] },
      'OpenWebUI-Gateway:ExportsOutputRefMeteringInterceptorA70D5E326559D6B8':
        { Ref: 'MeteringInterceptorA70D5E32' },
    };
    for (const templates of [on, onNoRefresh]) {
      const exported = Object.fromEntries(
        Object.values(templates[GATEWAY].Outputs ?? {})
          .filter((o) => o.Export)
          .map((o) => [o.Export!.Name, o.Value]),
      );
      for (const [name, value] of Object.entries(kept)) {
        expect(exported[name]).toEqual(value);
      }
      expect(templates[GATEWAY].Resources.MeteringInterceptorA70D5E32.Type).toBe('AWS::Lambda::Function');
    }
  });
});
