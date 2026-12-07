// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The alarms an operator of the deployment has, and whom they notify, read
// from the templates the REAL composition root (bin/app.ts) synthesizes:
//
//  1. With metering off: HTTP 5xx at the load balancer (Compute), the
//     database's capacity and connections and the cache's memory and CPU
//     (Data). None is in ALARM on missing data. Without the setting none has
//     an action, and the alarm that gates ECS deployments is as it was.
//  2. With metering on the same five are there, and the metering module's
//     own alarms are not repeated among them.
//  3. `alarmNotification`: an e-mail address makes one topic, with the
//     address subscribed, and an ARN makes none; either way every alarm of
//     every stack notifies it, the deployment gate excepted, and the
//     metering alarms keep their own topic beside it. No topic policy and no
//     key is made for it.
//
// Credential-free, the same way as `npm run synth:offline`.

import {
  alarmNamePrefix, alarmTopicArn, alarmTopicName, checkedAlarmNotification,
} from '../lib/alarm-notification';
import { Aws } from 'aws-cdk-lib';
import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Synthesis, Template, resourcesOfType, synthesize } from './offline';

const TIMEOUT = 240_000;
const GATE = 'owui-open-webui-no-healthy-hosts';
const BASE_ALARMS = [
  'owui-open-webui-5xx',
  'owui-open-webui-cache-cpu',
  'owui-open-webui-cache-memory',
  'owui-open-webui-database-capacity',
  'owui-open-webui-database-connections',
];
const EMAIL = 'operator@example.com';
const TOPIC_ARN = 'arn:aws:sns:us-east-1:111111111111:operations';

type Alarm = Record<string, any>;

function synthesized(extra: string[]): Synthesis {
  const s = synthesize([...OFFLINE_ARGS, ...extra]);
  if (s.status !== 0) throw new Error(s.output);
  return s;
}

/** Every alarm of every stack, by stack. */
function alarmsByStack(s: Synthesis): Record<string, Alarm[]> {
  return Object.fromEntries(Object.entries(s.templates).map(([stack, template]) => [
    stack, resourcesOfType(template, 'AWS::CloudWatch::Alarm').map(({ resource }) => resource.Properties),
  ]));
}
const allAlarms = (s: Synthesis): Alarm[] => Object.values(alarmsByStack(s)).flat();
/** Of the alarms this change made or gave an action: quiet without data, and their actions are not switched off. */
function expectQuietAndEnabled(alarms: Alarm[]): void {
  expect(alarms.length).toBeGreaterThan(0);
  for (const alarm of alarms) {
    expect([alarm.AlarmName, alarm.TreatMissingData]).toEqual([alarm.AlarmName, 'notBreaching']);
    expect([alarm.AlarmName, alarm.ActionsEnabled]).not.toEqual([alarm.AlarmName, false]);
  }
}
const named = (alarms: Alarm[], name: string): Alarm => {
  const found = alarms.filter((a) => a.AlarmName === name);
  if (found.length !== 1) throw new Error(`expected one alarm named ${name}, found ${found.length}`);
  return found[0];
};
const typesIn = (s: Synthesis, type: string) => Object.entries(s.templates)
  .flatMap(([stack, template]) => resourcesOfType(template, type).map((r) => ({ stack, ...r })));
const dimensions = (alarm: Alarm) => Object.fromEntries((alarm.Dimensions as any[]).map((d) => [d.Name, d.Value]));

/** The ARN of the topic the Data stack makes, as another stack writes it. */
const NAMED_TOPIC = (name: string) => ({
  'Fn::Join': ['', ['arn:', { Ref: 'AWS::Partition' }, ':sns:', { Ref: 'AWS::Region' }, ':', { Ref: 'AWS::AccountId' }, `:${name}`]],
});

