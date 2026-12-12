// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The data layer's backups and failover, read from the templates of the REAL
// composition root (bin/app.ts): how long Aurora keeps its automated
// backups, whether the Redis node is snapshotted, and whether it has a
// second node to fail over to. Each is a setting (lib/data-settings.ts) with
// a default; these tests hold both. They also hold what keeps the stores a
// deployment cannot rebuild: the database, the upload bucket and the user
// pool stay when their stack goes, the bucket keeps earlier versions for 35
// days, and the pool refuses a delete call.
//
// The Redis snapshot is off by default, and the default is the test: on a
// replication group that takes no snapshot yet, ElastiCache refuses the days
// without the node to take them from, so a default of a day or more fails
// the update of every deployment that exists. The node is a setting of its
// own, written only when given.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { DATA_SETTING_DEFAULTS, checkedDataSettings } from '../lib/data-settings';
import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, Template, resourcesOfType, synthesize } from './offline';

const ARGS = [...OFFLINE_ARGS, '-c', 'metering=off'];
const TIMEOUT = 240_000;

function only(template: Template, type: string): Record<string, any> {
  const found = resourcesOfType(template, type);
  if (found.length !== 1) throw new Error(`expected one ${type} in the stack, found ${found.length}`);
  return found[0].resource.Properties;
}
const cluster = (data: Template) => only(data, 'AWS::RDS::DBCluster');
const redis = (data: Template) => only(data, 'AWS::ElastiCache::ReplicationGroup');

