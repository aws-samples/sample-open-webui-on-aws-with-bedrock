// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// What an operator of the metering module is shown and told, held on the
// template the REAL composition root (bin/app.ts) synthesizes with metering on:
//
//  1. The dashboard reads the two metrics the interceptor publishes only with
//     dimensions (DenyDecisions by Mode and Reason, DegradedChecks by Reason)
//     by a search over the dimension names. A query without dimensions gets
//     nothing from CloudWatch, and one that lists reasons misses the next one.
//  2. One alarm notifies the alerts topic when ENFORCE refuses inference for
//     metering's own fault. It names exactly the reasons the interceptor
//     answers with a 503 or a 500, read here from the interceptor's own table,
//     so a reason added there without the alarm fails this test.
//  3. One alarm notifies the alerts topic when the sweeper's runs fail for 15
//     minutes on end: the Errors of that function, in each of 3 periods of 5
//     minutes, a period with no run not counted. The schedule is the only
//     retry, so a failed run is one error.
//
// Credential-free, the same way as `npm run synth:offline`.

import { spawnSync } from 'child_process';
import * as path from 'path';

import { METERING_FAULT_REASONS } from '../lib/metering-stack';
import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Resource, synthesize } from './offline';

const INTERCEPTOR = path.join(__dirname, '..', '..', 'gateway', 'metering-interceptor', 'index.py');

// reason → HTTP status, from REFUSALS as the interceptor's source defines it.
// Read from the syntax tree: importing the module would need its packages.
const READ_REFUSALS = `
import ast, json, sys
names, refusals = {}, None
for node in ast.parse(open(sys.argv[1]).read()).body:
    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
        if node.targets[0].id == "REFUSALS":
            refusals = node.value
        else:
            names[node.targets[0].id] = node.value
status = {}
for key, value in zip(refusals.keys, refusals.values):
    if isinstance(value, ast.Name):
        value = names[value.id]
    status[ast.literal_eval(key)] = ast.literal_eval(value.elts[0])
assert status and all(isinstance(s, int) for s in status.values())
print(json.dumps(status))
`;

function interceptorRefusals(): Record<string, number> {
  const r = spawnSync('python3', ['-c', READ_REFUSALS, INTERCEPTOR], { encoding: 'utf-8' });
  if (r.status !== 0) throw new Error(`could not read REFUSALS from ${INTERCEPTOR}: ${r.stderr}`);
  return JSON.parse(r.stdout);
}

/** A template value with its Fn::Join and references flattened to text. */
function text(value: any): string {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) return value.map(text).join('');
  if (value && typeof value === 'object') {
    if ('Fn::Join' in value) return value['Fn::Join'][1].map(text).join(value['Fn::Join'][0]);
    return '<ref>';
  }
  return String(value);
}

