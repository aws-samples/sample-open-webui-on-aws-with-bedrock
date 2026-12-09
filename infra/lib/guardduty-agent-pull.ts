// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';

/**
 * The Amazon ECR repository of the GuardDuty security agent for Fargate
 * (Amazon ECS only): the same name in every Region (GuardDuty User Guide,
 * "ECR Repository for GuardDuty agent on AWS Fargate (Amazon ECS only)").
 */
export const GUARDDUTY_FARGATE_AGENT_REPOSITORY = 'aws-guardduty-agent-fargate';

/**
 * What a Fargate task's execution role needs to pull the GuardDuty Runtime
 * Monitoring agent, and no more (GuardDuty User Guide, "Prerequisites for AWS
 * Fargate (Amazon ECS only) support", "Permissions requirements").
 *
 * Where the account or its organization has Runtime Monitoring on with the
 * managed agent for Fargate, GuardDuty adds its agent to each task as a
 * sidecar and Fargate pulls that image from Amazon ECR with the task's
 * execution role. The application image is not in ECR, so nothing else gives
 * the role a pull; without one the pull is refused, the task runs without the
 * agent and the cluster's coverage reads Unhealthy.
 *
 * The repository is in an account of AWS's that differs by Region, so the
 * account is a wildcard: a table of accounts misses the Region AWS adds next,
 * and a miss is a task that runs unmonitored without failing. The role still
 * pulls only an image a task names, and a repository of this name in another
 * account opens only if that account's repository policy allows it. Not the
 * managed policy AmazonECSTaskExecutionRolePolicy: it reads every repository.
 *
 * The partition and the Region are the stack's.
 */
export function guardDutyAgentPullStatements(stack: cdk.Stack): iam.PolicyStatement[] {
  return [
    new iam.PolicyStatement({
      sid: 'GuardDutyAgentRegistryToken',
      // The action takes no resource.
      actions: ['ecr:GetAuthorizationToken'],
      resources: ['*'],
    }),
    new iam.PolicyStatement({
      sid: 'GuardDutyAgentImagePull',
      actions: ['ecr:BatchCheckLayerAvailability', 'ecr:GetDownloadUrlForLayer', 'ecr:BatchGetImage'],
      resources: [
        stack.formatArn({
          service: 'ecr',
          account: '*',
          resource: 'repository',
          resourceName: GUARDDUTY_FARGATE_AGENT_REPOSITORY,
        }),
      ],
    }),
  ];
}
