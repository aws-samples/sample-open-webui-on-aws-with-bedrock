// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The identity of the Compute stack's task definition, held on the
// synthesized templates of the REAL composition root (bin/app.ts), for the
// default environment with metering on and for a named one with metering off.
//
// CloudFormation replaces an AWS::ECS::TaskDefinition on almost any change,
// and an update made with rollback off refuses every replacement. So the task
// definition has a logical id of its own (lib/compute-stack.ts,
// TASK_DEFINITION_LOGICAL_ID): a change of that id makes the update an
// addition and a removal in one family. What must NOT move with it:
//
//  1. The family. A deployment's service runs revisions of it, and the
//     circuit breaker returns to one of them. It is written out per stack and
//     does not follow the construct path.
//  2. The execution role, the task role and their policies. Revisions already
//     registered run as those roles: a new logical id for a role would remove
//     the role they name.
//  3. The service: the same resource, now on the new task definition.
//
// The ids and families below are literals on purpose. They are what deployed
// stacks hold; a change here is a decision about those stacks, not a refactor.
//
// The synth needs no AWS credentials (see compute-stack-image.test.ts).

import * as cdk from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { TASK_DEFINITION_FAMILIES, TASK_DEFINITION_LOGICAL_ID, taskDefinitionFamily } from '../lib/compute-stack';
import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Template, resourcesOfType, synthesize } from './offline';

const NEW_ID = 'TaskDefB';
// What CDK derives from the construct path `<stack>/TaskDef/Resource`, and
// what every deployment before this id held.
const CONSTRUCT_PATH_ID = 'TaskDef54694570';

const KEPT = {
  TaskDefExecutionRoleB4775C97: 'AWS::IAM::Role',
  TaskDefExecutionRoleDefaultPolicy0DBB737A: 'AWS::IAM::Policy',
  TaskRole30FC0FBB: 'AWS::IAM::Role',
  TaskRoleDefaultPolicy07FC53DE: 'AWS::IAM::Policy',
};
const SERVICE_ID = 'FargateServiceAC2B3B85';

// Two syntheses cover both stack names' forms and metering off and on; the
// stack has no other branch on the way to these resources. The families of
// all three stacks are held without a synthesis, further down.
describe.each([
  ['the default environment, metering on', 'OpenWebUI-Compute', 'OpenWebUIComputeTaskDefD509BE51', ['-c', 'metering=on']],
  ['-c environment=dev, metering off', 'OpenWebUI-Dev-Compute', 'OpenWebUIDevComputeTaskDefF1B07D34', ['-c', 'metering=off', '-c', 'environment=dev']],
])('the task definition of %s', (_what, stackName, family, extraArgs) => {
  useConsolePlaceholder();

  let compute: Template;
  beforeAll(() => {
    const s = synthesize([...OFFLINE_ARGS, ...extraArgs]);
    if (s.status !== 0) throw new Error(s.output);
    compute = s.templates[stackName];
  }, 240_000);

  test('is the only one, under the id written in the stack, and the construct-path id is gone', () => {
    expect(resourcesOfType(compute, 'AWS::ECS::TaskDefinition').map((t) => t.id)).toEqual([NEW_ID]);
    expect(compute.Resources[CONSTRUCT_PATH_ID]).toBeUndefined();
    // Nothing still names the old id, in any form (Ref, Fn::GetAtt, Fn::Sub,
    // DependsOn): a reference to it would fail the deployment.
    expect(JSON.stringify(compute)).not.toContain(CONSTRUCT_PATH_ID);
  });

  test('keeps its family, as a literal', () => {
    expect(compute.Resources[NEW_ID].Properties.Family).toBe(family);
    expect(taskDefinitionFamily(stackName)).toBe(family);
  });

  test('is what the one service runs', () => {
    const services = resourcesOfType(compute, 'AWS::ECS::Service');
    expect(services.map((s) => s.id)).toEqual([SERVICE_ID]);
    expect(services[0].resource.Properties.TaskDefinition).toEqual({ Ref: NEW_ID });
  });

  test('runs as the roles of the revisions before it: the four logical ids are the same', () => {
    for (const [id, type] of Object.entries(KEPT)) {
      expect({ id, type: compute.Resources[id]?.Type }).toEqual({ id, type });
    }
    const taskDefinition = compute.Resources[NEW_ID].Properties;
    expect(taskDefinition.ExecutionRoleArn).toEqual({ 'Fn::GetAtt': ['TaskDefExecutionRoleB4775C97', 'Arn'] });
    expect(taskDefinition.TaskRoleArn).toEqual({ 'Fn::GetAtt': ['TaskRole30FC0FBB', 'Arn'] });
  });
});

test('the logical id written in the stack is the one held here', () => {
  expect(TASK_DEFINITION_LOGICAL_ID).toBe(NEW_ID);
});

// The three stacks bin/app.ts can name may share an account and a Region.
test('no two environments share a family', () => {
  const families = Object.values(TASK_DEFINITION_FAMILIES);
  expect(Object.keys(TASK_DEFINITION_FAMILIES).sort()).toEqual(
    ['OpenWebUI-Compute', 'OpenWebUI-Dev-Compute', 'OpenWebUI-Prod-Compute'],
  );
  expect(new Set(families).size).toBe(families.length);
});

// Each literal is the name CDK derives from the path `<stack>/TaskDef`, which
// is the family every deployment made before the table has revisions under.
// Derived here from a bare construct at that path, without the app.
test.each([
  ['OpenWebUI-Compute', 'OpenWebUIComputeTaskDefD509BE51'],
  ['OpenWebUI-Dev-Compute', 'OpenWebUIDevComputeTaskDefF1B07D34'],
  ['OpenWebUI-Prod-Compute', 'OpenWebUIProdComputeTaskDefDF0D04F9'],
])('the family of %s is %s, the name deployments already have', (stackName, family) => {
  expect(taskDefinitionFamily(stackName)).toBe(family);
  const atThePath = new Construct(new cdk.Stack(new cdk.App(), stackName), 'TaskDef');
  expect(cdk.Names.uniqueId(atThePath)).toBe(family);
});

// No family is made up from a stack's name: one that only differs in a hyphen
// from another's, or that CDK would have named otherwise, is never registered
// without anyone choosing it.
test.each(['OpenWebUI-Staging-Compute', 'OpenWebUICompute', 'constructor', ''])(
  'a stack named "%s" has no family and is refused',
  (stackName) => {
    expect(() => taskDefinitionFamily(stackName)).toThrow(`No task definition family for the stack "${stackName}"`);
  },
);
