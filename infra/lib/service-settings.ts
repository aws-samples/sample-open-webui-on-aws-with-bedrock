// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * Two settings of the ECS service, checked here before any stack is made: a
 * value that is not what the setting takes stops the synthesis and names the
 * setting. docs/UPGRADE_RUNBOOK.md, "A release that forbids mixed versions",
 * is what they are for.
 */
import { absent } from './data-settings';

/** The grace the service has when nothing is given, in seconds. */
export const DEFAULT_HEALTH_CHECK_GRACE_SECONDS = 180;
/**
 * Not under the default: a task took between 134 and 182 seconds from RUNNING
 * to a healthy target with no migration to speak of. Not over an hour: the
 * deployment gate's window follows the grace (65 minutes at the maximum), and
 * the grace and the window together have to end well inside the time
 * CloudFormation waits for a service to settle. A migration that takes longer
 * wants another plan.
 */
const GRACE_SECONDS = { min: DEFAULT_HEALTH_CHECK_GRACE_SECONDS, max: 3600 };

/** The deployment gate's window when the grace is the default, in minutes. */
const GATE_MINUTES_AT_LEAST = 15;
/** What the gate's window keeps beyond the grace, in minutes. */
const GATE_MINUTES_PAST_GRACE = 5;

/**
 * `serviceStopped`: `on` or `off`, off when not given. `on` deploys the
 * service with no task: desired count 0 and, where the service scales, a
 * minimum of 0. The scalable target takes the service's name, so
 * CloudFormation updates the service first and the minimum after it has
 * settled; between the two the count is below the minimum, and a scale-out
 * alarm (not a scale-in one) puts it back to the old minimum. The runbook
 * reads the count after the deploy for that reason
 * (docs/UPGRADE_RUNBOOK.md). It is a statement about one run (`-c serviceStopped=on`;
 * deploy.sh `--stopped`): the next deploy that does not say it starts the
 * service again. That deploy changes no image: a new image is deployed while
 * the service is stopped, in a run that says `on` again (the runbook's
 * order; deploy.sh refuses the other one). bin/app.ts refuses it from deploy.config.json for that
 * reason, and under an environment's name (`devServiceStopped`): the one key
 * is the stop in every environment. A value such as `true` is refused and
 * not read as off.
 */
export function checkedServiceStopped(value: unknown): boolean {
  if (absent(value)) return false;
  if (value !== 'on' && value !== 'off') {
    throw new Error(`serviceStopped must be 'on' or 'off', got ${JSON.stringify(value)}.`);
  }
  return value === 'on';
}

/**
 * `healthCheckGraceSeconds`: how long after a task starts the service leaves
 * it alone whatever the load balancer's health checks say. Open WebUI runs
 * its database migrations before it answers `/health`, so a migration longer
 * than the grace is a task stopped in the middle of it.
 */
export function checkedHealthCheckGraceSeconds(value: unknown): number {
  if (absent(value)) return DEFAULT_HEALTH_CHECK_GRACE_SECONDS;
  const refuse = () => new Error(
    `healthCheckGraceSeconds must be a whole number of seconds from ${GRACE_SECONDS.min} to ${GRACE_SECONDS.max}, `
    + `got ${JSON.stringify(value)}.`,
  );
  // Context gives a string, the config file a number or a string.
  const text = typeof value === 'number' ? String(value) : value;
  if (typeof text !== 'string' || !/^[1-9][0-9]*$/.test(text)) throw refuse();
  const seconds = Number(text);
  if (seconds < GRACE_SECONDS.min || seconds > GRACE_SECONDS.max) throw refuse();
  return seconds;
}

/**
 * The consecutive one-minute periods without a healthy target after which
 * the deployment gate rolls a deployment back. A registered target that does
 * not answer yet publishes 0 for every minute of a migration, so the window
 * is never shorter than the grace and five minutes: 15 at the default grace,
 * as before the grace was a setting.
 */
export function deploymentGateMinutes(healthCheckGraceSeconds: number): number {
  return Math.max(GATE_MINUTES_AT_LEAST, Math.ceil(healthCheckGraceSeconds / 60) + GATE_MINUTES_PAST_GRACE);
}
