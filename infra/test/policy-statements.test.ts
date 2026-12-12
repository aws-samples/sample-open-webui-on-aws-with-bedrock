// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Five things about the policies of a deployment, read from the templates
// the REAL composition root (bin/app.ts) synthesizes, with metering off and
// with metering and the model refresher on.
//
//  - No ARN names a partition the deployment is not in. cdk.json turns on
//    `@aws-cdk/core:enablePartitionLiterals`, so a synthesis for a named
//    Region writes that Region's partition out wherever the construct
//    library or `Stack.formatArn` composes an ARN: `arn:aws:` in a template
//    for us-east-1 is correct, and tells nothing about an ARN composed by
//    hand. The same app synthesized for a Region of another partition does:
//    there every `arn:aws:` is a literal in this repository's code.
//
//  - The task role holds no CloudWatch Logs action. The container's output
//    reaches the service's log group through the awslogs driver, which
//    writes with the execution role; nothing in the container calls
//    CloudWatch Logs with the task role.
//
//  - The upload bucket refuses every request that is not made over TLS.
//
//  - Each role that calls bedrock-mantle is allowed the actions it calls, on
//    the account's projects, the task role included, and no statement of
//    any stack allows a bedrock-mantle action through a wildcard.
//
//  - The function that copies the console's files may create and read
//    invalidations of the console's distribution, and no policy of any
//    stack allows a role a CloudFront action on a resource with a wildcard.
//
// Credential-free, the same way as `npm run synth:offline`.

import { useConsolePlaceholder } from './console-placeholder';
import {
  ADDRESS_ARGS, IMAGE_ARGS, NO_CONFIG_ARGS, OFFLINE_ARGS, Template, appEnvironment, resourcesOfType, synthesize,
} from './offline';

const TIMEOUT = 240_000;

const METERING_OFF = ['-c', 'metering=off'];
const METERING_ON = ['-c', 'metering=on', '-c', 'enableModelRefresh=true'];
const CONFIGURATIONS: Array<[string, string[]]> = [
  ['metering off', METERING_OFF],
  ['metering and the model refresher on', METERING_ON],
];

// A Region of the `aws-cn` partition. cdk.json answers the VPC's zone lookup
// for the placeholder account there, as it does for us-east-1. The prefix
// list id is a placeholder: nothing is looked up or deployed.
const OTHER_PARTITION = 'aws-cn';
const OTHER_PARTITION_ARGS = [
  '--no-lookups',
  '-c', 'account=111111111111',
  '-c', 'region=cn-north-1',
  '-c', 'cloudfrontPrefixListId=pl-00000000',
  ...NO_CONFIG_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
];

const synthesized: Record<string, Record<string, Template>> = {};
/** The templates of one synthesis, made once for the file. */
function templatesOf(args: string[]): Record<string, Template> {
  const key = args.join(' ');
  if (!synthesized[key]) {
    const s = synthesize(args);
    if (s.status !== 0) throw new Error(s.output);
    synthesized[key] = s.templates;
  }
  return synthesized[key];
}

/** Every string of a template that holds `needle`, as `<stack>: <string>`. */
function stringsHolding(templates: Record<string, Template>, needle: string): string[] {
  const found: string[] = [];
  const walk = (stack: string, value: unknown): void => {
    if (typeof value === 'string') {
      if (value.includes(needle)) found.push(`${stack}: ${value}`);
    } else if (Array.isArray(value)) {
      value.forEach((v) => walk(stack, v));
    } else if (value && typeof value === 'object') {
      // A key can hold an ARN too (a condition key's map, a tag).
      for (const [k, v] of Object.entries(value)) {
        walk(stack, k);
        walk(stack, v);
      }
    }
  };
  for (const [stack, template] of Object.entries(templates)) walk(stack, template);
  return found;
}

type Statement = {
  Effect: string;
  Action?: string | string[];
  NotAction?: string | string[];
  Resource?: unknown;
  Principal?: unknown;
  Condition?: unknown;
};

