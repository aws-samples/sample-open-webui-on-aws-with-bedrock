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
//  2. The custom resource that made the target before stays as the hand-over,
//     with properties from which the function code of an earlier release
//     makes the target again when the update is rolled back.
//  3. The hand-over, then the target, come after every other resource of the
//     stack.
//  4. No function but the hand-over's and the refresher holds an action on
//     gateway targets.
//  5. The gateway keeps its logical id and its name: either changing replaces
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
  const roles = new Set<string>();
  for (const r of Object.values(template.Resources)) {
    const documents: any[] = [];
    let attached: string[] = [];
    if (r.Type === 'AWS::IAM::Policy' || r.Type === 'AWS::IAM::ManagedPolicy') {
      documents.push(r.Properties.PolicyDocument);
      attached = ((r.Properties.Roles ?? []) as any[]).map((x) => x.Ref);
    }
    for (const document of documents) {
      const targetActions = (document.Statement as any[])
        .filter((s) => s.Effect === 'Allow')
        .flatMap((s) => ([] as string[]).concat(s.Action))
        .filter(holdsTargetAction);
      if (targetActions.length) attached.forEach((role) => roles.add(role));
    }
  }
  // No role carries a policy of its own: every statement is in a policy resource.
  for (const [id, r] of Object.entries(template.Resources)) {
    if (r.Type === 'AWS::IAM::Role' && JSON.stringify(r.Properties.Policies ?? []).includes('GatewayTarget')) {
      roles.add(id);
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

  test('the target is created after the gateway role\'s policy and after the hand-over', () => {
    const target = template.Resources.InferenceTarget;
    const rolePolicies = Object.entries(template.Resources)
      .filter(([id, r]) => r.Type === 'AWS::IAM::Policy' && id.startsWith('GatewayRoleDefaultPolicy'))
      .map(([id]) => id);
    expect(rolePolicies).toHaveLength(1);
    expect(dependsOn(target)).toEqual(expect.arrayContaining([...rolePolicies, 'MantleTarget']));
  });

  test('the hand-over is the earlier custom resource, with properties its earlier code makes a target from', () => {
    const custom = Object.entries(template.Resources).filter(([, r]) => r.Type === 'AWS::CloudFormation::CustomResource');
    const handOvers = custom.filter(([, r]) => 'HandOver' in r.Properties);
    expect(handOvers.map(([id]) => id)).toEqual(['MantleTarget']);
    const properties = handOvers[0][1].Properties;
    expect(Object.keys(properties).sort()).toEqual(
      ['ConnectorId', 'GatewayIdentifier', 'HandOver', 'ServiceToken', 'TargetName']);
    expect(properties.GatewayIdentifier).toEqual(GATEWAY_ID);
    expect(properties.HandOver).toBe('InferenceTarget');
    // What the resource had in every earlier release: the gateway, `bedrock`
    // and `bedrock-mantle` (the last two were also that code's defaults, so
    // leaving one out is no difference). A rollback of the hand-over makes
    // the target again only when the name or the connector differs.
    expect(properties.TargetName).toBe('bedrock');
    expect(typeof properties.ConnectorId).toBe('string');
    expect(properties.ConnectorId).not.toBe('bedrock-mantle');
    expect(properties.ConnectorId).not.toBe('');
  });

  test('the hand-over, then the target, come after every other resource of the stack', () => {
    const last = ['MantleTarget', 'InferenceTarget'];
    // AWS::CDK::Metadata is the CDK's record of its own version: it makes
    // nothing and is added after the stack's own code has run.
    const others = Object.keys(template.Resources)
      .filter((id) => !last.includes(id) && template.Resources[id].Type !== 'AWS::CDK::Metadata');
    expect(others.length).toBeGreaterThan(5);
    expect([...dependsOn(template.Resources.MantleTarget)].sort()).toEqual([...others].sort());
    // And nothing waits for either of the two but the target for the hand-over.
    for (const [id, r] of Object.entries(template.Resources)) {
      if (last.includes(id)) continue;
      const waitsFor = new Set([...dependsOn(r), ...referred({ ...r, DependsOn: undefined })]);
      expect(last.filter((x) => waitsFor.has(x))).toEqual([]);
    }
    expect(referred(template.Outputs ?? {}).has('InferenceTarget')).toBe(false);
    expect(referred(template.Outputs ?? {}).has('MantleTarget')).toBe(false);
  });

  test('no function but the hand-over\'s and the refresher holds an action on gateway targets', () => {
    const refresher = extra.includes('enableModelRefresh=true') ? ['ModelRefresher'] : [];
    expect(functionsWithTargetActions(template)).toEqual([...refresher, 'TargetProvisioner'].sort());
  });

  test('the gateway keeps its logical id and its name', () => {
    const gateways = resourcesOfType(template, 'AWS::BedrockAgentCore::Gateway');
    expect(gateways.map((g) => g.id)).toEqual(['InferenceGateway']);
    expect(gateways[0].resource.Properties.Name).toBe('open-webui-models');
  });
});