describe('alarms with metering off and no notification setting', () => {
  let s: Synthesis;
  let data: Template;
  let alarms: Alarm[];
  beforeAll(() => {
    s = synthesized(['-c', 'metering=off']);
    data = s.templates['OpenWebUI-Data'];
    alarms = allAlarms(s);
  }, TIMEOUT);

  test('there are the deployment gate and five more, and no others', () => {
    expect(alarms.map((a) => a.AlarmName).sort()).toEqual([...BASE_ALARMS, GATE].sort());
    const byStack = alarmsByStack(s);
    expect(byStack['OpenWebUI-Compute'].map((a) => a.AlarmName).sort()).toEqual(['owui-open-webui-5xx', GATE].sort());
    expect(byStack['OpenWebUI-Data']).toHaveLength(4);
  });

  test('none is in ALARM on missing data, and none notifies anybody', () => {
    for (const alarm of alarms) {
      expect([alarm.AlarmName, alarm.TreatMissingData]).toEqual([alarm.AlarmName, 'notBreaching']);
      expect([alarm.AlarmName, alarm.AlarmActions]).toEqual([alarm.AlarmName, undefined]);
      expect(alarm.OKActions).toBeUndefined();
      expect(alarm.InsufficientDataActions).toBeUndefined();
    }
    expect(typesIn(s, 'AWS::SNS::Topic')).toEqual([]);
    expect(typesIn(s, 'AWS::SNS::Subscription')).toEqual([]);
  });

  test('the deployment gate is as it was: 15 of 15 minutes under one healthy host, and it gates the service', () => {
    const gate = named(alarms, GATE);
    expect(gate.MetricName).toBe('HealthyHostCount');
    expect(gate.Threshold).toBe(1);
    expect(gate.ComparisonOperator).toBe('LessThanThreshold');
    expect(gate.EvaluationPeriods).toBe(15);
    expect(gate.DatapointsToAlarm).toBe(15);
    expect(gate.Period).toBe(60);
    expect(gate.Statistic).toBe('Minimum');
    expect(gate.TreatMissingData).toBe('notBreaching');
    expect(Object.keys(dimensions(gate)).sort()).toEqual(['LoadBalancer', 'TargetGroup']);
    const services = resourcesOfType(s.templates['OpenWebUI-Compute'], 'AWS::ECS::Service');
    expect(services).toHaveLength(1);
    const gateId = resourcesOfType(s.templates['OpenWebUI-Compute'], 'AWS::CloudWatch::Alarm')
      .filter(({ resource }) => resource.Properties.AlarmName === GATE).map(({ id }) => id);
    expect(gateId).toHaveLength(1);
    expect(services[0].resource.Properties.DeploymentConfiguration.Alarms).toEqual({
      AlarmNames: [{ Ref: gateId[0] }], Enable: true, Rollback: true,
    });
  });

  test('5xx: the tasks\' and the load balancer\'s own, added up, 10 or more in each of two 5-minute periods', () => {
    const alarm = named(alarms, 'owui-open-webui-5xx');
    expect(alarm.ComparisonOperator).toBe('GreaterThanOrEqualToThreshold');
    expect(alarm.Threshold).toBe(10);
    expect(alarm.EvaluationPeriods).toBe(2);
    expect(alarm.DatapointsToAlarm).toBe(2);

    const returned = alarm.Metrics.filter((q: any) => q.ReturnData !== false);
    expect(returned).toHaveLength(1);
    const inputs = alarm.Metrics.filter((q: any) => q.MetricStat);
    // Each count is 0 where it has no datapoint, so one without the other still sums.
    expect(returned[0].Expression.split(' + ').sort()).toEqual(inputs.map((q: any) => `FILL(${q.Id}, 0)`).sort());
    expect(inputs.map((q: any) => q.MetricStat.Metric.MetricName).sort())
      .toEqual(['HTTPCode_ELB_5XX_Count', 'HTTPCode_Target_5XX_Count']);

    const loadBalancers = resourcesOfType(s.templates['OpenWebUI-Compute'], 'AWS::ElasticLoadBalancingV2::LoadBalancer');
    expect(loadBalancers).toHaveLength(1);
    for (const input of inputs) {
      expect(input.ReturnData).toBe(false);
      expect(input.MetricStat.Metric.Namespace).toBe('AWS/ApplicationELB');
      expect(input.MetricStat.Stat).toBe('Sum');
      expect(input.MetricStat.Period).toBe(300);
      // The whole load balancer, the deployment's own.
      expect(input.MetricStat.Metric.Dimensions).toEqual([
        { Name: 'LoadBalancer', Value: { 'Fn::GetAtt': [loadBalancers[0].id, 'LoadBalancerFullName'] } },
      ]);
    }
  });

  test('database capacity: 90 % of the maximum for 15 minutes, on the cluster', () => {
    const alarm = named(alarms, 'owui-open-webui-database-capacity');
    const clusters = resourcesOfType(data, 'AWS::RDS::DBCluster');
    expect(clusters).toHaveLength(1);
    expect(alarm.Namespace).toBe('AWS/RDS');
    expect(alarm.MetricName).toBe('ACUUtilization');
    expect(dimensions(alarm)).toEqual({ DBClusterIdentifier: { Ref: clusters[0].id } });
    expect([alarm.Statistic, alarm.Period]).toEqual(['Average', 300]);
    expect(alarm.ComparisonOperator).toBe('GreaterThanOrEqualToThreshold');
    expect(alarm.Threshold).toBe(90);
    expect([alarm.EvaluationPeriods, alarm.DatapointsToAlarm]).toEqual([3, 3]);
    expect(alarm.AlarmDescription).toContain('(8 ACU)');
  });

  test('5xx names the log group the tasks write to', () => {
    const groups = resourcesOfType(s.templates['OpenWebUI-Compute'], 'AWS::Logs::LogGroup')
      .map(({ resource }) => resource.Properties.LogGroupName);
    expect(groups).toContain('/ecs/open-webui');
    expect(named(alarms, 'owui-open-webui-5xx').AlarmDescription).toContain('(/ecs/open-webui)');
  });

  test('database connections: on the writer, 80 % of 200 for each ACU of the maximum', () => {
    const alarm = named(alarms, 'owui-open-webui-database-connections');
    const cluster = resourcesOfType(data, 'AWS::RDS::DBCluster')[0];
    expect(cluster.resource.Properties.ServerlessV2ScalingConfiguration).toEqual({ MinCapacity: 0.5, MaxCapacity: 8 });
    expect(alarm.Namespace).toBe('AWS/RDS');
    expect(alarm.MetricName).toBe('DatabaseConnections');
    expect(dimensions(alarm)).toEqual({ DBClusterIdentifier: { Ref: cluster.id }, Role: 'WRITER' });
    expect([alarm.Statistic, alarm.Period]).toEqual(['Maximum', 300]);
    expect(alarm.ComparisonOperator).toBe('GreaterThanOrEqualToThreshold');
    expect(alarm.Threshold).toBe(1280);
    expect([alarm.EvaluationPeriods, alarm.DatapointsToAlarm]).toEqual([3, 3]);
  });

  test('cache: memory at 80 % and CPU at 45 % for 15 minutes, on the group\'s one node', () => {
    const groups = resourcesOfType(data, 'AWS::ElastiCache::ReplicationGroup');
    expect(groups).toHaveLength(1);
    const node = { CacheClusterId: { 'Fn::Join': ['', [{ Ref: groups[0].id }, '-001']] } };
    const expected: Array<[string, string, number]> = [
      ['owui-open-webui-cache-memory', 'DatabaseMemoryUsagePercentage', 80],
      ['owui-open-webui-cache-cpu', 'CPUUtilization', 45],
    ];
    for (const [name, metric, threshold] of expected) {
      const alarm = named(alarms, name);
      expect(alarm.Namespace).toBe('AWS/ElastiCache');
      expect(alarm.MetricName).toBe(metric);
      expect(dimensions(alarm)).toEqual(node);
      expect([alarm.Statistic, alarm.Period]).toEqual(['Average', 300]);
      expect(alarm.ComparisonOperator).toBe('GreaterThanOrEqualToThreshold');
      expect(alarm.Threshold).toBe(threshold);
      expect([alarm.EvaluationPeriods, alarm.DatapointsToAlarm]).toEqual([3, 3]);
    }
  });

  test('every text that reaches a template is ASCII', () => {
    // CloudFormation keeps another character as "?" in the template it stores.
    for (const alarm of alarms) expect(alarm.AlarmDescription).toMatch(/^[\x20-\x7e]+$/);
  });
});

