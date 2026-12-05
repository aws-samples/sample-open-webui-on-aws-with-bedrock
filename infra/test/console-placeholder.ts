// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The metering stack needs the console build to exist (lib/metering-console.ts).
// A test that synthesizes with metering on and does not read the console's
// content stands in a placeholder when the build is absent, and takes away
// only what its run put there. Test files run one at a time (jest.config.js),
// so two of them never hold the placeholder at once.

import * as fs from 'fs';
import * as path from 'path';

const CONSOLE_DIST = path.join(__dirname, '..', '..', 'console', 'dist');
const CONSOLE_INDEX = path.join(CONSOLE_DIST, 'index.html');
const PLACEHOLDER = '<!doctype html><title>placeholder written by infra/test/console-placeholder.ts</title>\n';

/** Call inside a `describe`: registers the hooks that place and remove the placeholder. */
export function useConsolePlaceholder(): void {
  let madeIndex = false;
  beforeAll(() => {
    if (fs.existsSync(CONSOLE_INDEX)) {
      // A placeholder an interrupted run left behind is ours to remove.
      madeIndex = fs.readFileSync(CONSOLE_INDEX, 'utf-8') === PLACEHOLDER;
      return;
    }
    if (fs.existsSync(CONSOLE_DIST)) throw new Error(`${CONSOLE_DIST} exists without index.html`);
    fs.mkdirSync(CONSOLE_DIST);
    fs.writeFileSync(CONSOLE_INDEX, PLACEHOLDER);
    madeIndex = true;
  });
  afterAll(() => {
    if (madeIndex && fs.existsSync(CONSOLE_INDEX) && fs.readFileSync(CONSOLE_INDEX, 'utf-8') === PLACEHOLDER) {
      fs.rmSync(CONSOLE_INDEX);
      if (fs.readdirSync(CONSOLE_DIST).length === 0) fs.rmdirSync(CONSOLE_DIST);
    }
  });
}
