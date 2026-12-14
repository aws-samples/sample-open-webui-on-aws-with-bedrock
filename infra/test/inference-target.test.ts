// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The gateway's inference target, held on the templates the REAL composition
// root (bin/app.ts) synthesizes with metering and the model refresher off and
// on:
//
//  1. The target is CloudFormation's own type, with exactly the properties
//     named here. A property added to it fails this test: what the target
//     holds decides where the gateway sends model traffic and with whose
//     credentials.
//  2. The stack has no custom resource for the target: the one that made it
//     before, its provider, its function and that function's role are gone,
//     and no custom resource is given the gateway or names a target.
//  3. No function but the refresher holds an action on gateway targets.
//  4. The gateway keeps its logical id and its name: either changing replaces
//     the gateway, and with it the address every client has.
//
// Credential-free, the same way as `npm run synth:offline`.

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Resource, Template, resourcesOfType, synthesize } from './offline';

const GATEWAY = 'OpenWebUI-Gateway';
const TARGET_TYPE = 'AWS::BedrockAgentCore::GatewayTarget';
const GATEWAY_ID = { 'Fn::GetAtt': ['InferenceGateway', 'GatewayIdentifier'] };

const VARIANTS: Array<[string, string[]]> = [
  ['metering off, refresher off', []],
  ['metering off, refresher on', ['-c', 'enableModelRefresh=true']],
  ['metering on, refresher off', ['-c', 'metering=on']],
  ['metering on, refresher on', ['-c', 'metering=on', '-c', 'enableModelRefresh=true']],
];

function gatewayTemplate(extra: string[]): Template {
  const s = synthesize([...OFFLINE_ARGS, ...extra]);
  if (s.status !== 0) throw new Error(s.output);
  return s.templates[GATEWAY];
}

const dependsOn = (r: Resource): string[] => ([] as string[]).concat(r.DependsOn ?? []);

/** The logical ids a value refers to with Ref or Fn::GetAtt. */
function referred(value: unknown, into = new Set<string>()): Set<string> {
  if (Array.isArray(value)) {
    value.forEach((v) => referred(v, into));
  } else if (value && typeof value === 'object') {
    for (const [key, v] of Object.entries(value)) {
      if (key === 'Ref' && typeof v === 'string') into.add(v);
      else if (key === 'Fn::GetAtt' && Array.isArray(v)) into.add(v[0]);
      else if (key === 'Fn::GetAtt' && typeof v === 'string') into.add(v.split('.')[0]);
      else if (key === 'Fn::Sub') {
        const text: string = Array.isArray(v) ? v[0] : v;
        for (const m of String(text).matchAll(/\$\{([^!}.]+)[^}]*\}/g)) into.add(m[1]);
        if (Array.isArray(v)) referred(v[1], into);
      } else referred(v, into);
    }
  }
  return into;
}

// The control plane's actions on a gateway's targets. A statement holds one
// when its action, read as IAM reads it (`*` and `?`, any case), matches.
const TARGET_ACTIONS = [
  'CreateGatewayTarget', 'GetGatewayTarget', 'UpdateGatewayTarget', 'DeleteGatewayTarget',
  'ListGatewayTargets', 'SynchronizeGatewayTargets',
].map((a) => `bedrock-agentcore:${a}`);

function holdsTargetAction(action: string): boolean {
  const pattern = action.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.');
  const re = new RegExp(`^${pattern}$`, 'i');
  return TARGET_ACTIONS.some((a) => re.test(a));
}

