// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * A synthesis leaves no copy of a function's package in the system's
 * temporary directory.
 *
 * Six functions are packaged from several places of the repository: the
 * Gateway stack's metering interceptor and model refresher, and the Metering
 * stack's debit, reconciler, pricing refresher and admin functions, each a
 * handler with the shared pricing package. Their stacks put each package
 * together in a directory of its own (lib/temporary-asset.ts). The model
 * refresher's holds its vendored packages, about 36 MB. CDK copies the
 * directory into the output directory; these tests hold that the directory
 * is gone after that, also when the synthesis stops, that the package CDK
 * copied is whole, and that nothing is written beside the handlers or into
 * the pricing package in the working tree.
 *
 * Every test runs with a temporary directory of its own, so what it finds
 * there was made by its own synthesis.
 */
import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as cxapi from 'aws-cdk-lib/cx-api';

import { TemporaryDirectoryCode } from '../lib/temporary-asset';
import { useConsolePlaceholder } from './console-placeholder';
import { INFRA_DIR, OFFLINE_ARGS, Template, resourcesOfType } from './offline';

const REPO = path.join(__dirname, '..', '..');
const PREFIXES = [
  'metering-interceptor-', 'model-refresher-',
  'metering-debit-', 'metering-reconciler-', 'metering-pricing-refresher-', 'metering-admin-',
];

let tmp: string;

// The synthesis of the real app is a child process and takes TMPDIR; the
// constructs built in this process ask `os.tmpdir()`, which jest's copy of
// the environment does not reach.
beforeEach(() => {
  tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-tmpdir-test-'));
  jest.spyOn(os, 'tmpdir').mockReturnValue(tmp);
});

afterEach(() => {
  jest.restoreAllMocks();
  fs.rmSync(tmp, { recursive: true, force: true });
});

/** Every file under `dir`, by its path from there, with its size. */
function listing(dir: string): string[] {
  return (fs.readdirSync(dir, { recursive: true, withFileTypes: true }) as fs.Dirent[])
    .filter((e) => e.isFile())
    .map((e) => {
      const file = path.join(e.parentPath, e.name);
      return `${path.relative(dir, file)} ${fs.statSync(file).size}`;
    })
    .sort();
}

