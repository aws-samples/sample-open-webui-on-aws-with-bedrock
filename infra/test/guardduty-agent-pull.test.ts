// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// A Fargate task's execution role can pull the GuardDuty Runtime Monitoring
// agent, and nothing else from Amazon ECR (lib/guardduty-agent-pull.ts). Held
// on the synthesized templates of the REAL composition root (bin/app.ts), for
// the default configuration, with metering on and for a named environment:
//
//  1. Every Fargate task definition of the app has an execution role, and
//     that role's ECR statements are exactly two: the authorization token on
//     `*` (the action takes no resource) and the three image reads on the
//     agent's repository in the stack's partition and Region, any account.
//  2. The role is allowed nothing else in ECR: no managed policy, no inline
//     policy, no NotAction or NotResource, and no other statement whose
//     action pattern reaches an `ecr:` action.
//  3. Every service that runs the task definition is created after the
//     execution role's policy, so its first task starts with the pull.
//
// And on the statements themselves, in stacks of other environments: the
// partition and the Region are the stack's, never a literal.
//
// The synth needs no AWS credentials (see compute-stack-image.test.ts).

import * as cdk from 'aws-cdk-lib';
import { GUARDDUTY_FARGATE_AGENT_REPOSITORY, guardDutyAgentPullStatements } from '../lib/guardduty-agent-pull';
import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Resource, Template, resourcesOfType, synthesize } from './offline';

const TOKEN_STATEMENT = {
  Sid: 'GuardDutyAgentRegistryToken',
  Effect: 'Allow',
  Action: 'ecr:GetAuthorizationToken',
  Resource: '*',
};
const pullStatement = (partition: string, region: string) => ({
  Sid: 'GuardDutyAgentImagePull',
  Effect: 'Allow',
  Action: ['ecr:BatchCheckLayerAvailability', 'ecr:GetDownloadUrlForLayer', 'ecr:BatchGetImage'],
  Resource: `arn:${partition}:ecr:${region}:*:repository/aws-guardduty-agent-fargate`,
});

/** Whether an IAM action pattern (`*` and `?` wildcards, any case) reaches any action of Amazon ECR. */
function reachesEcr(pattern: string): boolean {
  // An action is `service:name`; a pattern with no colon can only be all `*`.
  const service = pattern.includes(':') ? pattern.slice(0, pattern.indexOf(':')) : pattern;
  const regex = new RegExp(
    '^' + service.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.') + '$',
    'i',
  );
  return regex.test('ecr');
}

/**
 * Every statement the role is allowed by, after checking that they are all in
 * AWS::IAM::Policy resources of its stack. What it can see: a policy of the
 * role's own template that names the role by `Ref`, which is how every policy
 * of this app is attached. One attached by the role's name, or from another
 * stack, would not be read.
 */
function statementsOf(template: Template, roleId: string): any[] {
  const role = template.Resources[roleId];
  expect(role.Type).toBe('AWS::IAM::Role');
  expect(role.Properties.ManagedPolicyArns ?? []).toEqual([]);
  expect(role.Properties.Policies ?? []).toEqual([]);
  const attachedTo = (r: Resource) => (r.Properties.Roles ?? []).some((ref: any) => ref.Ref === roleId);
  expect(resourcesOfType(template, 'AWS::IAM::ManagedPolicy').filter((p) => attachedTo(p.resource))).toEqual([]);
  return resourcesOfType(template, 'AWS::IAM::Policy')
    .filter((p) => attachedTo(p.resource))
    .flatMap((p) => p.resource.Properties.PolicyDocument.Statement as any[]);
}