describe('a named environment with a second cache node', () => {
  test('the names carry the environment, each node has its pair, and connections follow the maximum', () => {
    const s = synthesized(['-c', 'metering=off', '-c', 'environment=dev', '-c', 'redisFailover=on']);
    const alarms = allAlarms(s);
    expectQuietAndEnabled(alarms);
    expect(named(alarms, 'dev-open-webui-5xx').AlarmDescription).toContain('(/ecs/dev-open-webui)');
    expect(alarms.map((a) => a.AlarmName).sort()).toEqual([
      'dev-open-webui-5xx',
      'dev-open-webui-cache-cpu-node-1',
      'dev-open-webui-cache-cpu-node-2',
      'dev-open-webui-cache-memory-node-1',
      'dev-open-webui-cache-memory-node-2',
      'dev-open-webui-database-capacity',
      'dev-open-webui-database-connections',
      'dev-open-webui-no-healthy-hosts',
    ]);
    const group = resourcesOfType(s.templates['OpenWebUI-Dev-Data'], 'AWS::ElastiCache::ReplicationGroup')[0];
    for (const node of [1, 2]) {
      for (const kind of ['cpu', 'memory']) {
        expect(dimensions(named(alarms, `dev-open-webui-cache-${kind}-node-${node}`))).toEqual({
          CacheClusterId: { 'Fn::Join': ['', [{ Ref: group.id }, `-00${node}`]] },
        });
      }
    }
    // dev: 0.5 to 4 ACU.
    expect(named(alarms, 'dev-open-webui-database-connections').Threshold).toBe(640);
    expect(named(alarms, 'dev-open-webui-database-capacity').AlarmDescription).toContain('(4 ACU)');
  }, TIMEOUT);
});