describe('the real app, metering and the model refresher on', () => {
  useConsolePlaceholder();

  test('no package directory is left, the packages are whole, and the handlers\' directories are untouched', () => {
    const sources = [
      'gateway/metering-interceptor', 'gateway/refresher',
      'metering/debit', 'metering/reconciler', 'metering/pricing-refresher', 'metering/admin-api',
      'metering/pricing',
    ].map((d) => path.join(REPO, d));
    const before = sources.map(listing);
    const outDir = path.join(tmp, 'cdk.out');

    const r = spawnSync('npx', [
      'cdk', 'synth', '--quiet', '--output', outDir, ...OFFLINE_ARGS,
      '-c', 'metering=on', '-c', 'enableModelRefresh=true',
    ], { cwd: INFRA_DIR, encoding: 'utf-8', timeout: 180_000, env: { ...process.env, TMPDIR: tmp } });
    expect(`${r.status}: ${r.stderr}`).toMatch(/^0: /);

    // Each function is in its stack's template with the package CDK copied
    // for it, and the template names that copy as the CLI's synthesis does.
    const template = (stack: string): Template =>
      JSON.parse(fs.readFileSync(path.join(outDir, `${stack}.template.json`), 'utf-8'));
    const gateway = template('OpenWebUI-Gateway');
    const metering = template('OpenWebUI-Metering');
    const packaged = (id: RegExp, stack: Template = gateway): string[] => {
      const found = resourcesOfType(stack, 'AWS::Lambda::Function').filter((f) => id.test(f.id));
      expect(found).toHaveLength(1);
      const hash = (found[0].resource.Properties.Code.S3Key as string).replace(/\.zip$/, '');
      expect(found[0].resource.Metadata).toMatchObject({
        'aws:asset:path': `asset.${hash}`, 'aws:asset:property': 'Code',
      });
      return listing(path.join(outDir, `asset.${hash}`)).map((line) => line.split(' ')[0]);
    };
    const interceptor = packaged(/^MeteringInterceptor[0-9A-F]{8}$/);
    expect(interceptor).toEqual(expect.arrayContaining([
      'index.py', 'model-capabilities.json', 'served_caps.py', 'pricing/__init__.py',
    ]));
    const refresher = packaged(/^ModelRefresher[0-9A-F]{8}$/);
    expect(refresher).toEqual(expect.arrayContaining([
      ...before[1].map((line) => line.split(' ')[0]), 'model-capabilities.json', 'served_caps.py',
    ]));
    // The Metering stack's four: the handler and every module of the pricing
    // package, and nothing else but the pricing refresher's two added files,
    // each file with the content it has in the working tree.
    const pricing = fs.readdirSync(path.join(REPO, 'metering', 'pricing')).filter((n) => n.endsWith('.py'));
    expect(pricing).toContain('__init__.py');
    const withPricing = (handler: string): Record<string, string> => ({
      'index.py': `metering/${handler}/index.py`,
      ...Object.fromEntries(pricing.map((n) => [`pricing/${n}`, `metering/pricing/${n}`])),
    });
    for (const [id, sourceOf] of [
      [/^DebitFn[0-9A-F]{8}$/, withPricing('debit')],
      [/^ReconcilerFn[0-9A-F]{8}$/, withPricing('reconciler')],
      [/^AdminFn[0-9A-F]{8}$/, withPricing('admin-api')],
      [/^PricingRefresherFn[0-9A-F]{8}$/, {
        ...withPricing('pricing-refresher'),
        'model-capabilities.json': 'config/model-capabilities.json',
        'served_caps.py': 'gateway/served_caps.py',
      }],
    ] as [RegExp, Record<string, string>][]) {
      const files = packaged(id, metering);
      expect(files).toEqual(Object.keys(sourceOf).sort());
      const fn = resourcesOfType(metering, 'AWS::Lambda::Function').find((f) => id.test(f.id))!;
      const copy = path.join(outDir, fn.resource.Metadata!['aws:asset:path']);
      for (const file of files) {
        expect(`${file}: ${fs.readFileSync(path.join(copy, file), 'utf-8')}`)
          .toBe(`${file}: ${fs.readFileSync(path.join(REPO, sourceOf[file]), 'utf-8')}`);
      }
    }

    expect(fs.readdirSync(tmp).filter((name) => PREFIXES.some((p) => name.startsWith(p)))).toEqual([]);
    expect(sources.map(listing)).toEqual(before);
  }, 200_000);
});

