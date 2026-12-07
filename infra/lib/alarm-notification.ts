// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * Where the deployment's alarms notify: the one setting `alarmNotification`
 * (CDK context or deploy.config.json, bin/app.ts), checked here before any
 * stack is made.
 *
 *  - not given: the alarms exist and notify nobody new. Their state is in
 *    CloudWatch; the metering module's keep notifying its own topic.
 *  - an e-mail address: the Data stack makes one topic with that address
 *    subscribed (Amazon SNS sends it a confirmation to accept).
 *  - the ARN of a topic the operator already has, in the deployment's Region.
 *
 * Either way every alarm of every stack gets the topic as an alarm action
 * (NotifyAlarms below), the metering module's and the gateway's included.
 * One alarm is left out by the caller: the one that gates ECS deployments.
 */
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import { IConstruct } from 'constructs';
import { absent } from './data-settings';

export type AlarmNotification =
  | { kind: 'none' }
  | { kind: 'email'; address: string }
  | { kind: 'topic'; topicArn: string };

// One address, as Amazon SNS takes it for the email protocol: no display
// name, no list, no white space, and ASCII only (the address is written to
// the Data stack's template, which keeps no other character).
const EMAIL = /^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$/;
// A standard topic. A FIFO topic (`.fifo`) cannot be an alarm's action.
const TOPIC_ARN = /^arn:(aws[a-z-]*):sns:([a-z0-9-]+):([0-9]{12}):([A-Za-z0-9_-]{1,256})$/;

/**
 * @param region the deployment's Region when it is known at synthesis. An
 *   alarm notifies only a topic of its own Region, so another one is refused.
 */
export function checkedAlarmNotification(raw: unknown, region?: string): AlarmNotification {
  if (absent(raw)) return { kind: 'none' };
  if (typeof raw !== 'string') {
    throw new Error(`alarmNotification must be an e-mail address or the ARN of an SNS topic, got ${JSON.stringify(raw)}.`);
  }
  const arn = TOPIC_ARN.exec(raw);
  if (arn) {
    if (region && !cdk.Token.isUnresolved(region) && arn[2] !== region) {
      throw new Error(
        `alarmNotification names a topic in ${arn[2]}, and the deployment is in ${region}: `
        + 'a CloudWatch alarm notifies only a topic of its own Region.',
      );
    }
    return { kind: 'topic', topicArn: raw };
  }
  if (raw.startsWith('arn:')) {
    throw new Error(
      `alarmNotification must be an e-mail address or the ARN of a standard SNS topic `
      + `(arn:aws:sns:<region>:<account>:<name>), got ${JSON.stringify(raw)}.`,
    );
  }
  if (EMAIL.test(raw)) return { kind: 'email', address: raw };
  throw new Error(`alarmNotification must be an e-mail address or the ARN of an SNS topic, got ${JSON.stringify(raw)}.`);
}

/**
 * The start of the names of the alarms and the topic the base stacks make:
 * `owui-open-webui-…` for the default deployment, `dev-open-webui-…` and
 * `prod-open-webui-…` for a named one (as the healthy-host alarm always was).
 */
export function alarmNamePrefix(environmentPrefix?: string): string {
  return `${environmentPrefix ?? 'owui'}-open-webui`;
}

/** Name of the topic the Data stack makes for an e-mail address. */
export function alarmTopicName(environmentPrefix?: string): string {
  return `${alarmNamePrefix(environmentPrefix)}-alarms`;
}

/**
 * The ARN every alarm notifies, or undefined when there is no setting. For an
 * e-mail address it is the Data stack's topic, written from its name and not
 * referenced: an export would tie the other stacks to the Data stack, and
 * CloudFormation refuses to drop an export in use, so taking the setting away
 * again would fail the deploy.
 */
export function alarmTopicArn(notification: AlarmNotification, environmentPrefix?: string): string | undefined {
  if (notification.kind === 'none') return undefined;
  if (notification.kind === 'topic') return notification.topicArn;
  return `arn:${cdk.Aws.PARTITION}:sns:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:${alarmTopicName(environmentPrefix)}`;
}

/**
 * Adds the topic as an alarm action to every alarm under the scope it is
 * applied to, except the ones named. An aspect, so that an alarm a later
 * change adds to any stack is covered without that change knowing of this.
 */
export class NotifyAlarms implements cdk.IAspect {
  constructor(private readonly topicArn: string, private readonly except: IConstruct[]) {}

  public visit(node: IConstruct): void {
    if (!(node instanceof cloudwatch.Alarm) || this.except.includes(node)) return;
    const topicArn = this.topicArn;
    node.addAlarmAction({ bind: () => ({ alarmActionArn: topicArn }) });
  }
}
