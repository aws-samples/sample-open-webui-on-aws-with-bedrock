// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// What the metering stack must not lose, held on the template the REAL
// composition root (bin/app.ts) synthesizes with metering on:
//
//  1. The metering table (ledger, quota policies, audit trail, price
//     overrides) outlives its stack: neither a stack deletion nor an update
//     that replaces the table deletes it.
//  2. A canary that stops reporting is seen. The failure alarms read only the
//     failure metric and treat missing data as healthy; beside each there is
//     an alarm on "neither OK nor Failure reported" that treats missing data
//     as breaching and notifies the alerts topic.
//
//  3. A group counter does not get a ledger row twice when a stream batch
//     fails part-way: the rollup's mapping reports batch item failures.
//  4. The reconciler is told which Region's billed usage it compares.
//  5. A pricing refresh the admin API starts is one run: the refresher's
//     asynchronous invocations are not retried.
//  6. The reconciler's package holds the pricing module it imports.
//
// Credential-free, the same way as `npm run synth:offline`.

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { useConsolePlaceholder } from './console-placeholder';
import { ADDRESS_ARGS, IMAGE_ARGS, NO_CONFIG_ARGS } from './offline';

const INFRA_DIR = path.join(__dirname, '..');
const OFFLINE_ARGS = [
  '--no-lookups',
  '-c', 'account=111111111111',
  '-c', 'region=us-east-1',
  '-c', 'cloudfrontPrefixListId=pl-3b927c52',
  // The app has no default image or address (test/offline.ts).
  ...IMAGE_ARGS,
  ...ADDRESS_ARGS,
  ...NO_CONFIG_ARGS,
];

type Resource = {
  Type: string;
  Properties: Record<string, any>;
  DeletionPolicy?: string;
  UpdateReplacePolicy?: string;
  Metadata?: Record<string, any>;
};

// The files of each function's packaged code, by logical id, read before the
// synthesis directory is removed.
const packagedFiles: Record<string, string[]> = {};

function synthMetering(): Record<string, Resource> {
  const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-metering-test-'));
  try {
    execFileSync(
      'npx',
      ['cdk', 'synth', '--quiet', '--output', outDir, ...OFFLINE_ARGS, '-c', 'metering=on'],
      { cwd: INFRA_DIR, stdio: ['ignore', 'pipe', 'pipe'], timeout: 180_000 },
    );
    const found: Record<string, Resource> = JSON.parse(
      fs.readFileSync(path.join(outDir, 'OpenWebUI-Metering.template.json'), 'utf-8'),
    ).Resources;
    for (const [id, r] of Object.entries(found)) {
      const asset = r.Type === 'AWS::Lambda::Function' ? r.Metadata?.['aws:asset:path'] : undefined;
      if (typeof asset === 'string' && fs.statSync(path.join(outDir, asset)).isDirectory()) {
        packagedFiles[id] = (fs.readdirSync(path.join(outDir, asset), { recursive: true }) as string[]).map((f) =>
          f.split(path.sep).join('/'),
        );
      }
    }
    return found;
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }
}