describe('alarms with metering on', () => {
  useConsolePlaceholder();

  const ARGS = ['-c', 'metering=on', '-c', 'enableModelRefresh=true'];
  let plain: Synthesis;
  let withEmail: Synthesis;
  let withTopic: Synthesis;
  beforeAll(() => {
    plain = synthesized(ARGS);
    withEmail = synthesized([...ARGS, '-c', `alarmNotification=${EMAIL}`]);
    withTopic = synthesized([...ARGS, '-c', `alarmNotification=${TOPIC_ARN}`]);
  }, 3 * TIMEOUT);

  const meteringTopic = (s: Synthesis) => {
    const topics = resourcesOfType(s.templates['OpenWebUI-Metering'], 'AWS::SNS::Topic');
    expect(topics).toHaveLength(1);
    return { Ref: topics[0].id };
  };

  test('the five are there, and no metering alarm is repeated outside the metering stack', () => {
    const byStack = alarmsByStack(plain);
    const base = [...byStack['OpenWebUI-Compute'], ...byStack['OpenWebUI-Data']].map((a) => a.AlarmName).sort();
    expect(base).toEqual([...BASE_ALARMS, GATE].sort());
    expect(byStack['OpenWebUI-Metering'].length).toBeGreaterThan(0);
    for (const alarm of byStack['OpenWebUI-Metering']) {
      expect(alarm.AlarmName).toMatch(/^open-webui-metering-/);
    }
    // What the base alarms watch (the load balancer, the cluster, the cache)
    // the metering module's do not: none of its alarms reads those namespaces.
    const namespaces = (alarm: Alarm): string[] => [
      alarm.Namespace, ...(alarm.Metrics ?? []).map((q: any) => q.MetricStat?.Metric.Namespace),
    ].filter(Boolean);
    const meteringWatches = new Set([...byStack['OpenWebUI-Metering'], ...byStack['OpenWebUI-Gateway']].flatMap(namespaces));
    expect(meteringWatches.size).toBeGreaterThan(0);
    for (const namespace of ['AWS/ApplicationELB', 'AWS/RDS', 'AWS/ElastiCache']) {
      expect(meteringWatches.has(namespace)).toBe(false);
    }
  });

  test('without the setting: the metering alarms notify their topic and nothing else does', () => {
    const byStack = alarmsByStack(plain);
    const topic = meteringTopic(plain);
    for (const alarm of byStack['OpenWebUI-Metering']) {
      expect([alarm.AlarmName, alarm.AlarmActions]).toEqual([alarm.AlarmName, [topic]]);
    }
    for (const stack of ['OpenWebUI-Compute', 'OpenWebUI-Data', 'OpenWebUI-Gateway']) {
      for (const alarm of byStack[stack]) {
        expect([alarm.AlarmName, alarm.AlarmActions]).toEqual([alarm.AlarmName, undefined]);
      }
    }
    expect(byStack['OpenWebUI-Gateway']).toHaveLength(1);
  });

  test('the setting adds no alarm, takes none away and changes nothing but their actions', () => {
    const withoutActions = (s: Synthesis) => allAlarms(s)
      .map((a) => JSON.stringify({ ...a, AlarmActions: undefined })).sort();
    expect(withoutActions(withEmail)).toEqual(withoutActions(plain));
    expect(withoutActions(withTopic)).toEqual(withoutActions(plain));
  });

  test('an e-mail address: one topic in the Data stack with the address subscribed', () => {
    const before = typesIn(plain, 'AWS::SNS::Topic').map((t) => `${t.stack}/${t.id}`);
    const added = typesIn(withEmail, 'AWS::SNS::Topic').filter((t) => !before.includes(`${t.stack}/${t.id}`));
    expect(added).toHaveLength(1);
    expect(added[0].stack).toBe('OpenWebUI-Data');
    expect(added[0].resource.Properties.TopicName).toBe('owui-open-webui-alarms');
    // Not encrypted with a key of the stack's: an alarm could not publish to it without a key policy.
    expect(added[0].resource.Properties.KmsMasterKeyId).toBeUndefined();

    const subscriptions = typesIn(withEmail, 'AWS::SNS::Subscription');
    expect(subscriptions).toHaveLength(1);
    expect(subscriptions[0].stack).toBe('OpenWebUI-Data');
    expect(subscriptions[0].resource.Properties).toEqual({
      Protocol: 'email', Endpoint: EMAIL, TopicArn: { Ref: added[0].id },
    });
    expect(added[0].resource.Properties.DisplayName).toBe('open-webui alarms');
    // An output to read, not an export another stack could come to depend on.
    expect(withEmail.templates['OpenWebUI-Data'].Outputs!.AlarmTopicArn).toEqual({
      Description: expect.any(String), Value: { Ref: added[0].id },
    });
  });

  test('an ARN: no topic and no subscription are made', () => {
    const ids = (s: Synthesis, type: string) => typesIn(s, type).map((t) => `${t.stack}/${t.id}`).sort();
    expect(ids(withTopic, 'AWS::SNS::Topic')).toEqual(ids(plain, 'AWS::SNS::Topic'));
    expect(ids(withTopic, 'AWS::SNS::Subscription')).toEqual([]);
    expect(withTopic.templates['OpenWebUI-Data'].Outputs!.AlarmTopicArn).toBeUndefined();
  });

  test.each([
    ['an e-mail address', () => withEmail, NAMED_TOPIC('owui-open-webui-alarms')],
    ['an ARN', () => withTopic, TOPIC_ARN],
  ])('%s: every alarm of every stack notifies it, the deployment gate excepted', (_name, get, target) => {
    const s = get();
    const byStack = alarmsByStack(s);
    const topic = meteringTopic(s);
    expect(Object.keys(byStack).filter((stack) => byStack[stack].length > 0).sort())
      .toEqual(['OpenWebUI-Compute', 'OpenWebUI-Data', 'OpenWebUI-Gateway', 'OpenWebUI-Metering']);
    for (const [stack, alarms] of Object.entries(byStack)) {
      for (const alarm of alarms) {
        const expected = alarm.AlarmName === GATE
          ? undefined
          : stack === 'OpenWebUI-Metering' ? [topic, target] : [target];
        expect([stack, alarm.AlarmName, alarm.AlarmActions]).toEqual([stack, alarm.AlarmName, expected]);
        expect(alarm.OKActions).toBeUndefined();
        expect([alarm.AlarmName, alarm.ActionsEnabled]).not.toEqual([alarm.AlarmName, false]);
      }
    }
  });

  test('no topic policy and no key comes with it', () => {
    for (const s of [plain, withEmail, withTopic]) {
      expect(typesIn(s, 'AWS::SNS::TopicPolicy')).toEqual([]);
      expect(typesIn(s, 'AWS::KMS::Key')).toEqual([]);
    }
  });
});