/** Synthesizes with a deploy.config.json of this content. */
function withConfigFile(content: Record<string, unknown>, extra: string[]) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-data-test-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(content));
    return synthesize([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
      '-c', `deployConfig=${file}`, '-c', 'metering=off', ...extra]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe('the data layer, as deployed by default', () => {
  let data: Template;
  let auth: Template;
  beforeAll(() => {
    const s = synthesize(ARGS);
    if (s.status !== 0) throw new Error(s.output);
    data = s.templates['OpenWebUI-Data'];
    auth = s.templates['OpenWebUI-Auth'];
  }, TIMEOUT);

  test('Aurora keeps its automated backups for 7 days', () => {
    expect(cluster(data).BackupRetentionPeriod).toBe(7);
  });

  test('the Redis node is not snapshotted, said in the template, and no node is named', () => {
    expect(redis(data).SnapshotRetentionLimit).toBe(0);
    expect(redis(data)).not.toHaveProperty('SnapshottingClusterId');
  });

  test('Redis is one node with no failover', () => {
    const group = redis(data);
    expect(group.NumCacheClusters).toBe(1);
    expect(group.AutomaticFailoverEnabled).toBe(false);
    expect(group.MultiAZEnabled).toBe(false);
  });

  test('what the data stores already had is still there', () => {
    expect(cluster(data).StorageEncrypted).toBe(true);
    expect(cluster(data).DeletionProtection).toBe(true);
    const group = redis(data);
    expect(group.TransitEncryptionEnabled).toBe(true);
    expect(group.AtRestEncryptionEnabled).toBe(true);
    expect(group.CacheNodeType).toBe('cache.t3.micro');
  });

  // The stores a deployment cannot rebuild: the database, the uploads and
  // the user directory. (The metering table is the fourth, held in
  // metering-durability.test.ts.) Each stays in the account when its stack
  // is deleted and when an update would replace it.
  test('the database, the upload bucket and the user pool outlive their stacks', () => {
    const kept = [
      ...resourcesOfType(data, 'AWS::RDS::DBCluster'),
      ...resourcesOfType(data, 'AWS::S3::Bucket'),
      ...resourcesOfType(auth, 'AWS::Cognito::UserPool'),
    ];
    expect(kept.map((k) => k.resource.Type).sort()).toEqual(
      ['AWS::Cognito::UserPool', 'AWS::RDS::DBCluster', 'AWS::S3::Bucket'],
    );
    for (const { id, resource } of kept) {
      expect([id, resource.DeletionPolicy]).toEqual([id, 'Retain']);
      expect([id, resource.UpdateReplacePolicy]).toEqual([id, 'Retain']);
    }
  });

  test('the upload bucket keeps earlier versions of an object 35 days, whatever its key', () => {
    const bucket = only(data, 'AWS::S3::Bucket');
    expect(bucket.VersioningConfiguration).toEqual({ Status: 'Enabled' });
    const expiring = (bucket.LifecycleConfiguration.Rules as any[]).filter((r) => r.NoncurrentVersionExpiration);
    expect(expiring).toHaveLength(1);
    expect(expiring[0].Status).toBe('Enabled');
    expect(expiring[0].NoncurrentVersionExpiration).toEqual({ NoncurrentDays: 35 });
    // The rule is the whole bucket's: no prefix, tag or size narrows it.
    for (const narrowing of ['Prefix', 'TagFilters', 'ObjectSizeGreaterThan', 'ObjectSizeLessThan']) {
      expect(expiring[0]).not.toHaveProperty(narrowing);
    }
  });

  test('the user pool refuses a delete call, and its feature plan is written out', () => {
    const pool = only(auth, 'AWS::Cognito::UserPool');
    expect(pool.DeletionProtection).toBe('ACTIVE');
    expect(pool.UserPoolTier).toBe('ESSENTIALS');
  });
});

describe('the data layer\'s settings', () => {
  test('context sets the three of them', () => {
    const s = synthesize([...ARGS,
      '-c', 'auroraBackupRetentionDays=14', '-c', 'redisSnapshotRetentionDays=5', '-c', 'redisFailover=on']);
    expect(s.status).toBe(0);
    const data = s.templates['OpenWebUI-Data'];
    expect(cluster(data).BackupRetentionPeriod).toBe(14);
    const group = redis(data);
    expect(group.SnapshotRetentionLimit).toBe(5);
    // The days alone, as a new deployment turns snapshots on: no node named.
    expect(group).not.toHaveProperty('SnapshottingClusterId');
    // Failover: a second node, in another Availability Zone, promoted by ElastiCache.
    expect(group.NumCacheClusters).toBe(2);
    expect(group.AutomaticFailoverEnabled).toBe(true);
    expect(group.MultiAZEnabled).toBe(true);
  }, TIMEOUT);

  test('redisSnapshotNode names the node the snapshot is taken from, beside the days', () => {
    const s = synthesize([...ARGS,
      '-c', 'redisSnapshotRetentionDays=1', '-c', 'redisSnapshotNode=abcdefghij-001']);
    expect(s.status).toBe(0);
    const group = redis(s.templates['OpenWebUI-Data']);
    expect(group.SnapshotRetentionLimit).toBe(1);
    expect(group.SnapshottingClusterId).toBe('abcdefghij-001');
    // It names a node of the group CloudFormation made: the group gets no id of its own.
    expect(group).not.toHaveProperty('ReplicationGroupId');
  }, TIMEOUT);

  test('redisSnapshotNode with no snapshot stops the synthesis: at the default, and at 0', () => {
    for (const days of [[], ['-c', 'redisSnapshotRetentionDays=0']]) {
      const s = synthesize([...ARGS, ...days, '-c', 'redisSnapshotNode=abcdefghij-001']);
      expect(s.status).not.toBe(0);
      expect(s.output).toContain('redisSnapshotNode is "abcdefghij-001" and redisSnapshotRetentionDays is 0');
    }
  }, TIMEOUT);

  test('redisSnapshotRetentionDays=0 turns snapshots off, and says so in the template', () => {
    const s = synthesize([...ARGS, '-c', 'redisSnapshotRetentionDays=0']);
    expect(s.status).toBe(0);
    const group = redis(s.templates['OpenWebUI-Data']);
    // Written out, not left to the service's default: an update then turns them off.
    expect(group.SnapshotRetentionLimit).toBe(0);
    // The other two settings keep their defaults.
    expect(cluster(s.templates['OpenWebUI-Data']).BackupRetentionPeriod).toBe(7);
    expect(group.NumCacheClusters).toBe(1);
  }, TIMEOUT);

  test('the config file sets them, as numbers or as text; redisFailover=off is one node', () => {
    // The number 0 here is the case a read with || would take for "not given"
    // (the context test above passes the text "0", which || would let through).
    const s = withConfigFile(
      { auroraBackupRetentionDays: '21', redisSnapshotRetentionDays: 0, redisFailover: 'off' }, []);
    expect(s.status).toBe(0);
    const data = s.templates['OpenWebUI-Data'];
    expect(cluster(data).BackupRetentionPeriod).toBe(21);
    expect(redis(data).SnapshotRetentionLimit).toBe(0);
    expect(redis(data).NumCacheClusters).toBe(1);
    expect(redis(data).AutomaticFailoverEnabled).toBe(false);
    expect(redis(data).MultiAZEnabled).toBe(false);
  }, TIMEOUT);

  test('context wins over the config file', () => {
    const s = withConfigFile({ auroraBackupRetentionDays: 21 }, ['-c', 'auroraBackupRetentionDays=3']);
    expect(s.status).toBe(0);
    expect(cluster(s.templates['OpenWebUI-Data']).BackupRetentionPeriod).toBe(3);
  }, TIMEOUT);

  test('a named environment reads its own keys in the config file, not the default deployment\'s', () => {
    const s = withConfigFile(
      { auroraBackupRetentionDays: 30, redisFailover: 'on', devRedisSnapshotRetentionDays: '3',
        // The default deployment's node is not this environment's.
        redisSnapshotNode: 'abcdefghij-001' },
      ['-c', 'environment=dev']);
    expect(s.status).toBe(0);
    const data = s.templates['OpenWebUI-Dev-Data'];
    expect(cluster(data).BackupRetentionPeriod).toBe(7);
    expect(redis(data).NumCacheClusters).toBe(1);
    expect(redis(data).SnapshotRetentionLimit).toBe(3);
    expect(redis(data)).not.toHaveProperty('SnapshottingClusterId');
  }, TIMEOUT);

  test('a named environment: its own context key, then the plain context key, then its key in the file', () => {
    const s = withConfigFile(
      { devAuroraBackupRetentionDays: 30, devRedisSnapshotRetentionDays: 4, devRedisFailover: 'off',
        devRedisSnapshotNode: 'abcdefghij-001' },
      ['-c', 'environment=dev',
        // Its own key in context wins over the plain one beside it.
        '-c', 'devRedisFailover=on', '-c', 'redisFailover=off',
        // The plain key in context is this run's deployment, and wins over the file.
        '-c', 'auroraBackupRetentionDays=9',
        // An empty value is not a value: the file's applies.
        '-c', 'redisSnapshotRetentionDays=']);
    expect(s.status).toBe(0);
    const data = s.templates['OpenWebUI-Dev-Data'];
    expect(redis(data).NumCacheClusters).toBe(2);
    expect(cluster(data).BackupRetentionPeriod).toBe(9);
    expect(redis(data).SnapshotRetentionLimit).toBe(4);
    // The environment's own key in the file, with nothing in context.
    expect(redis(data).SnapshottingClusterId).toBe('abcdefghij-001');
  }, TIMEOUT);

  test('a value the setting does not take stops the synthesis and names the setting', () => {
    const s = synthesize([...ARGS, '-c', 'auroraBackupRetentionDays=0']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('auroraBackupRetentionDays must be a whole number of days from 1 to 35, got "0"');
  }, TIMEOUT);
});

describe('what each setting takes (lib/data-settings.ts)', () => {
  test('nothing given is the defaults: 7 days, no Redis snapshot and no node named, no failover, no access control', () => {
    expect(DATA_SETTING_DEFAULTS).toEqual({
      auroraBackupRetentionDays: 7, redisSnapshotRetentionDays: 0, redisSnapshotNode: undefined,
      redisFailover: false, redisAccessControl: 'off', redisPasswordSerial: 1,
    });
    expect(checkedDataSettings({})).toEqual(DATA_SETTING_DEFAULTS);
    // toEqual takes a missing key for an undefined one: the node is held by itself.
    expect(checkedDataSettings({}).redisSnapshotNode).toBeUndefined();
    expect(checkedDataSettings({ redisSnapshotRetentionDays: 5 }).redisSnapshotNode).toBeUndefined();
    expect(checkedDataSettings({
      auroraBackupRetentionDays: '', redisSnapshotRetentionDays: null, redisSnapshotNode: '',
      redisFailover: undefined,
    })).toEqual(DATA_SETTING_DEFAULTS);
  });

  test.each([
    'abcdefghij-001',
    'abcdefghij-002',
    'a',
    'my-cache-0001-001',
    `a${'b'.repeat(49)}`,
  ])('redisSnapshotNode takes %p, with a day or more', (node) => {
    expect(checkedDataSettings({ redisSnapshotRetentionDays: 1, redisSnapshotNode: node }).redisSnapshotNode)
      .toBe(node);
  });

  test.each([
    'Abcdefghij-001',
    '1bcdefghij-001',
    'abcdefghij--001',
    'abcdefghij-',
    '-abcdefghij',
    'abcdefghij_001',
    'abcdefghij 001',
    ' abcdefghij-001',
    ' ',
    'abcdefghij-001\n',
    `a${'b'.repeat(50)}`,
    'arn:aws:elasticache:us-east-1:123456789012:cluster:abcdefghij-001',
    1,
    true,
    ['abcdefghij-001'],
  ])('redisSnapshotNode refuses %p', (node) => {
    expect(() => checkedDataSettings({ redisSnapshotRetentionDays: 1, redisSnapshotNode: node }))
      .toThrow('redisSnapshotNode must be the id of a node of the Redis replication group');
  });

  test('redisSnapshotNode is refused while no snapshot is taken: the default, 0, and "0"', () => {
    for (const days of [undefined, 0, '0']) {
      expect(() => checkedDataSettings({ redisSnapshotRetentionDays: days, redisSnapshotNode: 'abcdefghij-001' }))
        .toThrow('redisSnapshotNode is "abcdefghij-001" and redisSnapshotRetentionDays is 0');
    }
    // A form that is wrong is named first, whatever the days.
    expect(() => checkedDataSettings({ redisSnapshotNode: 'ABC' }))
      .toThrow('redisSnapshotNode must be the id of a node');
  });

  test.each([
    ['auroraBackupRetentionDays', '1', 1],
    ['auroraBackupRetentionDays', 35, 35],
    ['redisSnapshotRetentionDays', 0, 0],
    ['redisSnapshotRetentionDays', '0', 0],
    ['redisSnapshotRetentionDays', '35', 35],
  ])('%s takes %p', (name, value, days) => {
    expect((checkedDataSettings({ [name]: value }) as any)[name]).toBe(days);
  });

  test.each([
    ['auroraBackupRetentionDays', 0],
    ['auroraBackupRetentionDays', '36'],
    ['auroraBackupRetentionDays', 'seven'],
    ['auroraBackupRetentionDays', '7.5'],
    ['auroraBackupRetentionDays', 7.5],
    ['auroraBackupRetentionDays', '-1'],
    ['auroraBackupRetentionDays', ' 7'],
    ['auroraBackupRetentionDays', '07'],
    ['auroraBackupRetentionDays', true],
    ['redisSnapshotRetentionDays', '36'],
    ['redisSnapshotRetentionDays', -1],
    ['redisSnapshotRetentionDays', 'off'],
  ])('%s refuses %p', (name, value) => {
    expect(() => checkedDataSettings({ [name]: value })).toThrow(`${name} must be a whole number of days`);
  });

  test('redisFailover is on or off, nothing else', () => {
    expect(checkedDataSettings({ redisFailover: 'on' }).redisFailover).toBe(true);
    expect(checkedDataSettings({ redisFailover: 'off' }).redisFailover).toBe(false);
    for (const value of ['true', 'ON', true, 1, 'yes']) {
      expect(() => checkedDataSettings({ redisFailover: value })).toThrow('redisFailover must be \'on\' or \'off\'');
    }
  });
});
