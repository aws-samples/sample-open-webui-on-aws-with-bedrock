// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Image-selection contract tests. These run the REAL composition root
// (bin/app.ts) through `cdk synth` as a child process and assert on the
// emitted CloudFormation, so a broken context wire-up anywhere along
// deploy.sh -> -c openWebuiImage -> app.ts getConfig() -> ComputeStack prop
// fails loudly. There is no fallback image: the stack refuses to synthesize
// without a digest.

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { ADDRESS_ARGS, BASE_ARGS, INFRA_DIR, appEnvironment, resourcesOfType, synthesize } from './offline';

const ARGS = [...BASE_ARGS, ...ADDRESS_ARGS, '-c', 'metering=off'];
const DIGEST = `ghcr.io/open-webui/open-webui@sha256:${'9f'.repeat(32)}`;

describe('Open WebUI image selection', () => {
  test(
    'a digest in -c openWebuiImage lands verbatim in the task definition and AppImageUri output',
    () => {
      const s = synthesize([...ARGS, '-c', `openWebuiImage=${DIGEST}`]);
      expect(s.output).toContain('Successfully synthesized');
      const compute = s.templates['OpenWebUI-Compute'];
      const taskDefs = resourcesOfType(compute, 'AWS::ECS::TaskDefinition');
      expect(taskDefs).toHaveLength(1);
      expect(taskDefs[0].resource.Properties.ContainerDefinitions[0].Image).toBe(DIGEST);
      const appImageUriKey = Object.keys(compute.Outputs ?? {}).find((k) => k.startsWith('AppImageUri'));
      expect(compute.Outputs![appImageUriKey!].Value).toBe(DIGEST);
      expect(Object.keys(appEnvironment(compute))).toContain('WEBUI_URL');
    },
    240_000,
  );

  // There is no default image: a deployment that names none would otherwise
  // move to whatever the code pinned at the time, on any redeploy.
  test(
    'without an image, synth refuses and says how to give one',
    () => {
      const s = synthesize(ARGS);
      expect(s.status).not.toBe(0);
      expect(s.output).toContain('No Open WebUI image given');
      expect(s.output).toContain('-c openWebuiImage=');
    },
    240_000,
  );

  // A tag can move: two tasks of one service could run different versions.
  test.each([
    ['a release tag', 'ghcr.io/open-webui/open-webui:v0.11.0'],
    ['a floating tag', 'ghcr.io/open-webui/open-webui:latest'],
    ['a short digest', 'ghcr.io/open-webui/open-webui@sha256:9fcea9c6'],
  ])(
    '%s is refused: only a digest pins the image',
    (_what, image) => {
      const s = synthesize([...ARGS, '-c', `openWebuiImage=${image}`]);
      expect(s.status).not.toBe(0);
      // The refusal itself, not cdk's echo of the command line.
      expect(s.output).toContain(`openWebuiImage must be pinned by digest (name@sha256:<64 hex>), got "${image}"`);
    },
    240_000,
  );
});

// `cdk synth <one stack>` exits 0 when another stack carries an error, so the
// tests above cannot see a failed lookup in the network stack. This one runs
// the documented command over the whole app.
describe('npm run synth:offline', () => {
  test(
    'synthesizes every stack without credentials, whatever region the shell names',
    () => {
      const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-synth-test-'));
      try {
        execFileSync('npm', ['run', 'synth:offline', '--', '--output', outDir], {
          cwd: INFRA_DIR,
          env: {
            ...process.env,
            AWS_REGION: 'eu-west-1',
            AWS_DEFAULT_REGION: 'eu-west-1',
            CDK_DEFAULT_ACCOUNT: '',
            CDK_DEFAULT_REGION: '',
          },
          stdio: ['ignore', 'pipe', 'pipe'],
          timeout: 180_000,
        });
        for (const stack of ['Network', 'Data', 'Auth', 'Gateway', 'Compute']) {
          expect(fs.existsSync(path.join(outDir, `OpenWebUI-${stack}.template.json`))).toBe(true);
        }
        const manifest = JSON.parse(fs.readFileSync(path.join(outDir, 'manifest.json'), 'utf-8'));
        expect(manifest.missing ?? []).toEqual([]);
        const network = fs.readFileSync(path.join(outDir, 'OpenWebUI-Network.template.json'), 'utf-8');
        expect(network).toContain('pl-3b927c52');
        expect(network).toContain('us-east-1a');
        expect(network).not.toContain('eu-west-1');
        expect(network).not.toContain('dummy1a');
      } finally {
        fs.rmSync(outDir, { recursive: true, force: true });
      }
    },
    240_000,
  );
});
