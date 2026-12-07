// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The data layer's backups and failover, read from the templates of the REAL
// composition root (bin/app.ts): how long Aurora keeps its automated
// backups, whether the Redis node is snapshotted, and whether it has a
// second node to fail over to. Each is a setting (lib/data-settings.ts) with
// a default; these tests hold both.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { DATA_SETTING_DEFAULTS, checkedDataSettings } from '../lib/data-settings';
import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, Template, resourcesOfType, synthesize } from './offline';

const ARGS = [...OFFLINE_ARGS, '-c', 'metering=off'];
const TIMEOUT = 240_000;

function only(template: Template, type: string): Record<string, any> {
  const found = resourcesOfType(template, type);
  if (found.length !== 1) throw new Error(`expected one ${type} in the Data stack, found ${found.length}`);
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
  beforeAll(() => {
    const s = synthesize(ARGS);
    if (s.status !== 0) throw new Error(s.output);
    data = s.templates['OpenWebUI-Data'];
  }, TIMEOUT);

  test('Aurora keeps its automated backups for 7 days', () => {
    expect(cluster(data).BackupRetentionPeriod).toBe(7);
  });

  test('the Redis node is snapshotted daily and the snapshot kept for 1 day', () => {
    expect(redis(data).SnapshotRetentionLimit).toBe(1);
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
    // Failover: a second node, in another Availability Zone, promoted by ElastiCache.
    expect(group.NumCacheClusters).toBe(2);
    expect(group.AutomaticFailoverEnabled).toBe(true);
    expect(group.MultiAZEnabled).toBe(true);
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
      { auroraBackupRetentionDays: 30, redisFailover: 'on', devRedisSnapshotRetentionDays: '3' },
      ['-c', 'environment=dev']);
    expect(s.status).toBe(0);
    const data = s.templates['OpenWebUI-Dev-Data'];
    expect(cluster(data).BackupRetentionPeriod).toBe(7);
    expect(redis(data).NumCacheClusters).toBe(1);
    expect(redis(data).SnapshotRetentionLimit).toBe(3);
  }, TIMEOUT);

  test('a named environment: its own context key, then the plain context key, then its key in the file', () => {
    const s = withConfigFile(
      { devAuroraBackupRetentionDays: 30, devRedisSnapshotRetentionDays: 4, devRedisFailover: 'off' },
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
  }, TIMEOUT);

  test('a value the setting does not take stops the synthesis and names the setting', () => {
    const s = synthesize([...ARGS, '-c', 'auroraBackupRetentionDays=0']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('auroraBackupRetentionDays must be a whole number of days from 1 to 35, got "0"');
  }, TIMEOUT);
});

describe('what each setting takes (lib/data-settings.ts)', () => {
  test('nothing given is the defaults: 7 days, 1 day, no failover', () => {
    expect(DATA_SETTING_DEFAULTS).toEqual({
      auroraBackupRetentionDays: 7, redisSnapshotRetentionDays: 1, redisFailover: false,
    });
    expect(checkedDataSettings({})).toEqual(DATA_SETTING_DEFAULTS);
    expect(checkedDataSettings({
      auroraBackupRetentionDays: '', redisSnapshotRetentionDays: null, redisFailover: undefined,
    })).toEqual(DATA_SETTING_DEFAULTS);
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