const list = <T>(value: T | T[] | undefined): T[] => (value === undefined ? [] : Array.isArray(value) ? value : [value]);

/** Whether an IAM action pattern (`*` and `?` wildcards, any case) covers an action. */
function covers(pattern: string, action: string): boolean {
  const expression = pattern
    .replace(/[.+^${}()|[\]\\]/g, '\\$&')
    .replace(/\*/g, '.*')
    .replace(/\?/g, '.');
  return new RegExp(`^${expression}$`, 'i').test(action);
}

/** The statements of every policy of the stack that is attached to role `roleId`. */
function statementsOf(template: Template, roleId: string): Statement[] {
  const role = template.Resources[roleId];
  if (role?.Type !== 'AWS::IAM::Role') throw new Error(`${roleId} is not a role of the stack`);
  const statements: Statement[] = [];
  for (const inline of role.Properties.Policies ?? []) statements.push(...inline.PolicyDocument.Statement);
  for (const type of ['AWS::IAM::Policy', 'AWS::IAM::ManagedPolicy']) {
    for (const { resource } of resourcesOfType(template, type)) {
      const roles = (resource.Properties.Roles ?? []) as Array<{ Ref?: string }>;
      if (roles.some((r) => r.Ref === roleId)) statements.push(...resource.Properties.PolicyDocument.Statement);
    }
  }
  return statements;
}

function taskDefinition(compute: Template): Record<string, any> {
  const found = resourcesOfType(compute, 'AWS::ECS::TaskDefinition');
  if (found.length !== 1) throw new Error(`expected one task definition, found ${found.length}`);
  return found[0].resource.Properties;
}

const roleIdOf = (arn: any): string => {
  const id = arn?.['Fn::GetAtt']?.[0];
  if (typeof id !== 'string') throw new Error(`not a role of the stack: ${JSON.stringify(arn)}`);
  return id;
};

const LOG_ACTIONS = [
  'logs:CreateLogGroup', 'logs:CreateLogStream', 'logs:PutLogEvents',
  'logs:DescribeLogGroups', 'logs:DescribeLogStreams', 'logs:GetLogEvents', 'logs:DeleteLogGroup',
];

describe('the partition of every ARN', () => {
  useConsolePlaceholder();

  describe.each(CONFIGURATIONS)('synthesized for a Region of another partition, %s', (_name, configuration) => {
    let templates: Record<string, Template>;
    beforeAll(() => {
      templates = templatesOf([...OTHER_PARTITION_ARGS, ...configuration]);
    }, TIMEOUT);

    test('the synthesis is of that partition', () => {
      // Without this the next test proves nothing: the construct library
      // writes the partition of the Region it was given.
      expect(stringsHolding(templates, `arn:${OTHER_PARTITION}:`).length).toBeGreaterThan(0);
    });

    test('no template holds `arn:aws:`', () => {
      expect(stringsHolding(templates, 'arn:aws:')).toEqual([]);
    });
  });
});

