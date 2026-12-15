// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The one setting `servedCheck` (CDK context or deploy.config.json,
 * bin/app.ts), checked here before any stack is made: whether the Gateway
 * stack runs the served check (gateway/served-check/index.py), a scheduled
 * request on each lane of the gateway, sent as a user of the check's own.
 *
 *  - not given, or `off`: nothing is made and no model is called.
 *  - `on`: the Gateway stack makes the check's function, its hourly
 *    schedule, its app client, its group, its password and its two alarms,
 *    and the gateway admits the check's client. The lanes and their models
 *    are `servedCanaryLanes` (lib/served-canary-settings.ts), the setting the
 *    metering module's served canary reads.
 *
 * The check does not need the metering module: it is what asks, on a
 * deployment without it, whether an admitted request is answered by a model.
 * With metering on it runs beside the module's served canary. The module
 * admits its user like any other without a cost-center group, but nothing
 * settles its requests (the check sends no usage event): the sweeper refunds
 * each estimate, and the calls are in no ledger row.
 */
import { absent } from './data-settings';

/**
 * The group the check's user passes the gateway's group check through
 * (lib/gateway-stack.ts makes it). Its own, in the check's list only: not a
 * role of the application and not a cost-center group.
 */
export const SERVED_CHECK_GROUP = 'served-check';

/** The check's user, in the pool's own directory. The function makes it at its first run. */
export const SERVED_CHECK_USERNAME = 'served-check@example.invalid';

/** Where the check reports each run: one of the two metrics, no dimension. */
export const SERVED_CHECK_NAMESPACE = 'OpenWebUI/ServedCheck';
export const SERVED_CHECK_METRICS = { ok: 'ServedCheckOK', failure: 'ServedCheckFailure' } as const;

/** Minutes between two runs. The alarms' periods are this (lib/gateway-stack.ts). */
export const SERVED_CHECK_RATE_MINUTES = 60;

export function checkedServedCheck(raw: unknown): boolean {
  if (absent(raw) || raw === 'off') return false;
  if (raw === 'on') return true;
  throw new Error(`servedCheck must be 'on' or 'off', got ${JSON.stringify(raw)}.`);
}
