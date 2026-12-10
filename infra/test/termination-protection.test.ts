// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// CloudFormation's termination protection on the stacks of one deployment,
// read from the assembly of the REAL composition root (bin/app.ts): the
// manifest is where `cdk deploy` reads it. It is a setting
// (lib/stack-settings.ts), off by default, and it holds for every stack of
// the deployment or for none.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { checkedTerminationProtection } from '../lib/stack-settings';
import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, OFFLINE_ARGS, synthesize } from './offline';
import { useConsolePlaceholder } from './console-placeholder';

const TIMEOUT = 240_000;
const BASE = ['OpenWebUI-Network', 'OpenWebUI-Data', 'OpenWebUI-Auth', 'OpenWebUI-Gateway', 'OpenWebUI-Compute'];

function protection(args: string[]): Record<string, boolean> {
  const s = synthesize(args);
  if (s.status !== 0) throw new Error(s.output);
  return s.terminationProtection;
}

/** Synthesizes with a deploy.config.json of this content. */
function withConfigFile(content: Record<string, unknown>, extra: string[]) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-protection-test-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(content));
    return synthesize([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
      '-c', `deployConfig=${file}`, '-c', 'metering=off', ...extra]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

describe('the setting', () => {
  test('off when not given, on or off when said', () => {
    expect(checkedTerminationProtection(undefined)).toBe(false);
    expect(checkedTerminationProtection('')).toBe(false);
    expect(checkedTerminationProtection('off')).toBe(false);
    expect(checkedTerminationProtection('on')).toBe(true);
  });

  test.each(['true', 'yes', 'ON', true, 1])('%p is refused, not read as off', (value) => {
    expect(() => checkedTerminationProtection(value)).toThrow(/terminationProtection must be 'on' or 'off'/);
  });
});

describe('the stacks of a deployment', () => {
  test('none is protected unless asked for; with it on the templates are the same', () => {
    const off = synthesize([...OFFLINE_ARGS, '-c', 'metering=off']);
    expect(off.status).toBe(0);
    expect(Object.keys(off.terminationProtection).sort()).toEqual([...BASE].sort());
    expect(Object.values(off.terminationProtection)).toEqual(BASE.map(() => false));

    // Only the stack setting differs: an existing deployment takes it with no resource changed.
    const on = synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', 'terminationProtection=on']);
    expect(on.status).toBe(0);
    expect(Object.values(on.terminationProtection)).toEqual(BASE.map(() => true));
    expect(on.templates).toEqual(off.templates);
  }, 2 * TIMEOUT);

  describe('with metering', () => {
    useConsolePlaceholder();

    test('-c terminationProtection=on protects every stack, the Metering stack too', () => {
      const p = protection([...OFFLINE_ARGS, '-c', 'metering=on', '-c', 'terminationProtection=on']);
      expect(Object.keys(p).sort()).toEqual([...BASE, 'OpenWebUI-Metering'].sort());
      expect(Object.values(p)).toEqual(Object.keys(p).map(() => true));
    }, TIMEOUT);
  });

  test('deploy.config.json sets it; context wins over the file', () => {
    const file = withConfigFile({ terminationProtection: 'on' }, []);
    expect(file.status).toBe(0);
    expect(Object.values(file.terminationProtection)).toEqual(BASE.map(() => true));

    const context = withConfigFile({ terminationProtection: 'on' }, ['-c', 'terminationProtection=off']);
    expect(context.status).toBe(0);
    expect(Object.values(context.terminationProtection)).toEqual(BASE.map(() => false));
  }, 2 * TIMEOUT);

  test('a named environment reads its own key in the file, not the default deployment\'s', () => {
    const plain = withConfigFile({ terminationProtection: 'on' }, ['-c', 'environment=dev']);
    expect(plain.status).toBe(0);
    expect(Object.keys(plain.terminationProtection)).toContain('OpenWebUI-Dev-Network');
    expect(Object.values(plain.terminationProtection)).toEqual(BASE.map(() => false));

    const scoped = withConfigFile({ devTerminationProtection: 'on' }, ['-c', 'environment=dev']);
    expect(scoped.status).toBe(0);
    expect(Object.values(scoped.terminationProtection)).toEqual(BASE.map(() => true));
  }, 2 * TIMEOUT);

  test('a value that is neither on nor off stops the synthesis and names the setting', () => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=off', '-c', 'terminationProtection=true']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain("terminationProtection must be 'on' or 'off', got \"true\"");
  }, TIMEOUT);
});
