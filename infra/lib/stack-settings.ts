// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * What holds for every stack of one deployment, read from CDK context or
 * deploy.config.json (bin/app.ts) and checked here, before any stack is made:
 * a value that is not what the setting takes stops the synthesis and names
 * the setting.
 */
import * as cdk from 'aws-cdk-lib';
import { absent } from './data-settings';

/**
 * `terminationProtection`: `on` or `off`, off when not given. A value such as
 * `true` is refused and not read as off: the stacks would stay unprotected
 * while the operator believes otherwise.
 */
export function checkedTerminationProtection(value: unknown): boolean {
  if (absent(value)) return false;
  if (value !== 'on' && value !== 'off') {
    throw new Error(`terminationProtection must be 'on' or 'off', got ${JSON.stringify(value)}.`);
  }
  return value === 'on';
}

/**
 * Sets CloudFormation's termination protection on every stack of the app, or
 * takes it off every one. `cdk deploy` makes each stack it deploys match,
 * also when nothing else of the stack changed.
 */
export function protectStacks(app: cdk.App, terminationProtection: boolean): void {
  for (const child of app.node.children) {
    if (cdk.Stack.isStack(child)) child.terminationProtection = terminationProtection;
  }
}