describe('the alarmNotification setting', () => {
  test('not given is no target', () => {
    for (const raw of [undefined, null, '']) {
      expect(checkedAlarmNotification(raw, 'us-east-1')).toEqual({ kind: 'none' });
    }
    expect(alarmTopicArn({ kind: 'none' })).toBeUndefined();
  });

  test('an e-mail address or a standard topic\'s ARN is taken', () => {
    expect(checkedAlarmNotification(EMAIL, 'us-east-1')).toEqual({ kind: 'email', address: EMAIL });
    expect(checkedAlarmNotification(TOPIC_ARN, 'us-east-1')).toEqual({ kind: 'topic', topicArn: TOPIC_ARN });
    expect(checkedAlarmNotification('arn:aws-us-gov:sns:us-gov-west-1:111111111111:ops_1', 'us-gov-west-1').kind).toBe('topic');
    // A Region not known at synthesis is not compared.
    expect(checkedAlarmNotification(TOPIC_ARN, undefined).kind).toBe('topic');
    expect(checkedAlarmNotification('arn:aws:sns:eu-west-1:111111111111:operations', Aws.REGION).kind).toBe('topic');
    expect(alarmTopicArn({ kind: 'topic', topicArn: TOPIC_ARN }, 'dev')).toBe(TOPIC_ARN);
  });

  test('anything else is refused, and the message names the setting', () => {
    const refused: unknown[] = [
      'operator', 'operator@', '@example.com', 'operator@example', 'a b@example.com',
      'Operator <operator@example.com>', 'a@example.com,b@example.com', 'https://example.com/hook',
      'arn:aws:sns:us-east-1:111111111111:orders.fifo', // a FIFO topic takes no alarm
      'arn:aws:sqs:us-east-1:111111111111:queue',
      'arn:aws:sns:us-east-1:111111111111:', 'arn:aws:sns:us-east-1:1111:topic',
      'arn:aws:sns:us-east-1:111111111111:topic:6f2c6a7e-subscription',
      'op\u00e9rateur@example.com', 'operator@ex\u00e4mple.com', 'operator@example..com', 'operator@-example.com',
      7, true, { address: EMAIL }, [EMAIL],
    ];
    for (const raw of refused) {
      expect(() => checkedAlarmNotification(raw, 'us-east-1')).toThrow(/^alarmNotification must be/);
    }
    // What looks like an ARN is told what an ARN of a topic is.
    expect(() => checkedAlarmNotification('arn:aws:sns:us-east-1:111111111111:orders.fifo', 'us-east-1'))
      .toThrow('the ARN of a standard SNS topic (arn:aws:sns:<region>:<account>:<name>)');
    expect(() => checkedAlarmNotification('nobody', 'us-east-1')).not.toThrow(/standard SNS topic/);
  });

  test('addresses in use are taken', () => {
    for (const address of ['first.last+alarms@example.co.uk', 'ops_team-1@mail.example.org', 'A1@example.io']) {
      expect(checkedAlarmNotification(address, 'us-east-1')).toEqual({ kind: 'email', address });
    }
  });

  test('a topic of another Region is refused', () => {
    expect(() => checkedAlarmNotification('arn:aws:sns:eu-west-1:111111111111:operations', 'us-east-1'))
      .toThrow('alarmNotification names a topic in eu-west-1, and the deployment is in us-east-1');
  });

  test('the names start with the environment, or owui for the default deployment', () => {
    expect(alarmNamePrefix()).toBe('owui-open-webui');
    expect(alarmNamePrefix('prod')).toBe('prod-open-webui');
    expect(alarmTopicName()).toBe('owui-open-webui-alarms');
    expect(alarmTopicName('dev')).toBe('dev-open-webui-alarms');
  });

  test('a value the setting does not take stops the synthesis', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', 'alarmNotification=nobody']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('alarmNotification must be an e-mail address or the ARN of an SNS topic, got "nobody".');
  }, TIMEOUT);

  test('an ARN with metering off: the five notify it and nothing is made', () => {
    const s = synthesized(['-c', 'metering=off', '-c', `alarmNotification=${TOPIC_ARN}`]);
    const alarms = allAlarms(s);
    expectQuietAndEnabled(alarms);
    expect(alarms.map((a) => [a.AlarmName, a.AlarmActions]).sort()).toEqual(
      [...BASE_ALARMS.map((name) => [name, [TOPIC_ARN]]), [GATE, undefined]].sort(),
    );
    expect(typesIn(s, 'AWS::SNS::Topic')).toEqual([]);
  }, TIMEOUT);

  test('a named environment reads its own key of the config file, and its topic carries its name', () => {
    const fs = require('fs') as typeof import('fs');
    const os = require('os') as typeof import('os');
    const path = require('path') as typeof import('path');
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-alarm-test-'));
    try {
      const file = path.join(dir, 'deploy.config.json');
      // The plain key is the default deployment's and is not read by dev.
      fs.writeFileSync(file, JSON.stringify({ alarmNotification: TOPIC_ARN, devAlarmNotification: EMAIL }));
      const args = OFFLINE_ARGS.map((a) => (a.startsWith('deployConfig=') ? `deployConfig=${file}` : a));
      const s = synthesize([...args, '-c', 'metering=off', '-c', 'environment=dev']);
      expect(s.status).toBe(0);
      const topics = typesIn(s, 'AWS::SNS::Topic');
      expect(topics.map((t) => [t.stack, t.resource.Properties.TopicName, t.resource.Properties.DisplayName]))
        .toEqual([['OpenWebUI-Dev-Data', 'dev-open-webui-alarms', 'dev-open-webui alarms']]);
      expect(typesIn(s, 'AWS::SNS::Subscription').map((t) => t.resource.Properties.Endpoint)).toEqual([EMAIL]);
      for (const alarm of allAlarms(s)) {
        expect([alarm.AlarmName, alarm.AlarmActions]).toEqual([
          alarm.AlarmName,
          alarm.AlarmName === 'dev-open-webui-no-healthy-hosts' ? undefined : [NAMED_TOPIC('dev-open-webui-alarms')],
        ]);
      }
      expect(named(allAlarms(s), 'dev-open-webui-5xx').AlarmActions).toEqual([NAMED_TOPIC('dev-open-webui-alarms')]);
      expect(named(allAlarms(s), 'dev-open-webui-no-healthy-hosts').AlarmActions).toBeUndefined();
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }, TIMEOUT);
});