describe('what the metering stack must not lose', () => {
  useConsolePlaceholder();

  let resources: Record<string, Resource>;
  beforeAll(() => {
    resources = synthMetering();
  }, 240_000);

  const ofType = (type: string) => Object.entries(resources).filter(([, r]) => r.Type === type);

  test('the metering table survives stack deletion and replacement', () => {
    const tables = ofType('AWS::DynamoDB::Table');
    expect(tables).toHaveLength(1);
    const [, table] = tables[0];
    // Kept on stack deletion, on replacement and on a rolled-back creation,
    // and a delete call on the table itself is refused.
    expect(table.DeletionPolicy).toBe('Retain');
    expect(table.UpdateReplacePolicy).toBe('Retain');
    expect(table.Properties.DeletionProtectionEnabled).toBe(true);
    // A restore can reach back 35 days.
    expect(table.Properties.PointInTimeRecoverySpecification).toEqual({
      PointInTimeRecoveryEnabled: true,
      RecoveryPeriodInDays: 35,
    });
    // The fixed name is why a later stack does not adopt a retained table
    // (docs/METERING.md, "The table outlives the stack").
    expect(table.Properties.TableName).toBe('open-webui-metering');
  });

  test.each([
    ['block', 'BlockCanaryOK', 'BlockCanaryFailure'],
    ['capture', 'CaptureCanaryOK', 'CaptureCanaryFailure'],
    ['served', 'ServedCanaryOK', 'ServedCanaryFailure'],
  ])('a %s canary that stops reporting raises an alarm', (mode, okMetric, failureMetric) => {
    const topics = ofType('AWS::SNS::Topic');
    expect(topics).toHaveLength(1);
    const notifiesTheTopic = [{ Ref: topics[0][0] }];

    const alarms = ofType('AWS::CloudWatch::Alarm').map(([, r]) => r.Properties);
    const silent = alarms.filter((a) => a.AlarmName === `open-webui-metering-${mode}-canary-silent`);
    expect(silent).toHaveLength(1);
    const alarm = silent[0];

    // Fewer than one report in each of two consecutive hours; an hour with no
    // data at all counts as such an hour.
    expect(alarm.ComparisonOperator).toBe('LessThanThreshold');
    expect(alarm.Threshold).toBe(1);
    expect(alarm.EvaluationPeriods).toBe(2);
    expect(alarm.DatapointsToAlarm).toBe(2);
    expect(alarm.TreatMissingData).toBe('breaching');
    expect(alarm.AlarmActions).toEqual(notifiesTheTopic);

    // The alarm reads one expression: the count of OK reports plus the count
    // of Failure reports, each 0 where that metric has no datapoint.
    const returned = (alarm.Metrics as any[]).filter((m) => m.ReturnData !== false);
    expect(returned).toHaveLength(1);
    expect(returned[0].Expression).toBe('FILL(ok, 0) + FILL(failure, 0)');
    const inputs = Object.fromEntries(
      (alarm.Metrics as any[]).filter((m) => m.MetricStat).map((m) => [m.Id, m]),
    );
    expect(Object.keys(inputs).sort()).toEqual(['failure', 'ok']);
    for (const [id, metricName] of [['ok', okMetric], ['failure', failureMetric]]) {
      expect(inputs[id].ReturnData).toBe(false);
      expect(inputs[id].MetricStat).toEqual({
        Metric: { Namespace: 'Metering', MetricName: metricName },
        Period: 3600,
        Stat: 'SampleCount',
      });
    }

    // The failure alarm stays as it was, on the metric the canary writes.
    const failure = alarms.filter((a) => a.AlarmName === `open-webui-metering-${mode}-canary`);
    expect(failure).toHaveLength(1);
    expect(failure[0]).toMatchObject({
      Namespace: 'Metering',
      MetricName: failureMetric,
      Statistic: 'Sum',
      Period: 3600,
      ComparisonOperator: 'GreaterThanOrEqualToThreshold',
      Threshold: 1,
      EvaluationPeriods: 1,
      TreatMissingData: 'notBreaching',
      AlarmActions: notifiesTheTopic,
    });

    // "Two hourly periods without a report" means silence only while the
    // canary is scheduled every hour.
    const functions = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === `open-webui-metering-${mode}-canary`,
    );
    expect(functions).toHaveLength(1);
    const schedules = ofType('AWS::Events::Rule')
      .map(([, r]) => r.Properties)
      .filter((rule) => (rule.Targets ?? []).some((t: any) => t.Arn?.['Fn::GetAtt']?.[0] === functions[0][0]));
    expect(schedules.map((rule) => [rule.ScheduleExpression, rule.State])).toEqual([['rate(1 hour)', 'ENABLED']]);
  });

  // 3. A ledger row is added to its group counter once when a batch fails
  //    part-way: the mapping takes the handler's first failed record and
  //    retries from it (metering/rollup/index.py returns batchItemFailures).
  test('the rollup mapping retries from the first failed record, not the whole batch', () => {
    const rollup = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === 'open-webui-metering-rollup',
    );
    expect(rollup).toHaveLength(1);
    const mappings = ofType('AWS::Lambda::EventSourceMapping').filter(
      ([, r]) => r.Properties.FunctionName?.Ref === rollup[0][0],
    );
    expect(mappings).toHaveLength(1);
    const mapping = mappings[0][1].Properties;
    expect(mapping.FunctionResponseTypes).toEqual(['ReportBatchItemFailures']);
    // A batch whose invocation ends without an answer is still halved.
    expect(mapping.BisectBatchOnFunctionError).toBe(true);
    expect(mapping.MaximumRetryAttempts).toBe(3);
  });

  // 4. The reconciler is told the Region whose usage it compares.
  test('the reconciler compares the usage of the stack Region', () => {
    const reconciler = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === 'open-webui-metering-reconciler',
    );
    expect(reconciler).toHaveLength(1);
    expect(reconciler[0][1].Properties.Environment.Variables.MANTLE_REGION).toEqual({ Ref: 'AWS::Region' });
  });

  // 6. metering/reconciler/index.py imports pricing.identity: a package
  //    without it fails at import, on every nightly run.
  test('the reconciler is packaged with the pricing module it imports', () => {
    const reconciler = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === 'open-webui-metering-reconciler',
    );
    expect(reconciler).toHaveLength(1);
    expect(packagedFiles[reconciler[0][0]]).toEqual(
      expect.arrayContaining([
        'index.py',
        'pricing/__init__.py',
        'pricing/identity.py',
        'pricing/offers.py',
        'pricing/resolver.py',
      ]),
    );
  });

  test('a pricing refresh asked for once runs once', () => {
    const refresher = ofType('AWS::Lambda::Function').filter(
      ([, r]) => r.Properties.FunctionName === 'open-webui-metering-pricing-refresher',
    );
    expect(refresher).toHaveLength(1);
    const configs = ofType('AWS::Lambda::EventInvokeConfig')
      .map(([, r]) => r.Properties)
      .filter((c) => c.FunctionName?.Ref === refresher[0][0]);
    expect(configs).toEqual([
      { FunctionName: { Ref: refresher[0][0] }, MaximumRetryAttempts: 0, Qualifier: '$LATEST' },
    ]);
  });
});
