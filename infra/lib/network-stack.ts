// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import { Construct } from 'constructs';
import { NETWORK_AVAILABILITY_ZONES, NETWORK_SETTING_DEFAULTS } from './network-settings';

export interface NetworkStackProps extends cdk.StackProps {
  /** NAT gateways (lib/network-settings.ts). Not given: one for each Availability Zone. */
  natGateways?: number;
}

export class NetworkStack extends cdk.Stack {
  public readonly vpc: ec2.Vpc;
  public readonly ecsSecurityGroup: ec2.SecurityGroup;
  public readonly albSecurityGroup: ec2.SecurityGroup;

  constructor(scope: Construct, id: string, props?: NetworkStackProps) {
    super(scope, id, props);

    const natGateways = props?.natGateways ?? NETWORK_SETTING_DEFAULTS.natGateways;

    // VPC with public and private subnets. The NAT gateways are in the first
    // public subnets; a private subnet whose zone has none routes to the
    // first zone's.
    this.vpc = new ec2.Vpc(this, 'OpenWebUIVpc', {
      maxAzs: NETWORK_AVAILABILITY_ZONES,
      natGateways,
      subnetConfiguration: [
        {
          cidrMask: 24,
          name: 'Public',
          subnetType: ec2.SubnetType.PUBLIC,
        },
        {
          cidrMask: 24,
          name: 'Private',
          subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
        },
      ],
    });

    // VPC endpoints: each is here for a call something in this VPC makes.
    // Only the Fargate tasks are in it (the functions of the other stacks are
    // not), so the callers are the task and Fargate on the task's behalf.
    // Everything else leaves through a NAT gateway.

    // Amazon S3 (a gateway endpoint, no charge): the task's uploads
    // (STORAGE_PROVIDER=s3), the pipe, the metering filter and their
    // installers that the container downloads at start, and the layers of an
    // image pulled from Amazon ECR.
    this.vpc.addGatewayEndpoint('S3Endpoint', {
      service: ec2.GatewayVpcEndpointAwsService.S3,
    });

    // Amazon ECR, API and registry: the pull of the GuardDuty Runtime
    // Monitoring agent, which GuardDuty adds to each task where the account
    // has it on and which Fargate pulls from Amazon ECR as the task execution
    // role (lib/guardduty-agent-pull.ts). The Open WebUI image is not pulled
    // through them unless the operator's `openWebuiImage` names an Amazon ECR
    // repository of this Region.
    this.vpc.addInterfaceEndpoint('EcrEndpoint', {
      service: ec2.InterfaceVpcEndpointAwsService.ECR,
    });

    this.vpc.addInterfaceEndpoint('EcrDockerEndpoint', {
      service: ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
    });

    // CloudWatch Logs: the container's log stream (the awslogs driver).
    this.vpc.addInterfaceEndpoint('CloudWatchLogsEndpoint', {
      service: ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS,
    });

    // Secrets Manager: the secrets the task definition names, read at each
    // task start as the task execution role.
    this.vpc.addInterfaceEndpoint('SecretsManagerEndpoint', {
      service: ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER,
    });

    // No Amazon Bedrock Runtime endpoint. Nothing here calls
    // bedrock-runtime.<region>.amazonaws.com: inference goes to the AgentCore
    // gateway, the pipe lists models (and, with its shared-role fallback on,
    // sends inference) on bedrock-mantle.<region>.api.aws, and the task role
    // allows no `bedrock:` action. Neither of those two hosts is served by a
    // Bedrock Runtime endpoint. An operator who adds a
    // connection to Bedrock Runtime reaches it through a NAT gateway.

    // Security group for ECS tasks (shared reference for other stacks)
    this.ecsSecurityGroup = new ec2.SecurityGroup(this, 'EcsTaskSG', {
      vpc: this.vpc,
      description: 'Security group for ECS Fargate tasks',
      allowAllOutbound: true,
    });

    // Security group for ALB (internal — reached only by CloudFront's VPC origin)
    this.albSecurityGroup = new ec2.SecurityGroup(this, 'ALBSecurityGroup', {
      vpc: this.vpc,
      description: 'Security group for internal ALB',
      allowAllOutbound: true,
    });

    // Allow CloudFront's VPC origin to reach the ALB on port 80.
    //
    // CRITICAL: CloudFront does NOT add this rule for you. When CloudFront
    // creates a VPC origin it provisions service-managed ENIs in the VPC behind
    // its own security group, but it never edits the *target* (ALB) security
    // group. Without an explicit inbound rule the ALB SG default-denies and every
    // request — HTTP page load and Socket.IO WebSocket upgrade alike — fails with
    // HTTP 504. This rule is the only way in: the Compute stack adds its
    // listener with `open: false`, so nothing else is written on this group.
    //
    // We admit the CloudFront origin-facing managed prefix list (AWS's documented
    // option for VPC origins) rather than the whole internet. The ALB is internal,
    // so it is not otherwise reachable; the ALB→target health check originates
    // inside the VPC and is unaffected. The prefix-list id is region-specific:
    // by default we resolve it via a context lookup (real deploys have creds); for
    // offline synth / credential-free CI pass `-c cloudfrontPrefixListId=pl-xxxx`.
    const overridePrefixListId = this.node.tryGetContext('cloudfrontPrefixListId') as string | undefined;
    const cloudFrontPeer = overridePrefixListId
      ? ec2.Peer.prefixList(overridePrefixListId)
      : ec2.Peer.prefixList(
          ec2.PrefixList.fromLookup(this, 'CloudFrontOriginFacing', {
            prefixListName: 'com.amazonaws.global.cloudfront.origin-facing',
          }).prefixListId,
        );
    this.albSecurityGroup.addIngressRule(
      cloudFrontPeer,
      ec2.Port.tcp(80),
      'CloudFront VPC origin to internal ALB',
    );

    // Allow ALB to reach ECS tasks
    this.ecsSecurityGroup.addIngressRule(
      this.albSecurityGroup,
      ec2.Port.tcp(8080),
      'Allow ALB to reach ECS tasks'
    );

    // Outputs
    new cdk.CfnOutput(this, 'VpcId', {
      value: this.vpc.vpcId,
      description: 'VPC ID',
    });
    // The subnets the internal load balancer is placed in (lib/compute-stack.ts).
    // Where VPC Block Public Access is on, these are what an exclusion has to
    // name before CloudFront accepts a VPC origin on that load balancer;
    // `deploy.sh --network-only` prints them.
    new cdk.CfnOutput(this, 'PrivateSubnetIds', {
      value: cdk.Fn.join(',', this.vpc.privateSubnets.map((subnet) => subnet.subnetId)),
      description: 'The private subnets, where the internal load balancer is',
    });
  }
}
