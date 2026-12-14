// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * Credential-free synthesis for the tests, the same way as
 * `npm run synth:offline`: the placeholder account whose availability zones
 * cdk.json answers, us-east-1 and its CloudFront origin-facing prefix list id,
 * with lookups off so that no AWS call can be made.
 *
 * The app has no default for the image or for the application's address
 * (bin/app.ts, lib/compute-stack.ts), so a synthesis names both. These are
 * placeholders: a digest of zeros and a reserved example host.
 */
import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

export const INFRA_DIR = path.join(__dirname, '..');

export const PLACEHOLDER_IMAGE = `ghcr.io/open-webui/open-webui@sha256:${'0'.repeat(64)}`;
export const PLACEHOLDER_HOST = 'app.example.com';

export const CREDENTIAL_FREE_ARGS = [
  '--no-lookups',
  '-c', 'account=111111111111',
  '-c', 'region=us-east-1',
  '-c', 'cloudfrontPrefixListId=pl-3b927c52',
];
// A developer's own infra/deploy.config.json (deploy.sh keeps the image, the
// address and the settings there) is not read: the tests name a file that
// does not exist, which bin/app.ts takes as an empty config.
export const NO_CONFIG_ARGS = ['-c', 'deployConfig=test/no-such.deploy.config.json'];
export const BASE_ARGS = [...CREDENTIAL_FREE_ARGS, ...NO_CONFIG_ARGS];
export const IMAGE_ARGS = ['-c', `openWebuiImage=${PLACEHOLDER_IMAGE}`];
export const ADDRESS_ARGS = ['-c', `appHost=${PLACEHOLDER_HOST}`];
export const OFFLINE_ARGS = [...BASE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS];

export type Resource = { Type: string; Properties: Record<string, any>; [key: string]: any };
export type Template = {
  Resources: Record<string, Resource>;
  Outputs?: Record<string, { Value: any; Export?: { Name: any } }>;
};

export interface Synthesis {
  /** Exit status of `cdk synth`. */
  status: number | null;
  /** What cdk printed, both streams. */
  output: string;
  /** Templates by stack name; empty when the synthesis failed. */
  templates: Record<string, Template>;
  /** Warning annotations, as `<construct path>: <text>`. */
  warnings: string[];
  /** Termination protection by stack name, as the assembly's manifest gives it to `cdk deploy`. */
  terminationProtection: Record<string, boolean>;
}

/**
 * `cdk synth` over the whole app with exactly these arguments. Never throws.
 * `without` names environment variables the synthesis runs without.
 */
export function synthesize(args: string[], without: string[] = []): Synthesis {
  const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-synth-test-'));
  try {
    const r = spawnSync('npx', ['cdk', 'synth', '--quiet', '--output', outDir, ...args], {
      cwd: INFRA_DIR,
      encoding: 'utf-8',
      timeout: 180_000,
      env: Object.fromEntries(Object.entries(process.env).filter(([name]) => !without.includes(name))),
    });
    const templates: Record<string, Template> = {};
    const warnings: string[] = [];
    const terminationProtection: Record<string, boolean> = {};
    if (r.status === 0) {
      for (const file of fs.readdirSync(outDir).filter((f) => f.endsWith('.template.json'))) {
        templates[file.replace('.template.json', '')] = JSON.parse(fs.readFileSync(path.join(outDir, file), 'utf-8'));
      }
      const manifest = JSON.parse(fs.readFileSync(path.join(outDir, 'manifest.json'), 'utf-8'));
      for (const [id, artifact] of Object.entries(manifest.artifacts as Record<string, any>)) {
        if (artifact.type === 'aws:cloudformation:stack') {
          // The manifest names the stack only where its name is not the artifact's id.
          terminationProtection[artifact.properties.stackName ?? id] = artifact.properties.terminationProtection === true;
        }
        // Annotations are in the manifest, or in the file the manifest names.
        const metadata = artifact.additionalMetadataFile
          ? JSON.parse(fs.readFileSync(path.join(outDir, artifact.additionalMetadataFile), 'utf-8'))
          : {};
        for (const [constructPath, entries] of Object.entries({ ...metadata, ...(artifact.metadata ?? {}) } as Record<string, any[]>)) {
          for (const entry of entries) {
            if (entry.type === 'aws:cdk:warning') warnings.push(`${constructPath}: ${entry.data}`);
          }
        }
      }
    }
    return { status: r.status, output: `${r.stdout}\n${r.stderr}`, templates, warnings, terminationProtection };
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }
}

export function resourcesOfType(template: Template, type: string): Array<{ id: string; resource: Resource }> {
  return Object.entries(template.Resources)
    .filter(([, r]) => r.Type === type)
    .map(([id, resource]) => ({ id, resource }));
}

/** The application container's environment, by name. */
export function appEnvironment(compute: Template): Record<string, any> {
  const taskDefs = resourcesOfType(compute, 'AWS::ECS::TaskDefinition');
  if (taskDefs.length !== 1) throw new Error(`expected one task definition, found ${taskDefs.length}`);
  const containers = taskDefs[0].resource.Properties.ContainerDefinitions as any[];
  if (containers.length !== 1) throw new Error(`expected one container, found ${containers.length}`);
  return Object.fromEntries((containers[0].Environment as any[]).map((e) => [e.Name, e.Value]));
}