describe('the task role and the service\'s log group', () => {
  useConsolePlaceholder();

  describe.each(CONFIGURATIONS)('%s', (_name, configuration) => {
    let compute: Template;
    beforeAll(() => {
      compute = templatesOf([...OFFLINE_ARGS, ...configuration])['OpenWebUI-Compute'];
    }, TIMEOUT);

    test('the task role holds no CloudWatch Logs action', () => {
      const roleId = roleIdOf(taskDefinition(compute).TaskRoleArn);
      // Policies this test cannot read would hide one.
      expect(compute.Resources[roleId].Properties.ManagedPolicyArns ?? []).toEqual([]);
      const statements = statementsOf(compute, roleId);
      expect(statements.length).toBeGreaterThan(0);
      const offending = statements.filter((s) => s.Effect === 'Allow' && (
        s.NotAction !== undefined
        || list(s.Action).some((pattern) => /^logs:/i.test(pattern) || LOG_ACTIONS.some((a) => covers(pattern, a)))
      ));
      expect(offending).toEqual([]);
    });

    test('the execution role, which the awslogs driver writes with, may write to that group and no other', () => {
      const definition = taskDefinition(compute);
      const groups = resourcesOfType(compute, 'AWS::Logs::LogGroup');
      expect(groups).toHaveLength(1);
      const groupArn = { 'Fn::GetAtt': [groups[0].id, 'Arn'] };
      // The container logs through the driver, to the stack's group.
      for (const container of definition.ContainerDefinitions as any[]) {
        expect(container.LogConfiguration.LogDriver).toBe('awslogs');
        expect(container.LogConfiguration.Options['awslogs-group']).toEqual({ Ref: groups[0].id });
      }
      const logging = statementsOf(compute, roleIdOf(definition.ExecutionRoleArn))
        .filter((s) => list(s.Action).some((pattern) => /^logs:/i.test(pattern) || LOG_ACTIONS.some((a) => covers(pattern, a))));
      expect(logging).toEqual([{
        Effect: 'Allow',
        Action: ['logs:CreateLogStream', 'logs:PutLogEvents'],
        Resource: groupArn,
      }]);
    });
  });
});

describe('what each role may do in bedrock-mantle', () => {
  useConsolePlaceholder();

  const PROJECTS = {
    'Fn::Join': ['', [
      'arn:', { Ref: 'AWS::Partition' }, ':bedrock-mantle:', { Ref: 'AWS::Region' }, ':',
      { Ref: 'AWS::AccountId' }, ':project/*',
    ]],
  };
  const LIST_AND_INFER = ['bedrock-mantle:ListModels', 'bedrock-mantle:CreateInference'];
  const mantle = (statements: Statement[]) =>
    statements.filter((s) => s.Effect === 'Allow' && list(s.Action).some((a) => /^bedrock-mantle:/i.test(a)));
  /** The bedrock-mantle allows of the role of the one function or gateway whose logical id starts with `prefix`. */
  const allowsOf = (template: Template, type: string, prefix: string): Statement[] => {
    const found = resourcesOfType(template, type).filter(({ id }) => id.startsWith(prefix));
    if (found.length !== 1) throw new Error(`expected one ${type} ${prefix}*, found ${found.length}`);
    const properties = found[0].resource.Properties;
    return mantle(statementsOf(template, roleIdOf(properties.Role ?? properties.RoleArn)));
  };

  describe.each(CONFIGURATIONS)('%s', (name, configuration) => {
    let templates: Record<string, Template>;
    beforeAll(() => {
      templates = templatesOf([...OFFLINE_ARGS, ...configuration]);
    }, TIMEOUT);

    test('the gateway role: the model list and inference', () => {
      expect(allowsOf(templates['OpenWebUI-Gateway'], 'AWS::BedrockAgentCore::Gateway', '')).toEqual([
        { Effect: 'Allow', Action: LIST_AND_INFER, Resource: PROJECTS },
      ]);
    });

    test('the task role: the model list alone', () => {
      const compute = templates['OpenWebUI-Compute'];
      expect(mantle(statementsOf(compute, roleIdOf(taskDefinition(compute).TaskRoleArn)))).toEqual([
        { Effect: 'Allow', Action: 'bedrock-mantle:ListModels', Resource: PROJECTS },
      ]);
      // The Region of that allow is the one the pipe lists in: its
      // MANTLE_REGION valve defaults to this variable.
      expect(appEnvironment(compute).MANTLE_REGION).toEqual(PROJECTS['Fn::Join'][1][3]);
      expect(PROJECTS['Fn::Join'][1][3]).toEqual({ Ref: 'AWS::Region' });
    });

    test('no allow reaches bedrock-mantle through a wildcard, and each is on the projects', () => {
      const seen: Statement[] = [];
      for (const template of Object.values(templates)) {
        for (const type of ['AWS::IAM::Policy', 'AWS::IAM::ManagedPolicy']) {
          for (const { resource } of resourcesOfType(template, type)) seen.push(...resource.Properties.PolicyDocument.Statement);
        }
        for (const { resource } of resourcesOfType(template, 'AWS::IAM::Role')) {
          for (const inline of resource.Properties.Policies ?? []) seen.push(...inline.PolicyDocument.Statement);
        }
      }
      // A pattern with a wildcard that names the service (`bedrock-mantle:*`, `bedrock-mantle:List*`,
      // `bedrock-mantle:Delete*`) or that covers one of its actions from outside (`*`, `bedrock-*:Create*`).
      const reached = [
        'ListModels', 'CreateInference', 'CreateProject', 'ArchiveProject', 'TagResource', 'GetProject',
        'CallWithBearerToken',
      ].map((a) => `bedrock-mantle:${a}`);
      const byWildcard = seen.filter((s) => s.Effect === 'Allow' && (
        s.NotAction !== undefined
        || list(s.Action).some((pattern) => /[*?]/.test(pattern)
          && (/^bedrock-mantle:/i.test(pattern) || reached.some((a) => covers(pattern, a))))
      ));
      expect(byWildcard).toEqual([]);
      // The task role's and the gateway role's, whatever the configuration.
      expect(mantle(seen).length).toBeGreaterThan(1);
      expect(mantle(seen).filter((s) => JSON.stringify(s.Resource) !== JSON.stringify(PROJECTS))).toEqual([]);
    });

    if (name !== 'metering off') {
      test('the projects provisioner: list, create with tags, archive', () => {
        expect(allowsOf(templates['OpenWebUI-Gateway'], 'AWS::Lambda::Function', 'ProjectsProvisioner')).toEqual([{
          Effect: 'Allow',
          Action: [
            'bedrock-mantle:ListProjects', 'bedrock-mantle:ListTagsForResource', 'bedrock-mantle:CreateProject',
            'bedrock-mantle:TagResource', 'bedrock-mantle:ArchiveProject',
          ],
          Resource: PROJECTS,
        }]);
      });

      test('the model refresher: the model list and inference', () => {
        expect(allowsOf(templates['OpenWebUI-Gateway'], 'AWS::Lambda::Function', 'ModelRefresher')).toEqual([
          { Effect: 'Allow', Action: LIST_AND_INFER, Resource: PROJECTS },
        ]);
      });

      test('the pricing refresher: the model list alone', () => {
        expect(allowsOf(templates['OpenWebUI-Metering'], 'AWS::Lambda::Function', 'PricingRefresherFn')).toEqual([
          { Effect: 'Allow', Action: 'bedrock-mantle:ListModels', Resource: PROJECTS },
        ]);
      });
    }
  });
});

