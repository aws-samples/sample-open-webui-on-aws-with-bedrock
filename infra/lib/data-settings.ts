// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The data layer's settings, read from CDK context or deploy.config.json
 * (bin/app.ts) and checked here, before any stack is made: a value that is
 * not what the setting takes stops the synthesis and names the setting.
 */
export interface DataSettings {
  /** Days Aurora keeps its automated backups (point-in-time restore window). */
  auroraBackupRetentionDays: number;
  /** Days ElastiCache keeps each daily snapshot of the Redis node; 0 takes none. */
  redisSnapshotRetentionDays: number;
  /** A second Redis node in another Availability Zone, with automatic failover. */
  redisFailover: boolean;
}

export const DATA_SETTING_DEFAULTS: DataSettings = {
  auroraBackupRetentionDays: 7,
  redisSnapshotRetentionDays: 1,
  redisFailover: false,
};

/** What Amazon RDS and ElastiCache accept. */
const AURORA_BACKUP_DAYS = { min: 1, max: 35 };
const REDIS_SNAPSHOT_DAYS = { min: 0, max: 35 };

/** Not given: the next source, or the default, applies. */
export function absent(value: unknown): boolean {
  return value === undefined || value === null || value === '';
}

function wholeDays(name: string, value: unknown, range: { min: number; max: number }, fallback: number): number {
  if (absent(value)) return fallback;
  // Context gives a string, the config file a number or a string.
  const text = typeof value === 'number' ? String(value) : value;
  if (typeof text !== 'string' || !/^(0|[1-9][0-9]*)$/.test(text)) {
    throw new Error(`${name} must be a whole number of days from ${range.min} to ${range.max}, got ${JSON.stringify(value)}.`);
  }
  const days = Number(text);
  if (days < range.min || days > range.max) {
    throw new Error(`${name} must be a whole number of days from ${range.min} to ${range.max}, got ${JSON.stringify(value)}.`);
  }
  return days;
}

function onOff(name: string, value: unknown, fallback: boolean): boolean {
  if (absent(value)) return fallback;
  if (value === 'on') return true;
  if (value === 'off') return false;
  throw new Error(`${name} must be 'on' or 'off', got ${JSON.stringify(value)}.`);
}

export function checkedDataSettings(raw: {
  auroraBackupRetentionDays?: unknown;
  redisSnapshotRetentionDays?: unknown;
  redisFailover?: unknown;
}): DataSettings {
  return {
    auroraBackupRetentionDays: wholeDays(
      'auroraBackupRetentionDays', raw.auroraBackupRetentionDays, AURORA_BACKUP_DAYS,
      DATA_SETTING_DEFAULTS.auroraBackupRetentionDays,
    ),
    redisSnapshotRetentionDays: wholeDays(
      'redisSnapshotRetentionDays', raw.redisSnapshotRetentionDays, REDIS_SNAPSHOT_DAYS,
      DATA_SETTING_DEFAULTS.redisSnapshotRetentionDays,
    ),
    redisFailover: onOff('redisFailover', raw.redisFailover, DATA_SETTING_DEFAULTS.redisFailover),
  };
}