describe('what the metering stack shows and tells its operator', () => {
  useConsolePlaceholder();

  let resources: Record<string, Resource>;
  beforeAll(() => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=on']);
    if (s.status !== 0) throw new Error(s.output);
    resources = s.templates['OpenWebUI-Metering'].Resources;
  }, 240_000);

  const ofType = (type: string) => Object.entries(resources).filter(([, r]) => r.Type === type);

  test('the dashboard reads denies and degraded checks by their dimensions', () => {
    const dashboards = ofType('AWS::CloudWatch::Dashboard');
    expect(dashboards).toHaveLength(1);
    const body = JSON.parse(text(dashboards[0][1].Properties.DashboardBody));
    const widgets: { properties: { title: string; metrics: any[][] } }[] = body.widgets;
    const metricsOf = (title: string) => {
      const w = widgets.filter((x) => x.properties.title === title);
      expect(w).toHaveLength(1);
      return w[0].properties.metrics;
    };

    expect(metricsOf('Refused (ENFORCE) or would have been (OBSERVE), by reason')).toEqual([[{
      expression: `SEARCH('{Metering,Mode,Reason} MetricName="DenyDecisions"', 'Sum', 900)`,
      label: "${PROP('Dim.Mode')} ${PROP('Dim.Reason')}",
      period: 900,
    }]]);
    expect(metricsOf('Degraded checks, by reason')).toEqual([[{
      expression: `SEARCH('{Metering,Reason} MetricName="DegradedChecks"', 'Sum', 900)`,
      label: "${PROP('Dim.Reason')}",
      period: 900,
    }]]);

    // Nowhere on the dashboard is either asked as a plain metric: without
    // its dimensions that line is always empty.
    const plain = widgets.flatMap((w) => w.properties.metrics).filter((row) => typeof row[0] === 'string');
    expect(plain.length).toBeGreaterThan(0);
    expect(plain.filter((row) => ['DenyDecisions', 'DegradedChecks'].includes(row[1]))).toEqual([]);
  });

  test('the fault reasons are the ones the interceptor answers with a 503 or a 500', () => {
    const refusals = interceptorRefusals();
    const own = Object.keys(refusals).filter((reason) => refusals[reason] >= 500);
    expect(own.length).toBeGreaterThan(0);
    expect([...METERING_FAULT_REASONS].sort()).toEqual(own.sort());
  });

  test('one alarm tells the alerts topic when ENFORCE refuses for metering\'s own fault', () => {
    const topics = ofType('AWS::SNS::Topic');
    expect(topics).toHaveLength(1);

    const alarms = ofType('AWS::CloudWatch::Alarm').map(([, r]) => r.Properties);
    const found = alarms.filter((a) => a.AlarmName === 'open-webui-metering-fault-refusals');
    expect(found).toHaveLength(1);
    const alarm = found[0];
    expect(alarm.AlarmActions).toEqual([{ Ref: topics[0][0] }]);

    // 3 or more in one 15-minute period.
    expect(alarm.ComparisonOperator).toBe('GreaterThanOrEqualToThreshold');
    expect(alarm.Threshold).toBe(3);
    expect(alarm.EvaluationPeriods).toBe(1);
    expect(alarm.TreatMissingData).toBe('notBreaching');

    // One returned expression: the sum of its metrics, each 0 where it has
    // no datapoint.
    const returned = alarm.Metrics.filter((q: any) => q.ReturnData !== false);
    expect(returned).toHaveLength(1);
    const inputs = alarm.Metrics.filter((q: any) => q.MetricStat);
    expect(returned[0].Expression.split(' + ').sort())
      .toEqual(inputs.map((q: any) => `FILL(${q.Id}, 0)`).sort());

    // Its metrics: DenyDecisions in ENFORCE, one per reason of a 503 or 500
    // in the interceptor's table, and no other reason.
    const refusals = interceptorRefusals();
    const own = Object.keys(refusals).filter((reason) => refusals[reason] >= 500).sort();
    const reasons: string[] = [];
    for (const q of inputs) {
      expect(q.ReturnData).toBe(false);
      expect(q.MetricStat.Stat).toBe('Sum');
      expect(q.MetricStat.Period).toBe(900);
      expect(q.MetricStat.Metric.Namespace).toBe('Metering');
      expect(q.MetricStat.Metric.MetricName).toBe('DenyDecisions');
      const dims = Object.fromEntries(q.MetricStat.Metric.Dimensions.map((d: any) => [d.Name, d.Value]));
      expect(Object.keys(dims).sort()).toEqual(['Mode', 'Reason']);
      expect(dims.Mode).toBe('ENFORCE');
      reasons.push(dims.Reason);
    }
    expect(reasons.sort()).toEqual(own);
    // the caller's own refusals are not in it (lead's ruling on the item)
    for (const callers of ['quota', 'rate', 'contention', 'no_token', 'token_unverified', 'no_subject', 'path', 'body', 'output_tokens']) {
      expect(reasons).not.toContain(callers);
    }
  });

  test('one alarm tells the alerts topic when the sweeper fails for 15 minutes on end', () => {
    const topics = ofType('AWS::SNS::Topic');
    expect(topics).toHaveLength(1);
    const sweepers = ofType('AWS::Lambda::Function')
      .filter(([, r]) => r.Properties.FunctionName === 'open-webui-metering-sweeper');
    expect(sweepers).toHaveLength(1);
    const sweeper = sweepers[0][0];

    const alarms = ofType('AWS::CloudWatch::Alarm').map(([, r]) => r.Properties);
    const found = alarms.filter((a) => a.AlarmName === 'open-webui-metering-sweeper-errors');
    expect(found).toHaveLength(1);
    const alarm = found[0];
    expect(alarm.AlarmActions).toEqual([{ Ref: topics[0][0] }]);
    expect(alarm.ActionsEnabled).not.toBe(false);

    // Lambda's own count of failed invocations, of this function and no other.
    expect(alarm.Metrics).toBeUndefined();
    expect(alarm.Namespace).toBe('AWS/Lambda');
    expect(alarm.MetricName).toBe('Errors');
    expect(alarm.Dimensions).toEqual([{ Name: 'FunctionName', Value: { Ref: sweeper } }]);
    expect(alarm.Statistic).toBe('Sum');

    // An error in each of 3 consecutive 5-minute periods (the schedule's
    // rate): not one failed run, and not a period without a run.
    expect(alarm.Period).toBe(300);
    expect(alarm.ComparisonOperator).toBe('GreaterThanOrEqualToThreshold');
    expect(alarm.Threshold).toBe(1);
    expect(alarm.EvaluationPeriods).toBe(3);
    expect(alarm.DatapointsToAlarm).toBe(3);
    expect(alarm.TreatMissingData).toBe('notBreaching');

    // The period is the schedule's: one scheduled run in each.
    const schedules = ofType('AWS::Events::Rule')
      .filter(([, r]) => JSON.stringify(r.Properties.Targets ?? []).includes(`"${sweeper}"`));
    expect(schedules).toHaveLength(1);
    expect(schedules[0][1].Properties.ScheduleExpression).toBe('rate(5 minutes)');
    expect(schedules[0][1].Properties.State).toBe('ENABLED');

    // Lambda does not run a failed scheduled run again: one failed run is
    // one error, so 3 periods with an error are 3 failed runs.
    const retries = ofType('AWS::Lambda::EventInvokeConfig')
      .filter(([, r]) => JSON.stringify(r.Properties.FunctionName) === JSON.stringify({ Ref: sweeper }));
    expect(retries).toHaveLength(1);
    expect(retries[0][1].Properties.MaximumRetryAttempts).toBe(0);
    expect(retries[0][1].Properties.Qualifier).toBe('$LATEST');
  });
});