describe('what may invalidate a distribution', () => {
  useConsolePlaceholder();

  const INVALIDATION = ['cloudfront:CreateInvalidation', 'cloudfront:GetInvalidation'];
  /** The allows that reach a CloudFront action, by name or through a wildcard. */
  const cloudfront = (statements: Statement[]) => statements.filter((s) => s.Effect === 'Allow' && (
    s.NotAction !== undefined
    || list(s.Action).some((pattern) => /^cloudfront:/i.test(pattern) || INVALIDATION.some((a) => covers(pattern, a)))
  ));
  /** Every identity policy statement of the stack: inline in a role, or in a policy of its own. */
  const everyStatement = (template: Template): Statement[] => [
    ...resourcesOfType(template, 'AWS::IAM::Role')
      .flatMap(({ resource }) => (resource.Properties.Policies ?? []) as any[])
      .flatMap((inline) => inline.PolicyDocument.Statement as Statement[]),
    ...['AWS::IAM::Policy', 'AWS::IAM::ManagedPolicy', 'AWS::IAM::RolePolicy']
      .flatMap((type) => resourcesOfType(template, type))
      .flatMap(({ resource }) => resource.Properties.PolicyDocument.Statement as Statement[]),
  ];
  /** The managed policies the stack attaches by ARN, which this file cannot read. */
  const attached = (template: Template): string[] => resourcesOfType(template, 'AWS::IAM::Role')
    .flatMap(({ resource }) => (resource.Properties.ManagedPolicyArns ?? []) as unknown[])
    .map((arn) => JSON.stringify(arn));

  describe.each(CONFIGURATIONS)('%s', (name, configuration) => {
    let templates: Record<string, Template>;
    beforeAll(() => {
      templates = templatesOf([...OFFLINE_ARGS, ...configuration]);
    }, TIMEOUT);

    test('no policy of any stack allows a role a CloudFront action on a resource with a wildcard', () => {
      const wide = Object.entries(templates).flatMap(([stack, template]) => cloudfront(everyStatement(template))
        .filter((s) => s.Resource === undefined || /[*?]/.test(JSON.stringify(s.Resource)))
        .map((s) => ({ stack, ...s })));
      expect(wide).toEqual([]);
      // Nor does a managed policy attached by ARN, which would not be read above.
      const named = Object.entries(templates).flatMap(([stack, template]) => attached(template)
        .filter((arn) => /cloudfront|AdministratorAccess|PowerUserAccess/i.test(arn))
        .map((arn) => `${stack}: ${arn}`));
      expect(named).toEqual([]);
    });

    if (name !== 'metering off') {
      test('the function that copies the console\'s files: invalidations of the console\'s distribution alone', () => {
        const metering = templates['OpenWebUI-Metering'];
        const deployments = resourcesOfType(metering, 'Custom::CDKBucketDeployment');
        expect(deployments).toHaveLength(1);
        const { DistributionId, ServiceToken } = deployments[0].resource.Properties;
        // The distribution the function is told to invalidate is one of the stack.
        expect(metering.Resources[DistributionId?.Ref]?.Type).toBe('AWS::CloudFront::Distribution');
        const roleId = roleIdOf(metering.Resources[roleIdOf(ServiceToken)].Properties.Role);
        expect(cloudfront(statementsOf(metering, roleId))).toEqual([{
          Effect: 'Allow',
          Action: ['cloudfront:GetInvalidation', 'cloudfront:CreateInvalidation'],
          Resource: { 'Fn::Join': ['', ['arn:aws:cloudfront::111111111111:distribution/', DistributionId]] },
        }]);
      });
    }
  });
});

