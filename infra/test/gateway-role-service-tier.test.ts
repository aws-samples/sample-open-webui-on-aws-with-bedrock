// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The service tier the gateway's own role may ask a model for, held on the
// templates the REAL composition root (bin/app.ts) synthesizes with the
// metering module off and on:
//
//  1. Metering on: the role denies inference that names a service tier other
//     than `default` (standard), and only that: a request that names no tier
//     is not matched. The module counts a call at the standard rate
//     (docs/METERING.md, "The service tier a request is forwarded at").
//  2. Metering off: the role is as it was. No deny, nothing about a tier.
//  3. What the role is allowed is the same in both, but for the interceptor
//     it invokes.
//
// Credential-free, the same way as `npm run synth:offline`.

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Template, synthesize } from './offline';

type Statement = { Sid?: string; Action: string | string[]; Resource: any; Effect: string; Condition?: any };

const GATEWAY = 'OpenWebUI-Gateway';

function gatewayTemplate(...extra: string[]): Template {
  const s = synthesize([...OFFLINE_ARGS, ...extra]);
  if (s.status !== 0) throw new Error(s.output);
  return s.templates[GATEWAY];
}

/** Every statement of every policy on the role the gateway runs as. */
function gatewayRoleStatements(template: Template): Statement[] {
  const gateway = Object.values(template.Resources).filter((r) => r.Type === 'AWS::BedrockAgentCore::Gateway');
  expect(gateway).toHaveLength(1);
  const role: string = gateway[0].Properties.RoleArn['Fn::GetAtt'][0];
  expect(template.Resources[role].Type).toBe('AWS::IAM::Role');
  expect(template.Resources[role].Properties.Policies ?? []).toEqual([]);
  expect(template.Resources[role].Properties.ManagedPolicyArns ?? []).toEqual([]);
  return Object.values(template.Resources)
    .filter((r) => r.Type === 'AWS::IAM::Policy' && (r.Properties.Roles as any[]).some((x) => x.Ref === role))
    .flatMap((r) => r.Properties.PolicyDocument.Statement as Statement[]);
}

describe('the service tier the gateway role may ask for', () => {
  useConsolePlaceholder();

  let off: Template;
  let on: Template;
  beforeAll(() => {
    off = gatewayTemplate();
    on = gatewayTemplate('-c', 'metering=on');
  }, 720_000);

  test('metering on: inference that names a tier other than default is denied, and nothing else is', () => {
    const denies = gatewayRoleStatements(on).filter((s) => s.Effect !== 'Allow');
    expect(denies).toEqual([{
      Sid: 'StandardServiceTierOnly',
      Effect: 'Deny',
      Action: 'bedrock-mantle:CreateInference',
      Resource: '*',
      Condition: {
        // Both must hold: the key is there, and it is not `default`. Without
        // the Null test a request that names no tier would be denied too.
        StringNotEquals: { 'bedrock-mantle:ServiceTier': 'default' },
        Null: { 'bedrock-mantle:ServiceTier': 'false' },
      },
    }]);
  });

  test('metering off: the role has no deny and names no tier', () => {
    const statements = gatewayRoleStatements(off);
    expect(statements.every((s) => s.Effect === 'Allow')).toBe(true);
    expect(JSON.stringify(off)).not.toContain('ServiceTier');
  });

  test('what the role is allowed differs only in the interceptor it invokes', () => {
    const allows = (t: Template) => gatewayRoleStatements(t).filter((s) => s.Effect === 'Allow');
    const model = (t: Template) => allows(t).filter((s) => ![s.Action].flat().some((a) => a.startsWith('lambda:')));
    expect(model(on)).toEqual(model(off));
    expect(model(off)).toEqual([{
      Action: ['bedrock-mantle:ListModels', 'bedrock-mantle:CreateInference'],
      Effect: 'Allow',
      Resource: {
        'Fn::Join': ['', [
          'arn:', { Ref: 'AWS::Partition' }, ':bedrock-mantle:', { Ref: 'AWS::Region' }, ':',
          { Ref: 'AWS::AccountId' }, ':project/*',
        ]],
      },
    }]);
    for (const t of [on, off]) {
      const invoke = allows(t).filter((s) => [s.Action].flat().some((a) => a.startsWith('lambda:')));
      expect(invoke.flatMap((s) => [s.Action].flat())).toEqual(['lambda:InvokeFunction']);
    }
  });
});
