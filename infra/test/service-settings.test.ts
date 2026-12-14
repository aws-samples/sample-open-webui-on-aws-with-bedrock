// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The ECS service's two settings (lib/service-settings.ts), read from the
// templates of the REAL composition root (bin/app.ts): `serviceStopped`, a
// stop for one run, and `healthCheckGraceSeconds`, which the deployment
// gate's window follows. docs/UPGRADE_RUNBOOK.md, "A release that forbids
// mixed versions", is what they are for.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import {
  DEFAULT_HEALTH_CHECK_GRACE_SECONDS, checkedHealthCheckGraceSeconds, checkedServiceStopped, deploymentGateMinutes,
} from '../lib/service-settings';
import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, Synthesis, Template, resourcesOfType, synthesize } from './offline';

const TIMEOUT = 240_000;
const NO_METERING = ['-c', 'metering=off'];

function synthesized(extra: string[]): Synthesis {
  const s = synthesize([...OFFLINE_ARGS, ...NO_METERING, ...extra]);
  if (s.status !== 0) throw new Error(s.output);
  return s;
}

/** Synthesizes with a deploy.config.json of this content. Never throws. */
function withConfigFile(content: Record<string, unknown>, extra: string[] = []): Synthesis {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-service-test-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(content));
    return synthesize([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
      '-c', `deployConfig=${file}`, ...NO_METERING, ...extra]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/** What the settings decide, as the Compute template has it. */
function service(compute: Template) {
  const services = resourcesOfType(compute, 'AWS::ECS::Service');
  expect(services).toHaveLength(1);
  const targets = resourcesOfType(compute, 'AWS::ApplicationAutoScaling::ScalableTarget');
  const gates = resourcesOfType(compute, 'AWS::CloudWatch::Alarm')
    .map(({ resource }) => resource.Properties)
    .filter((alarm) => String(alarm.AlarmName).endsWith('-open-webui-no-healthy-hosts'));
  expect(gates).toHaveLength(1);
  return {
    desiredCount: services[0].resource.Properties.DesiredCount,
    grace: services[0].resource.Properties.HealthCheckGracePeriodSeconds,
    image: resourcesOfType(compute, 'AWS::ECS::TaskDefinition')[0].resource.Properties.ContainerDefinitions[0].Image,
    scaling: targets.map(({ resource }) => [resource.Properties.MinCapacity, resource.Properties.MaxCapacity]),
    gate: gates[0],
  };
}

describe('the settings', () => {
  test('serviceStopped: off when not given, on or off when said', () => {
    expect(checkedServiceStopped(undefined)).toBe(false);
    expect(checkedServiceStopped('')).toBe(false);
    expect(checkedServiceStopped('off')).toBe(false);
    expect(checkedServiceStopped('on')).toBe(true);
  });

  test.each(['true', 'yes', 'ON', '0', true, 0])('serviceStopped %p is refused, not read as off', (value) => {
    expect(() => checkedServiceStopped(value)).toThrow(/serviceStopped must be 'on' or 'off'/);
  });

  test('healthCheckGraceSeconds: 180 when not given, a whole number from 180 to 3600 when said', () => {
    expect(DEFAULT_HEALTH_CHECK_GRACE_SECONDS).toBe(180);
    expect(checkedHealthCheckGraceSeconds(undefined)).toBe(180);
    expect(checkedHealthCheckGraceSeconds('')).toBe(180);
    expect(checkedHealthCheckGraceSeconds('180')).toBe(180);
    expect(checkedHealthCheckGraceSeconds('900')).toBe(900);
    // The config file gives a number.
    expect(checkedHealthCheckGraceSeconds(3600)).toBe(3600);
  });

  test.each(['179', '3601', '7200', '0', '-300', '300.5', '5m', '0x100', '1e3', ' 300', 179, 300.5, true, ['300']])(
    'healthCheckGraceSeconds %p is refused',
    (value) => {
      expect(() => checkedHealthCheckGraceSeconds(value))
        .toThrow(/healthCheckGraceSeconds must be a whole number of seconds from 180 to 3600/);
    },
  );

  test('the gate waits the larger of 15 minutes and the grace in whole minutes plus 5', () => {
    // Up to ten minutes of grace the window is what it was.
    expect([180, 181, 300, 600].map(deploymentGateMinutes)).toEqual([15, 15, 15, 15]);
    // A part of a minute counts as a minute.
    expect([601, 660, 900, 1800, 3600].map(deploymentGateMinutes)).toEqual([16, 16, 20, 35, 65]);
  });
});

describe('the Compute template', () => {
  let byDefault: Synthesis;
  beforeAll(() => { byDefault = synthesized([]); }, TIMEOUT);

  test('with nothing given: one task, a scaling minimum of 1, 180 s of grace, the gate at 15 of 15', () => {
    const s = service(byDefault.templates['OpenWebUI-Compute']);
    expect(s.desiredCount).toBe(1);
    expect(s.scaling).toEqual([[1, 10]]);
    expect(s.grace).toBe(180);
    expect([s.gate.EvaluationPeriods, s.gate.DatapointsToAlarm, s.gate.Period]).toEqual([15, 15, 60]);
    expect(s.gate.AlarmDescription).toContain('for 15 consecutive minutes');
  });

  test('both settings said at their defaults give the same templates as saying nothing', () => {
    const said = synthesized(['-c', 'serviceStopped=off', '-c', 'healthCheckGraceSeconds=180']);
    expect(said.templates).toEqual(byDefault.templates);
  }, TIMEOUT);

  test('serviceStopped=on: no task and a scaling minimum of 0; nothing else of any stack changes', () => {
    const stopped = synthesized(['-c', 'serviceStopped=on']);
    const s = service(stopped.templates['OpenWebUI-Compute']);
    expect(s.desiredCount).toBe(0);
    expect(s.scaling).toEqual([[0, 10]]);
    // The stop is the whole difference: the same image, grace and gate.
    const running = service(byDefault.templates['OpenWebUI-Compute']);
    expect(s.image).toBe(running.image);
    expect(s.grace).toBe(180);
    expect(s.gate).toEqual(running.gate);
    // Put the two values back and the templates are the default's.
    const compute = JSON.parse(JSON.stringify(stopped.templates['OpenWebUI-Compute'])) as Template;
    resourcesOfType(compute, 'AWS::ECS::Service')[0].resource.Properties.DesiredCount = 1;
    resourcesOfType(compute, 'AWS::ApplicationAutoScaling::ScalableTarget')[0].resource.Properties.MinCapacity = 1;
    expect({ ...stopped.templates, 'OpenWebUI-Compute': compute }).toEqual(byDefault.templates);
  }, TIMEOUT);

  test.each([
    // dev does not scale: the count alone is the stop.
    ['dev', 'OpenWebUI-Dev-Compute', []],
    ['prod', 'OpenWebUI-Prod-Compute', [[0, 10]]],
  ])('serviceStopped=on in the environment %s: no task there either', (environment, stack, scaling) => {
    const s = service(synthesized(['-c', `environment=${environment}`, '-c', 'serviceStopped=on']).templates[stack]);
    expect(s.desiredCount).toBe(0);
    expect(s.scaling).toEqual(scaling);
  }, TIMEOUT);

  test('a long grace: the service has it, and the gate waits five minutes longer than it', () => {
    const s = service(synthesized(['-c', 'healthCheckGraceSeconds=1800']).templates['OpenWebUI-Compute']);
    expect(s.grace).toBe(1800);
    expect([s.gate.EvaluationPeriods, s.gate.DatapointsToAlarm, s.gate.Period]).toEqual([35, 35, 60]);
    expect(s.gate.AlarmDescription).toContain('for 35 consecutive minutes');
    expect(s.gate.TreatMissingData).toBe('notBreaching');
    // The grace does not stop or start anything.
    expect(s.desiredCount).toBe(1);
    expect(s.scaling).toEqual([[1, 10]]);
  }, TIMEOUT);

  test('the grace is read from the config file, under the environment\'s key for a named environment', () => {
    const plain = withConfigFile({ healthCheckGraceSeconds: 900 });
    expect(plain.status).toBe(0);
    expect(service(plain.templates['OpenWebUI-Compute']).grace).toBe(900);
    expect(service(plain.templates['OpenWebUI-Compute']).gate.EvaluationPeriods).toBe(20);

    const dev = withConfigFile({ devHealthCheckGraceSeconds: 1200, healthCheckGraceSeconds: 900 }, ['-c', 'environment=dev']);
    expect(dev.status).toBe(0);
    expect(service(dev.templates['OpenWebUI-Dev-Compute']).grace).toBe(1200);
    expect(service(dev.templates['OpenWebUI-Dev-Compute']).gate.EvaluationPeriods).toBe(25);

    // The plain key is the deployment without an environment's: dev does not take it.
    const other = withConfigFile({ healthCheckGraceSeconds: 900 }, ['-c', 'environment=dev']);
    expect(other.status).toBe(0);
    expect(service(other.templates['OpenWebUI-Dev-Compute']).grace).toBe(180);
    expect(service(other.templates['OpenWebUI-Dev-Compute']).gate.EvaluationPeriods).toBe(15);
  }, 3 * TIMEOUT);
});

describe('what synthesis refuses', () => {
  test('a serviceStopped that is neither on nor off', () => {
    const s = synthesize([...OFFLINE_ARGS, ...NO_METERING, '-c', 'serviceStopped=true']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain("serviceStopped must be 'on' or 'off', got \"true\"");
  }, TIMEOUT);

  // Kept in the file, the stop would hold for every later deploy.
  test.each(['serviceStopped', 'devServiceStopped', 'prodServiceStopped'])(
    '%s in the config file, whatever it says',
    (key) => {
      const s = withConfigFile({ [key]: 'off' });
      expect(s.status).not.toBe(0);
      expect(s.output).toContain(`${key} is in the deployment's config file`);
      expect(s.output).toContain('-c serviceStopped=on');
    },
    TIMEOUT,
  );

  // Passed over in silence, it would leave a running service that the operator takes for a stopped one.
  test('the stop under an environment\'s name: the one key is the stop everywhere', () => {
    const s = synthesize([...OFFLINE_ARGS, ...NO_METERING, '-c', 'environment=dev', '-c', 'devServiceStopped=on']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('devServiceStopped is not a setting');
    expect(s.output).toContain('-c serviceStopped=on');
  }, TIMEOUT);

  test('a grace under the default', () => {
    const s = synthesize([...OFFLINE_ARGS, ...NO_METERING, '-c', 'healthCheckGraceSeconds=60']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('healthCheckGraceSeconds must be a whole number of seconds from 180 to 3600, got "60"');
  }, TIMEOUT);
});