describe('TemporaryDirectoryCode', () => {
  const left = (): string[] => fs.readdirSync(tmp).filter((name) => name.startsWith('package-'));

  function stackWith(code: lambda.Code, context: Record<string, unknown> = {}): cdk.Stack {
    const app = new cdk.App({ outdir: path.join(tmp, `cdk.out-${fs.readdirSync(tmp).length}`), context });
    const stack = new cdk.Stack(app, 'Stack');
    new lambda.Function(stack, 'Function', { runtime: lambda.Runtime.PYTHON_3_12, handler: 'index.handler', code });
    return stack;
  }
  const assetOf = (stack: cdk.Stack): { hash: string; files: string[] } => {
    const assembly = cdk.Stage.of(stack)!.synth();
    const template = assembly.getStackByName(stack.stackName).template as Template;
    const hash = (resourcesOfType(template, 'AWS::Lambda::Function')[0].resource.Properties.Code.S3Key as string)
      .replace(/\.zip$/, '');
    return { hash, files: listing(path.join(assembly.directory, `asset.${hash}`)) };
  };
  const fill = (dir: string): void => {
    fs.writeFileSync(path.join(dir, 'index.py'), 'def handler(event, context):\n    return 1\n');
    fs.mkdirSync(path.join(dir, 'pricing'));
    fs.writeFileSync(path.join(dir, 'pricing', 'rates.py'), 'RATES = {}\n');
  };

  test('the directory is gone once the function has its code, and the asset is the one Code.fromAsset makes of the same files', () => {
    let made = '';
    const stack = stackWith(new TemporaryDirectoryCode('package-', (dir) => { made = dir; fill(dir); }));
    expect(path.dirname(made)).toBe(tmp);
    expect(left()).toEqual([]);

    const kept = path.join(tmp, 'kept');
    fs.mkdirSync(kept);
    fill(kept);
    const plain = assetOf(stackWith(lambda.Code.fromAsset(kept)));
    expect(assetOf(stack)).toEqual(plain);
    expect(plain.files).toEqual(['index.py 42', 'pricing/rates.py 11']);
  });

  test('the directory is gone when writing the package fails', () => {
    expect(() => stackWith(new TemporaryDirectoryCode('package-', (dir) => {
      fill(dir);
      throw new Error('a file of the package is missing');
    }))).toThrow('a file of the package is missing');
    expect(left()).toEqual([]);
  });

  test('what stops CDK is what the synthesis reports, with nothing left', () => {
    // CDK finds no directory to read; removing it afterwards is no second error.
    expect(() => stackWith(new TemporaryDirectoryCode('package-', (dir) => fs.rmdirSync(dir))))
      .toThrow(/Cannot find asset at .*package-/);
    expect(left()).toEqual([]);
  });

  test('a second function with the same code gets the same asset, and the package is written once', () => {
    let filled = 0;
    const code = new TemporaryDirectoryCode('package-', (dir) => { filled += 1; fill(dir); });
    const stack = stackWith(code);
    new lambda.Function(stack, 'Second', { runtime: lambda.Runtime.PYTHON_3_12, handler: 'index.handler', code });
    expect(filled).toBe(1);
    expect(left()).toEqual([]);
    const template = cdk.Stage.of(stack)!.synth().getStackByName(stack.stackName).template as Template;
    const keys = resourcesOfType(template, 'AWS::Lambda::Function').map((f) => f.resource.Properties.Code.S3Key);
    expect(keys).toHaveLength(2);
    expect(keys[0]).toBe(keys[1]);
  });

  test('the template says where the copy is when the CLI asks for it, as with Code.fromAsset', () => {
    const context = { [cxapi.ASSET_RESOURCE_METADATA_ENABLED_CONTEXT]: true };
    const metadataOf = (stack: cdk.Stack): unknown => {
      const template = cdk.Stage.of(stack)!.synth().getStackByName(stack.stackName).template as Template;
      return resourcesOfType(template, 'AWS::Lambda::Function')[0].resource.Metadata;
    };
    const kept = path.join(tmp, 'kept');
    fs.mkdirSync(kept);
    fill(kept);
    const plain = metadataOf(stackWith(lambda.Code.fromAsset(kept), context)) as Record<string, unknown>;
    expect(plain['aws:asset:path']).toMatch(/^asset\.[0-9a-f]{64}$/);
    expect(metadataOf(stackWith(new TemporaryDirectoryCode('package-', fill), context))).toEqual(plain);
  });

  test('a code that no function has bound names no resource', () => {
    const stack = new cdk.Stack(new cdk.App({ outdir: path.join(tmp, 'cdk.out') }), 'Stack');
    const resource = new cdk.CfnResource(stack, 'Resource', { type: 'AWS::Lambda::Function' });
    expect(() => new TemporaryDirectoryCode('package-', fill).bindToResource(resource))
      .toThrow('bindToResource() must be called after bind()');
    expect(left()).toEqual([]);
  });

  test('with asset staging off the output names the directory, so it stays', () => {
    const stack = stackWith(
      new TemporaryDirectoryCode('package-', fill),
      { [cxapi.DISABLE_ASSET_STAGING_CONTEXT]: true },
    );
    expect(left()).toHaveLength(1);
    const dir = path.join(tmp, left()[0]);
    expect(listing(dir)).toEqual(['index.py 42', 'pricing/rates.py 11']);
    const assembly = cdk.Stage.of(stack)!.synth();
    const assets = JSON.parse(fs.readFileSync(path.join(assembly.directory, 'Stack.assets.json'), 'utf-8'));
    expect(Object.values(assets.files as Record<string, any>).map((f) => f.source.path)).toContain(dir);
  });
});