describe.each([
  ['the default configuration', 'OpenWebUI-', ['-c', 'metering=off']],
  ['metering on', 'OpenWebUI-', ['-c', 'metering=on']],
  ['a named environment (-c environment=dev)', 'OpenWebUI-Dev-', ['-c', 'metering=off', '-c', 'environment=dev']],
])('the pull of the GuardDuty agent, %s', (_name, stackPrefix, extraArgs) => {
  useConsolePlaceholder();

  let templates: Record<string, Template>;
  /** Each Fargate task definition of the app, with its stack's template and its execution role's logical id. */
  let tasks: Array<{ stack: string; template: Template; id: string; roleId: string; policyIds: string[] }>;

  beforeAll(() => {
    const s = synthesize([...OFFLINE_ARGS, ...extraArgs]);
    if (s.status !== 0) throw new Error(s.output);
    templates = s.templates;
    tasks = [];
    for (const [stack, template] of Object.entries(templates)) {
      for (const { id, resource } of resourcesOfType(template, 'AWS::ECS::TaskDefinition')) {
        if (!(resource.Properties.RequiresCompatibilities ?? []).includes('FARGATE')) continue;
        const roleId = resource.Properties.ExecutionRoleArn?.['Fn::GetAtt']?.[0] as string | undefined;
        if (!roleId) throw new Error(`${stack}/${id}: the execution role is not a role of its own stack`);
        const policyIds = resourcesOfType(template, 'AWS::IAM::Policy')
          .filter((p) => (p.resource.Properties.Roles ?? []).some((ref: any) => ref.Ref === roleId))
          .map((p) => p.id);
        tasks.push({ stack, template, id, roleId, policyIds });
      }
    }
    // The tests below loop over the task definitions: none would pass them all.
    if (tasks.length === 0) throw new Error('the app has no Fargate task definition');
  }, 240_000);

  test('the app has its one Fargate task definition, in the Compute stack', () => {
    // A second one is not refused: the tests below hold it to the same grant.
    expect(tasks.map((t) => t.stack)).toContain(`${stackPrefix}Compute`);
  });

  test('the execution role holds the two statements exactly, and no other ECR action or resource', () => {
    for (const task of tasks) {
      const statements = statementsOf(task.template, task.roleId);
      // A Deny cannot widen the role, but an Allow by NotAction or NotResource can.
      expect(statements.filter((s) => s.Effect !== 'Allow' || 'NotAction' in s || 'NotResource' in s)).toEqual([]);
      const ecr = statements.filter((s) => [s.Action].flat().some((a: string) => reachesEcr(a)));
      expect(ecr).toEqual([TOKEN_STATEMENT, pullStatement('aws', 'us-east-1')]);
    }
  });

  test('a service starts its first task after the execution role has its policy', () => {
    for (const task of tasks) {
      expect(task.policyIds.length).toBeGreaterThan(0);
      const services = resourcesOfType(task.template, 'AWS::ECS::Service').filter(
        (s) => s.resource.Properties.TaskDefinition?.Ref === task.id,
      );
      expect(services.length).toBeGreaterThan(0);
      for (const service of services) {
        expect([service.resource.DependsOn ?? []].flat()).toEqual(expect.arrayContaining(task.policyIds));
      }
    }
  });
});

describe('the statements of the pull', () => {
  const statementsIn = (stack: cdk.Stack) =>
    guardDutyAgentPullStatements(stack).map((statement) => stack.resolve(statement.toStatementJson()));

  test('the repository has the name AWS gives it', () => {
    expect(GUARDDUTY_FARGATE_AGENT_REPOSITORY).toBe('aws-guardduty-agent-fargate');
  });

  test.each([
    ['aws', 'eu-central-1'],
    ['aws-cn', 'cn-north-1'],
    ['aws-us-gov', 'us-gov-west-1'],
  ])('in partition %s, Region %s', (partition, region) => {
    // The flag is the app's own (cdk.json): a named Region gives its partition as a literal.
    const app = new cdk.App({ context: { '@aws-cdk/core:enablePartitionLiterals': true } });
    const stack = new cdk.Stack(app, 'S', { env: { account: '111111111111', region } });
    expect(statementsIn(stack)).toEqual([TOKEN_STATEMENT, pullStatement(partition, region)]);
  });

  test('in a stack that names no Region, both are left to CloudFormation', () => {
    const stack = new cdk.Stack(new cdk.App(), 'S');
    const [token, pull] = statementsIn(stack);
    expect(token).toEqual(TOKEN_STATEMENT);
    expect(pull.Resource).toEqual({
      'Fn::Join': [
        '',
        ['arn:', { Ref: 'AWS::Partition' }, ':ecr:', { Ref: 'AWS::Region' }, ':*:repository/aws-guardduty-agent-fargate'],
      ],
    });
  });
});

describe('reachesEcr', () => {
  test.each(['ecr:BatchGetImage', 'ECR:*', 'ecr:Get*', '*', 'e*:Describe*', 'ec?:*', '*:*'])('%s reaches ECR', (pattern) => {
    expect(reachesEcr(pattern)).toBe(true);
  });
  test.each(['ecr-public:GetAuthorizationToken', 'ecs:*', 'secretsmanager:GetSecretValue', 'logs:*'])(
    '%s does not',
    (pattern) => {
      expect(reachesEcr(pattern)).toBe(false);
    },
  );
});