describe('the upload bucket', () => {
  let data: Template;
  beforeAll(() => {
    data = templatesOf([...OFFLINE_ARGS, ...METERING_OFF])['OpenWebUI-Data'];
  }, TIMEOUT);

  test('its only policy refuses every request that is not made over TLS, and allows nothing', () => {
    const buckets = resourcesOfType(data, 'AWS::S3::Bucket');
    expect(buckets).toHaveLength(1);
    const bucketId = buckets[0].id;
    const policies = resourcesOfType(data, 'AWS::S3::BucketPolicy');
    expect(policies).toHaveLength(1);
    expect(policies[0].resource.Properties.Bucket).toEqual({ Ref: bucketId });
    const bucketArn = { 'Fn::GetAtt': [bucketId, 'Arn'] };
    expect(policies[0].resource.Properties.PolicyDocument.Statement).toEqual([{
      Effect: 'Deny',
      Principal: { AWS: '*' },
      Action: 's3:*',
      Resource: [bucketArn, { 'Fn::Join': ['', [bucketArn, '/*']] }],
      Condition: { Bool: { 'aws:SecureTransport': 'false' } },
    }]);
  });

  // CloudFormation refuses to create a bucket policy on a bucket that has
  // one. A retained policy is left on the bucket when the update that made
  // it rolls back, and every later deploy is then refused until someone
  // deletes it by hand.
  test('the policy is not retained, so an update that rolls back leaves none behind', () => {
    const [bucket] = resourcesOfType(data, 'AWS::S3::Bucket');
    const [policy] = resourcesOfType(data, 'AWS::S3::BucketPolicy');
    expect(bucket.resource.DeletionPolicy).toBe('Retain');
    expect(policy.resource.DeletionPolicy).toBeUndefined();
    expect(policy.resource.UpdateReplacePolicy).toBeUndefined();
  });
});