/** The functions whose role has a statement with an action on gateway targets, by logical id. */
function functionsWithTargetActions(template: Template): string[] {
  const allows = (document: any): boolean => (document.Statement as any[])
    .filter((s) => s.Effect === 'Allow')
    .flatMap((s) => ([] as string[]).concat(s.Action))
    .some(holdsTargetAction);
  const functionRoles = new Set(Object.values(template.Resources)
    .filter((r) => r.Type === 'AWS::Lambda::Function')
    .map((r) => r.Properties.Role?.['Fn::GetAtt']?.[0]));
  const roles = new Set<string>();
  for (const [id, r] of Object.entries(template.Resources)) {
    if (r.Type === 'AWS::IAM::Policy' || r.Type === 'AWS::IAM::ManagedPolicy') {
      // A policy resource: its roles are named by reference.
      const attached = (r.Properties.Roles ?? []) as any[];
      expect([id, attached.filter((x) => typeof x?.Ref !== 'string')]).toEqual([id, []]);
      if (allows(r.Properties.PolicyDocument)) attached.forEach((x) => roles.add(x.Ref));
    }
    if (r.Type === 'AWS::IAM::Role') {
      // A role's own policies, read as the policy resources are.
      if (((r.Properties.Policies ?? []) as any[]).some((p) => allows(p.PolicyDocument))) roles.add(id);
      // A function's role has no managed policy but one of this template
      // (read above) or Lambda's execution policies, which hold log and
      // network-interface actions only: none brings an action this test does
      // not read.
      for (const arn of (functionRoles.has(id) ? r.Properties.ManagedPolicyArns ?? [] : []) as any[]) {
        if (typeof arn?.Ref === 'string' && template.Resources[arn.Ref]?.Type === 'AWS::IAM::ManagedPolicy') continue;
        expect([id, JSON.stringify(arn)]).toEqual([id, expect.stringMatching(
          /:iam::aws:policy\/service-role\/(AWSLambdaBasicExecutionRole|AWSLambdaVPCAccessExecutionRole)"/)]);
      }
    }
  }
  return Object.entries(template.Resources)
    .filter(([, r]) => r.Type === 'AWS::Lambda::Function' && roles.has(r.Properties.Role?.['Fn::GetAtt']?.[0]))
    .map(([id]) => id.replace(/[0-9A-F]{8}$/, ''))
    .sort();
}

describe.each(VARIANTS)('the inference target (%s)', (_name, extra) => {
  useConsolePlaceholder();

  let template: Template;
  beforeAll(() => {
    template = gatewayTemplate(extra);
  }, 240_000);

  test('the target is CloudFormation\'s own type, with these properties and no other', () => {
    const targets = resourcesOfType(template, TARGET_TYPE);
    expect(targets.map((t) => t.id)).toEqual(['InferenceTarget']);
    const { resource } = targets[0];
    expect(resource.Properties).toEqual({
      GatewayIdentifier: GATEWAY_ID,
      Name: 'bedrock',
      Description: { 'Fn::Join': ['', ['Inference target of ', { Ref: 'AWS::StackName' }]] },
      TargetConfiguration: { Inference: { Connector: { Source: { ConnectorId: 'bedrock-mantle' } } } },
      CredentialProviderConfigurations: [{ CredentialProviderType: 'GATEWAY_IAM_ROLE' }],
    });
    // Nothing beside the properties changes what CloudFormation does with it.
    // (The CDK's own note of the construct path is the one thing let by.)
    expect(Object.keys(resource).sort()).toEqual(['DependsOn', 'Metadata', 'Properties', 'Type']);
    expect(Object.keys(resource.Metadata)).toEqual(['aws:cdk:path']);
  });

  test('the target waits for the gateway role\'s policy and for nothing else it does not name', () => {
    const target = template.Resources.InferenceTarget;
    const rolePolicies = Object.entries(template.Resources)
      .filter(([id, r]) => r.Type === 'AWS::IAM::Policy' && id.startsWith('GatewayRoleDefaultPolicy'))
      .map(([id]) => id);
    expect(rolePolicies).toHaveLength(1);
    const role = template.Resources[rolePolicies[0]].Properties.Roles[0].Ref;
    expect(template.Resources.InferenceGateway.Properties.RoleArn).toEqual({ 'Fn::GetAtt': [role, 'Arn'] });
    // The role and its policy: the service lists the connector's models as
    // that role when it creates the target. No other resource is put before
    // the target, and none after it.
    expect([...dependsOn(target)].sort()).toEqual([...rolePolicies, role].sort());
    for (const [id, r] of Object.entries(template.Resources)) {
      if (id === 'InferenceTarget') continue;
      const waitsFor = new Set([...dependsOn(r), ...referred({ ...r, DependsOn: undefined })]);
      expect(waitsFor.has('InferenceTarget')).toBe(false);
    }
    expect(referred(template.Outputs ?? {}).has('InferenceTarget')).toBe(false);
  });

  test('the stack has no custom resource for the target', () => {
    // The custom resource of earlier releases, its provider's function, its
    // function and their roles and policies, by the ids they had.
    const gone = Object.keys(template.Resources)
      .filter((id) => /^(MantleTarget|TargetProvider|TargetProvisioner)/.test(id));
    expect(gone).toEqual([]);
    // Whatever its id: a custom resource is CloudFormation's custom type or a
    // `Custom::` one. None is given the gateway, and none has a property that
    // names a target or a connector.
    const custom = Object.entries(template.Resources)
      .filter(([, r]) => r.Type === 'AWS::CloudFormation::CustomResource' || r.Type.startsWith('Custom::'));
    for (const [id, r] of custom) {
      expect([id, [...referred(r.Properties)].filter((x) => x === 'InferenceGateway' || x === 'InferenceTarget')])
        .toEqual([id, []]);
      expect([id, Object.keys(r.Properties).filter((k) => /target|connector|gateway/i.test(k))]).toEqual([id, []]);
    }
    // Every custom resource of the stack, by type: the log retention of its
    // functions, and with metering on the Bedrock projects. A new one, of
    // either kind and under any id, fails here.
    const kinds = [...new Set(custom.map(([id, r]) => (r.Type === 'Custom::LogRetention' ? r.Type : `${r.Type} ${id}`)))];
    expect(kinds.sort()).toEqual([
      ...(extra.includes('metering=on') ? ['AWS::CloudFormation::CustomResource MeteringProjects'] : []),
      'Custom::LogRetention',
    ]);
  });

  test('no function but the refresher holds an action on gateway targets', () => {
    const refresher = extra.includes('enableModelRefresh=true') ? ['ModelRefresher'] : [];
    expect(functionsWithTargetActions(template)).toEqual(refresher);
  });

  test('the refresher\'s actions on targets are list, get and update, on this gateway and its targets', () => {
    const statements = Object.values(template.Resources)
      .filter((r) => r.Type === 'AWS::IAM::Policy')
      .flatMap((r) => r.Properties.PolicyDocument.Statement as any[])
      .filter((st) => ([] as string[]).concat(st.Action).some(holdsTargetAction));
    if (!extra.includes('enableModelRefresh=true')) {
      expect(statements).toEqual([]);
      return;
    }
    expect(statements).toHaveLength(1);
    expect(statements[0].Effect).toBe('Allow');
    expect([...statements[0].Action].sort()).toEqual([
      'bedrock-agentcore:GetGatewayTarget',
      'bedrock-agentcore:ListGatewayTargets',
      'bedrock-agentcore:UpdateGatewayTarget',
    ]);
    // Two resources, the gateway and its targets, each built on the gateway's id.
    expect(statements[0].Resource).toHaveLength(2);
    for (const resource of statements[0].Resource) {
      expect([...referred(resource)]).toContain('InferenceGateway');
      expect(JSON.stringify(resource)).toMatch(/:gateway\//);
    }
    expect(JSON.stringify(statements[0].Resource[1])).toContain('/target/*');
  });

  test('the gateway keeps its logical id and its name', () => {
    const gateways = resourcesOfType(template, 'AWS::BedrockAgentCore::Gateway');
    expect(gateways.map((g) => g.id)).toEqual(['InferenceGateway']);
    expect(gateways[0].resource.Properties.Name).toBe('open-webui-models');
  });
});
