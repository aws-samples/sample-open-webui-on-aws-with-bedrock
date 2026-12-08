// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The Gateway stack refuses to package gateway/provisioner and
// gateway/refresher until scripts/vendor-gateway-packages.sh has installed
// their lock files (lib/vendored-packages.ts). The tests synthesize the real
// app and read templates, not the functions' packages, and must not need pip
// or the package index: for the length of a test run, a directory with no
// record gets one that matches its lock file and names one placeholder file.
// A directory with a record of its own is left as it is, whether it matches
// or not: after a lock file changed, the tests refuse as a synthesis does,
// until the command has run again.
//
// The placeholder counts only inside the run: the stack accepts it only with
// the variable the run sets, and the command installs over it. So one that a
// killed run left behind cannot be deployed; the next run removes it.

import { createHash } from 'crypto';
import * as fs from 'fs';
import * as path from 'path';

import { TEST_PLACEHOLDER, TEST_PLACEHOLDER_ENV, VENDOR_WHEELS } from '../lib/vendored-packages';

const REPO = path.join(__dirname, '..', '..');
export const VENDORED_DIRS = ['provisioner', 'refresher'].map((d) => path.join(REPO, 'gateway', d));

/** The first line of a directory's record: its lock file's SHA-256 and the wheels asked for. */
export function recordKey(dir: string): string {
  return `${createHash('sha256').update(fs.readFileSync(path.join(dir, 'requirements.txt'))).digest('hex')} ${VENDOR_WHEELS}`;
}

function isPlaceholder(dir: string): boolean {
  const record = path.join(dir, '.vendored');
  return fs.existsSync(record) && fs.readFileSync(record, 'utf-8').split('\n')[1] === TEST_PLACEHOLDER;
}

export function removePlaceholders(dirs: string[] = VENDORED_DIRS): void {
  for (const dir of dirs) {
    if (isPlaceholder(dir)) fs.rmSync(path.join(dir, '.vendored'));
    fs.rmSync(path.join(dir, TEST_PLACEHOLDER), { force: true });
  }
}

export function placePlaceholders(dirs: string[] = VENDORED_DIRS): void {
  process.env[TEST_PLACEHOLDER_ENV] = '1';
  removePlaceholders(dirs);
  for (const dir of dirs) {
    if (fs.existsSync(path.join(dir, '.vendored'))) continue;
    fs.writeFileSync(path.join(dir, TEST_PLACEHOLDER), 'Stands for the vendored packages during a test run.\n');
    fs.writeFileSync(path.join(dir, '.vendored'), `${recordKey(dir)}\n${TEST_PLACEHOLDER}\n`);
  }
}
