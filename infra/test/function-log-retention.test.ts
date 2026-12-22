// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// No Lambda function of the deployment keeps its log events for ever, read
// from the templates the REAL composition root (bin/app.ts) synthesizes, with
// metering off and with metering and the model refresher on.
//
// A function writes to `/aws/lambda/<function name>` unless it is told
// another group, and Lambda creates that group with no expiry when nothing
// else has. A stack sets one in one of two ways, and every function of every
// stack has one of them:
//
//  - a `Custom::LogRetention` resource for the group as Lambda names it, with
//    a number of days (what `logRetention` on a function makes); or
//  - a log group of the stack with a number of days, which the function's
//    `LoggingConfig` names.
//
// That includes the functions the construct library adds by itself: the
// framework function of each custom resource provider, the one that copies
// the console's files and the one that empties its buckets. A function added
// later without either fails here.
//
// Those three have the first way, and the last test holds them to it: in a
// deployment made before they had any, their groups exist and hold events. A
// function told to write to a group of the stack leaves that earlier group
// as it is, with no expiry.
//
// One function a stack is excepted: the one behind `Custom::LogRetention`
// itself, for which the construct library has no setting. It sets 1 day on
// its own group when it creates a retention resource (aws-cdk-lib).
//
// Credential-free, the same way as `npm run synth:offline`.

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Template, resourcesOfType, synthesize } from './offline';

const TIMEOUT = 240_000;
const DAYS = 30;

const synthesized: Record<string, Record<string, Template>> = {};
/** The templates of one configuration, synthesized once for the file. */
function templates(extra: string[]): Record<string, Template> {
  const key = extra.join(' ');
  if (!synthesized[key]) {
    const s = synthesize([...OFFLINE_ARGS, ...extra]);
    if (s.status !== 0) throw new Error(s.output);
    synthesized[key] = s.templates;
  }
  return synthesized[key];
}
const METERING_OFF: string[] = [];
const METERING_ON = ['-c', 'metering=on', '-c', 'enableModelRefresh=true'];

/**
 * The logical id of the function that answers `Custom::LogRetention` in a
 * stack, if the stack has such resources. One at most, and the construct
 * library's own (its logical id is fixed there): anything else named as a
 * service token is no exception.
 */
function retentionSetter(stack: string, template: Template): string | undefined {
  const setters = [...new Set(resourcesOfType(template, 'Custom::LogRetention')
    .map(({ resource }) => String(resource.Properties.ServiceToken?.['Fn::GetAtt']?.[0])))];
  if (setters.length > 1 || setters.some((id) => !/^LogRetention[0-9a-f]{32}/.test(id))) {
    throw new Error(`${stack}: Custom::LogRetention is answered by ${JSON.stringify(setters)}`);
  }
  return setters[0];
}

const lambdaNamed = (id: string) => ({ 'Fn::Join': ['', ['/aws/lambda/', { Ref: id }]] });

/** Days the stack sets on the group function `id` writes to, or why it sets none. */
function daysFor(template: Template, id: string): number | string {
  const fn = template.Resources[id];
  const named = fn.Properties.LoggingConfig?.LogGroup;
  if (named !== undefined) {
    const group = template.Resources[named?.Ref];
    if (group?.Type !== 'AWS::Logs::LogGroup') return `LoggingConfig.LogGroup is not a log group of the stack: ${JSON.stringify(named)}`;
    return group.Properties?.RetentionInDays ?? 'its log group has no RetentionInDays';
  }
  const set = resourcesOfType(template, 'Custom::LogRetention')
    .filter(({ resource }) => JSON.stringify(resource.Properties.LogGroupName) === JSON.stringify(lambdaNamed(id)));
  if (set.length !== 1) return `${set.length} Custom::LogRetention resources name /aws/lambda/<this function>`;
  return set[0].resource.Properties.RetentionInDays ?? 'its Custom::LogRetention has no RetentionInDays';
}

/** `<stack>/<function>` to the days set, for every function but each stack's setter. */
function daysByFunction(all: Record<string, Template>): Record<string, number | string> {
  const found: Record<string, number | string> = {};
  for (const [stack, template] of Object.entries(all)) {
    const setter = retentionSetter(stack, template);
    for (const { id } of resourcesOfType(template, 'AWS::Lambda::Function')) {
      if (id !== setter) found[`${stack}/${id}`] = daysFor(template, id);
    }
  }
  return found;
}

// The functions the construct library adds, as `<stack>/<start of logical id>`.
const ADDED_WITH_METERING = [
  /^OpenWebUI-Gateway\/ProjectsProviderframeworkonEvent/,
  /^OpenWebUI-Metering\/CustomCDKBucketDeployment/,
  /^OpenWebUI-Metering\/CustomS3AutoDeleteObjectsCustomResourceProviderHandler/,
];
const matching = (name: RegExp, found: Record<string, unknown>): string[] =>
  Object.keys(found).filter((key) => name.test(key));

describe('log events of the Lambda functions expire', () => {
  useConsolePlaceholder();

  test('metering off: every function', () => {
    const found = daysByFunction(templates(METERING_OFF));
    expect(found).toEqual(Object.fromEntries(Object.keys(found).map((name) => [name, DAYS])));
  }, TIMEOUT);

  test('metering and the model refresher on: every function, the three the construct library adds among them', () => {
    const all = templates(METERING_ON);
    const found = daysByFunction(all);
    for (const added of ADDED_WITH_METERING) {
      expect([String(added), matching(added, found).length]).toEqual([String(added), 1]);
    }
    expect(found).toEqual(Object.fromEntries(Object.keys(found).map((name) => [name, DAYS])));
    // The exception is there, once in each of the two stacks that set the
    // days from outside a group. The Auth stack's one function writes to a
    // group of its own stack and needs none.
    expect(Object.entries(all).filter(([stack, t]) => retentionSetter(stack, t) !== undefined).map(([stack]) => stack).sort())
      .toEqual(['OpenWebUI-Gateway', 'OpenWebUI-Metering']);
  }, TIMEOUT);

  test('the three the construct library adds write where they wrote before, and the days are set on that group', () => {
    const all = templates(METERING_ON);
    const functions = Object.entries(all).flatMap(([stack, template]) =>
      resourcesOfType(template, 'AWS::Lambda::Function').map(({ id, resource }) => ({ stack, template, id, resource })));
    for (const name of ADDED_WITH_METERING) {
      const [fn, ...more] = functions.filter(({ stack, id }) => name.test(`${stack}/${id}`));
      expect([String(name), more.length, fn === undefined]).toEqual([String(name), 0, false]);
      expect([String(name), fn.resource.Properties.LoggingConfig?.LogGroup]).toEqual([String(name), undefined]);
      expect([String(name), fn.resource.Properties.FunctionName]).toEqual([String(name), undefined]);
      const set = resourcesOfType(fn.template, 'Custom::LogRetention')
        .filter(({ resource }) => JSON.stringify(resource.Properties.LogGroupName) === JSON.stringify(lambdaNamed(fn.id)));
      expect([String(name), set.map(({ resource }) => resource.Properties.RetentionInDays)]).toEqual([String(name), [DAYS]]);
    }
  }, TIMEOUT);
});
