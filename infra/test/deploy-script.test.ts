// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * deploy.sh ends at `cdk deploy`.
 *
 * The script used to finish a deployment itself: it registered a task
 * definition, rewrote the app client and restarted the service, so a
 * deployment by CloudFormation alone was not a working one. These tests run
 * the real script against stand-ins for `aws`, `npx` and `npm` that record
 * every call, and hold it to what it is now: it prepares the input, runs
 * `cdk deploy`, and reads the stacks' outputs only from the file cdk wrote.
 */
import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

const REPO = path.join(__dirname, '..', '..');
const DIGEST = `ghcr.io/open-webui/open-webui@sha256:${'ab'.repeat(32)}`;
// Reserved example hosts stand for a distribution's name.
const HOST = 'distribution.example.net';
const OTHER_DIGEST = `ghcr.io/open-webui/open-webui@sha256:${'cd'.repeat(32)}`;
const CERTIFICATE = 'arn:aws:acm:us-east-1:111111111111:certificate/00000000-0000-0000-0000-000000000000';
// Stands for the resolver's answer to "the newest release" or to a tag.
const RESOLVER_STUB = `import sys\nprint("${OTHER_DIGEST}")\n`;

const STUBS: Record<string, string> = {
  aws: `#!/bin/bash
echo "aws $*" >> "$STUB_LOG"
case "$*" in
  *"sts get-caller-identity"*) echo 111111111111;;
  *"configure list-profiles"*) ;;
  *"cloudformation describe-stacks"*)
    case "\${STUB_COMPUTE:-missing}" in
      missing) echo "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id X does not exist" >&2; exit 254;;
      denied)  echo "An error occurred (AccessDenied) when calling the DescribeStacks operation" >&2; exit 254;;
      *)       echo "$STUB_COMPUTE";;
    esac;;
  *) echo "unexpected aws call: $*" >&2; exit 97;;
esac
`,
  npx: `#!/bin/bash
echo "npx $*" >> "$STUB_LOG"
[ "$1" = "--no-install" ] && shift
if [ "$1" = "cdk" ] && [ "$2" = "deploy" ]; then
  out=""; prev=""
  for a in "$@"; do [ "$prev" = "--outputs-file" ] && out="$a"; prev="$a"; done
  [ -n "$out" ] && printf '%s' "$STUB_OUTPUTS" > "$out"
  exit "\${STUB_DEPLOY_RC:-0}"
fi
[ "$2" = "--version" ] && echo "2.0.0 (build stub)"
exit 0
`,
  npm: '#!/bin/bash\necho "npm $*" >> "$STUB_LOG"\n',
  pip3: '#!/bin/bash\necho "pip3 $*" >> "$STUB_LOG"\n',
  // The script checks that pip exists; everything else goes to the real one.
  python3: `#!/bin/bash
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then echo "pip stub"; exit 0; fi
exec "$REAL_PYTHON3" "$@"
`,
};

interface Run { status: number | null; out: string; calls: string[]; config: Record<string, any>; dir: string }

function outputs(prefix: string, host = HOST): string {
  return JSON.stringify({
    [`${prefix}Compute`]: {
      DistributionDomainName: host, AppUrl: `https://${host}`, DistributionId: 'E0000000000000',
      ServiceName: 'service', AppImageUri: DIGEST,
    },
    [`${prefix}Auth`]: { CognitoDomain: 'example.auth.us-east-1.amazoncognito.com', AppCallbackUrl: `https://${host}/oauth/oidc/callback` },
  });
}

function run(opts: {
  args?: string[]; env?: string; config?: Record<string, any>; compute?: string; stubOutputs?: string;
  /** Exit status of the stand-in `cdk deploy`. */
  deployRc?: number;
  /** Replaces scripts/resolve-owui-image.py, which asks the network for a tag's digest. */
  resolver?: string;
  /** The config file's text as it is, instead of `config`. */
  rawConfig?: string;
}): Run {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-script-'));
  for (const d of ['bin', 'infra', 'scripts', 'config', 'gateway/provisioner/boto3']) {
    fs.mkdirSync(path.join(dir, d), { recursive: true });
  }
  fs.copyFileSync(path.join(REPO, 'deploy.sh'), path.join(dir, 'deploy.sh'));
  for (const f of ['scripts/deploy-settings.py', 'scripts/resolve-owui-image.py', 'config/app-settings.json']) {
    fs.copyFileSync(path.join(REPO, f), path.join(dir, f));
  }
  for (const [name, body] of Object.entries(STUBS)) {
    fs.writeFileSync(path.join(dir, 'bin', name), body, { mode: 0o755 });
  }
  if (opts.resolver) fs.writeFileSync(path.join(dir, 'scripts', 'resolve-owui-image.py'), opts.resolver);
  fs.writeFileSync(path.join(dir, '.env'), opts.env ?? '');
  if (opts.config || opts.rawConfig !== undefined) {
    fs.writeFileSync(path.join(dir, 'infra', 'deploy.config.json'), opts.rawConfig ?? JSON.stringify(opts.config));
  }
  const log = path.join(dir, 'calls.log');
  const realPython = spawnSync('bash', ['-c', 'command -v python3'], { encoding: 'utf-8' }).stdout.trim();
  const r = spawnSync('bash', [path.join(dir, 'deploy.sh'), '--yes', '--region', 'us-east-1', '--skip-bootstrap', ...(opts.args ?? [])], {
    encoding: 'utf-8',
    env: {
      PATH: `${path.join(dir, 'bin')}:${process.env.PATH}`,
      HOME: dir,
      USE_AMBIENT_CREDS: '1',
      STUB_LOG: log,
      STUB_COMPUTE: opts.compute ?? 'missing',
      STUB_OUTPUTS: opts.stubOutputs ?? outputs('OpenWebUI-'),
      STUB_DEPLOY_RC: String(opts.deployRc ?? 0),
      REAL_PYTHON3: realPython,
    },
  });
  const configPath = path.join(dir, 'infra', 'deploy.config.json');
  let config: Record<string, any> = {};
  try {
    config = JSON.parse(fs.readFileSync(configPath, 'utf-8'));
  } catch { /* absent, or the unparsable text a test wrote */ }
  return {
    status: r.status,
    out: `${r.stdout}\n${r.stderr}`,
    calls: fs.existsSync(log) ? fs.readFileSync(log, 'utf-8').split('\n').filter(Boolean) : [],
    config,
    dir,
  };
}

const deploys = (r: Run) => r.calls.filter((c) => c.startsWith('npx cdk deploy'));

describe('deploy.sh ends at cdk deploy', () => {
  const script = fs.readFileSync(path.join(REPO, 'deploy.sh'), 'utf-8');

  test('the script holds none of the calls that changed a deployment outside CloudFormation', () => {
    for (const call of [
      'register-task-definition', 'update-service', 'update-user-pool-client', 'describe-user-pool-client',
      'put-secret-value', 'get-secret-value', 'describe-task-definition', 'describe-services',
    ]) {
      expect(script).not.toContain(call);
    }
    // Stack and cluster names come from the prefix, never from a literal.
    expect(script).not.toMatch(/OpenWebUI-(Dev-|Prod-)?(Network|Data|Auth|Gateway|Metering|Compute)/);
    expect(script).not.toContain('open-webui-cluster');
  });

  test('an existing deployment: one cdk deploy with the address, the image and the settings, and no AWS call after it', () => {
    const r = run({
      env: 'WEBUI_NAME=Team Chat\nENABLE_SIGNUP=false\n',
      config: { openWebuiImage: DIGEST },
      compute: HOST,
    });
    expect(r.out).toContain('Deployment Complete');
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toContain(`-c appHost=${HOST}`);
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${DIGEST}`);
    expect(deploys(r)[0]).toContain('--all');
    expect(deploys(r)[0]).not.toContain('appHostPending');
    const last = r.calls.lastIndexOf(deploys(r)[0]);
    expect(r.calls.slice(last + 1).filter((c) => c.startsWith('aws '))).toEqual([]);
    expect(r.config).toMatchObject({
      openWebuiImage: DIGEST,
      appHost: HOST,
      appEnv: { WEBUI_NAME: 'Team Chat', ENABLE_SIGNUP: 'false' },
    });
    // The .env file is input only: the script no longer writes to it.
    expect(fs.readFileSync(path.join(r.dir, '.env'), 'utf-8')).toBe('WEBUI_NAME=Team Chat\nENABLE_SIGNUP=false\n');
  });

  test('a saved address needs no read of the stack at all', () => {
    const r = run({ config: { openWebuiImage: DIGEST, appHost: HOST } });
    expect(r.status).toBe(0);
    expect(r.calls.filter((c) => c.includes('describe-stacks'))).toEqual([]);
    expect(deploys(r)).toHaveLength(1);
  });

  test('a new deployment without a domain: two cdk deploys, the second with the address from the outputs file', () => {
    const r = run({ config: { openWebuiImage: DIGEST }, compute: 'missing' });
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(2);
    expect(deploys(r)[0]).toContain('-c appHostPending=true');
    expect(deploys(r)[0]).not.toContain('appHost=');
    expect(deploys(r)[1]).toContain(`-c appHost=${HOST}`);
    expect(deploys(r)[1]).not.toContain('appHostPending');
    const first = r.calls.indexOf(deploys(r)[0]);
    expect(r.calls.slice(first + 1).filter((c) => c.startsWith('aws '))).toEqual([]);
    expect(r.config.appHost).toBe(HOST);
  });

  test('a custom domain needs neither an address nor a second run', () => {
    const r = run({ config: { openWebuiImage: DIGEST, domainName: 'chat.example.com', certificateArn: CERTIFICATE } });
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).not.toMatch(/appHost/);
    expect(r.calls.filter((c) => c.includes('describe-stacks'))).toEqual([]);
  });

  test('the web ACL is off unless --waf or WAF=on asks for it, and every deploy says which', () => {
    const base = { config: { appHost: HOST, openWebuiImage: DIGEST } };
    const off = run(base);
    expect(off.status).toBe(0);
    expect(deploys(off)).toHaveLength(1);
    expect(deploys(off)[0]).toContain('-c waf=off');

    const flag = run({ ...base, args: ['--waf'] });
    expect(flag.status).toBe(0);
    expect(deploys(flag)[0]).toContain('-c waf=on');
    expect(deploys(flag)[0]).not.toContain('waf=off');
    // The redeploy command it prints keeps the web ACL.
    expect(flag.out).toMatch(/Redeploy.*--waf/);

    const env = run({ ...base, env: 'WAF=on\n' });
    expect(env.status).toBe(0);
    expect(deploys(env)[0]).toContain('-c waf=on');
    // A deploy input: not an application setting, and not reported as one left out.
    expect(env.config.appEnv ?? {}).not.toHaveProperty('WAF');
    expect(env.out).not.toMatch(/not passed to the application:.*WAF/);

    // The flag wins over the file.
    const both = run({ ...base, args: ['--waf'], env: 'WAF=off\n' });
    expect(both.status).toBe(0);
    expect(deploys(both)[0]).toContain('-c waf=on');

    const wrong = run({ ...base, env: 'WAF=yes\n' });
    expect(wrong.status).not.toBe(0);
    expect(wrong.out).toContain("WAF must be 'on' or 'off' (got 'yes')");
    expect(deploys(wrong)).toHaveLength(0);
  });

  test('--environment dev deploys the Dev stacks and keeps their address apart', () => {
    const r = run({
      args: ['--environment', 'dev'],
      env: 'WEBUI_NAME=Dev Chat\n',
      config: { devOpenWebuiImage: DIGEST },
      compute: HOST,
      stubOutputs: outputs('OpenWebUI-Dev-'),
    });
    expect(r.status).toBe(0);
    expect(r.calls.find((c) => c.includes('describe-stacks'))).toContain('--stack-name OpenWebUI-Dev-Compute');
    expect(deploys(r)[0]).toContain('-c environment=dev');
    expect(r.config).toEqual({ devOpenWebuiImage: DIGEST, devAppHost: HOST, devAppEnv: { WEBUI_NAME: 'Dev Chat' } });
  });

  test('a named environment takes nothing the default deployment saved: not its image, address or domain', () => {
    const saved = { openWebuiImage: DIGEST, appHost: 'other.example.net', domainName: 'chat.example.com', certificateArn: CERTIFICATE };
    // No image of its own: it stops instead of deploying the default deployment's.
    const none = run({ args: ['--environment', 'prod'], config: saved, compute: HOST });
    expect(none.status).not.toBe(0);
    expect(none.out).toContain('No Open WebUI image is chosen');
    expect(deploys(none)).toEqual([]);

    const r = run({
      args: ['--environment', 'prod', '--image', OTHER_DIGEST],
      config: saved,
      compute: HOST,
      stubOutputs: outputs('OpenWebUI-Prod-'),
    });
    expect(r.status).toBe(0);
    expect(r.calls.find((c) => c.includes('describe-stacks'))).toContain('--stack-name OpenWebUI-Prod-Compute');
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toContain('-c environment=prod');
    expect(deploys(r)[0]).toContain(`-c appHost=${HOST}`);
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);
    expect(r.config).toEqual({ ...saved, prodOpenWebuiImage: OTHER_DIGEST, prodAppHost: HOST, prodAppEnv: {} });
  });

  test('--environment takes dev or prod and nothing else', () => {
    const r = run({ args: ['--environment', 'staging'], config: { openWebuiImage: DIGEST, appHost: HOST } });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain("--environment must be 'dev' or 'prod'");
    expect(r.calls).toEqual([]);
  });

  test('.env cannot choose the stacks, the address or the newest image: those are flags only', () => {
    const r = run({
      env: 'ENVIRONMENT=dev\nAPP_HOST=other.example.net\nIMAGE_LATEST=true\n',
      config: { openWebuiImage: DIGEST, appHost: HOST },
    });
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).not.toContain('environment=');
    expect(deploys(r)[0]).toContain(`-c appHost=${HOST}`);
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${DIGEST}`);
  });

  test('--app-host gives the address and is kept', () => {
    const r = run({ args: ['--app-host', HOST], config: { openWebuiImage: DIGEST, appHost: 'other.example.net' } });
    expect(r.status).toBe(0);
    expect(deploys(r)[0]).toContain(`-c appHost=${HOST}`);
    expect(r.config.appHost).toBe(HOST);
    expect(r.calls.filter((c) => c.includes('describe-stacks'))).toEqual([]);
  });

  test.each(['https://distribution.example.net', 'distribution.example.net/path', 'Distribution.Example.net', 'a..example.net'])(
    '--app-host %s is refused: a lower-case host name only',
    (host) => {
      const r = run({ args: ['--app-host', host], config: { openWebuiImage: DIGEST } });
      expect(r.status).not.toBe(0);
      expect(r.out).toContain('lower-case host name');
      expect(deploys(r)).toEqual([]);
      expect(r.config.appHost).toBeUndefined();
    },
  );

  test('an error other than "the stack does not exist" stops before any deploy', () => {
    const r = run({ config: { openWebuiImage: DIGEST }, compute: 'denied' });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('--app-host');
    expect(deploys(r)).toEqual([]);
  });

  test('a saved address that is not the distribution\'s is reported from the outputs file', () => {
    const r = run({ config: { openWebuiImage: DIGEST, appHost: 'other.example.net' } });
    expect(r.status).toBe(0);
    expect(r.out).toContain(`--app-host ${HOST}`);
  });

  test('no image chosen and none pinned: stops, there is no default', () => {
    const r = run({ compute: HOST });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('--image-latest');
    expect(deploys(r)).toEqual([]);
  });

  test('an image the script cannot pin to a digest stops the deploy', () => {
    const r = run({ args: ['--image', 'registry.example.com/open-webui:v1'], compute: HOST });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('not pinned by digest');
    expect(deploys(r)).toEqual([]);
  });

  test('--image with a digest pins it and replaces the earlier pin', () => {
    const r = run({ args: ['--image', OTHER_DIGEST], config: { openWebuiImage: DIGEST, appHost: HOST } });
    expect(r.status).toBe(0);
    expect(r.out).toContain('Image changes');
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);
    expect(r.config.openWebuiImage).toBe(OTHER_DIGEST);
  });

  test('--image-latest pins what the resolver names, and the next plain deploy keeps it', () => {
    const r = run({ args: ['--image-latest'], config: { openWebuiImage: DIGEST, appHost: HOST }, resolver: RESOLVER_STUB });
    expect(r.status).toBe(0);
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);
    expect(r.config.openWebuiImage).toBe(OTHER_DIGEST);
    // A resolver that fails here shows that the plain deploy does not ask it.
    const next = run({ config: r.config, resolver: 'import sys\nsys.exit(1)\n' });
    expect(next.status).toBe(0);
    expect(deploys(next)[0]).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);
  });

  test('OPEN_WEBUI_IMAGE in .env is the image, over the saved pin', () => {
    const r = run({ env: `OPEN_WEBUI_IMAGE=${OTHER_DIGEST}\n`, config: { openWebuiImage: DIGEST, appHost: HOST } });
    expect(r.status).toBe(0);
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);
    expect(r.config.openWebuiImage).toBe(OTHER_DIGEST);
    // A deploy input, not an application setting.
    expect(r.config.appEnv).toEqual({});
  });

  test('--image and --image-latest exclude each other', () => {
    const r = run({ args: ['--image', OTHER_DIGEST, '--image-latest'], config: { openWebuiImage: DIGEST, appHost: HOST }, resolver: RESOLVER_STUB });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('exclude each other');
    expect(r.calls).toEqual([]);
  });

  // The .env line is read on every deploy: it would undo the flag's image on
  // the next run, on a database the newer image has migrated.
  test.each([['--image-latest'], ['--image', OTHER_DIGEST]])('%s beside an OPEN_WEBUI_IMAGE line in .env is refused', (...flags) => {
    const r = run({
      args: flags,
      env: `OPEN_WEBUI_IMAGE=${DIGEST}\n`,
      config: { openWebuiImage: DIGEST, appHost: HOST },
      resolver: RESOLVER_STUB,
    });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('sets OPEN_WEBUI_IMAGE');
    expect(r.calls).toEqual([]);
    expect(r.config.openWebuiImage).toBe(DIGEST);
  });

  test.each([
    ['a value the stack sets, set differently', 'OAUTH_ALLOWED_ROLES=admin\n', 'OAUTH_ALLOWED_ROLES'],
    ['a credential', 'OPENAI_API_KEYS=example-value\n', 'OPENAI_API_KEYS'],
    ['a URL that carries credentials', 'OPENAI_API_BASE_URLS=https://user:example@proxy.example.com/v1\n', 'OPENAI_API_BASE_URLS'],
  ])('.env holds %s: stops before any deploy and names the line', (_what, env, name) => {
    const r = run({ env, config: { openWebuiImage: DIGEST, appHost: HOST } });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('STOP');
    expect(r.out).toContain(name);
    expect(r.out).not.toContain('example-value');
    expect(deploys(r)).toEqual([]);
    expect(r.config.appEnv).toBeUndefined();
  });

  test('.env.example as shipped is accepted, and holds nothing the script would not apply', () => {
    const r = run({
      env: fs.readFileSync(path.join(REPO, '.env.example'), 'utf-8'),
      config: { openWebuiImage: DIGEST, appHost: HOST },
    });
    expect(r.status).toBe(0);
    expect(r.config.appEnv).toEqual({ WEBUI_NAME: 'Open WebUI' });
    expect(r.out).not.toContain('not used');
    expect(r.out).not.toContain('not passed to the application');
  });

  test('a setting removed from .env leaves the saved settings too', () => {
    const r = run({
      env: 'WEBUI_NAME=Team Chat\n',
      config: { openWebuiImage: DIGEST, appHost: HOST, appEnv: { WEBUI_NAME: 'Old', ENABLE_SIGNUP: 'false' } },
    });
    expect(r.status).toBe(0);
    expect(r.config.appEnv).toEqual({ WEBUI_NAME: 'Team Chat' });
  });

  test.each(['--env-only', '--skip-cdk'])('%s is refused and says what replaces it', (flag) => {
    const r = run({ args: [flag], config: { openWebuiImage: DIGEST, appHost: HOST } });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('was removed');
    expect(r.calls).toEqual([]);
  });

  test('a failed first deploy stops: no second run, no summary, no address saved', () => {
    const r = run({ config: { openWebuiImage: DIGEST }, compute: 'missing', deployRc: 1 });
    expect(r.status).not.toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(r.out).not.toContain('Deployment Complete');
    expect(r.config.appHost).toBeUndefined();
    const first = r.calls.indexOf(deploys(r)[0]);
    expect(r.calls.slice(first + 1)).toEqual([]);
  });

  test('a first deploy that wrote no outputs stops and says how to finish', () => {
    const r = run({ config: { openWebuiImage: DIGEST }, compute: 'missing', stubOutputs: '' });
    expect(r.status).not.toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(r.out).toContain('--app-host');
    expect(r.out).not.toContain('Deployment Complete');
  });

  test('a failed deploy of an existing deployment stops without a summary', () => {
    const r = run({ config: { openWebuiImage: DIGEST, appHost: HOST }, deployRc: 1 });
    expect(r.status).not.toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(r.out).not.toContain('Deployment Complete');
  });

  test('--env-file naming a file that is not there stops: the saved settings are not emptied', () => {
    const saved = { openWebuiImage: DIGEST, appHost: HOST, appEnv: { WEBUI_NAME: 'Team Chat' } };
    const r = run({ args: ['--env-file', '/nonexistent/settings.env'], config: saved });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('no such file');
    expect(r.calls).toEqual([]);
    expect(r.config).toEqual(saved);
  });

  test.each([['text that is not JSON', '{"openWebuiImage": '], ['JSON that is not an object', '[1, 2]']])(
    'a config file holding %s stops the deploy and is left as it is',
    (_what, rawConfig) => {
      const r = run({ rawConfig });
      expect(r.status).not.toBe(0);
      expect(r.out).toContain('is not a JSON object');
      expect(r.calls).toEqual([]);
      expect(fs.readFileSync(path.join(r.dir, 'infra', 'deploy.config.json'), 'utf-8')).toBe(rawConfig);
    },
  );
});

describe('scripts/deploy-settings.py: which .env lines the task carries', () => {
  const script = path.join(REPO, 'scripts', 'deploy-settings.py');
  function settings(env: string | null): { status: number | null; stdout: string; stderr: string } {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-settings-'));
    const file = path.join(dir, 'settings.env');
    if (env !== null) fs.writeFileSync(file, env);
    const r = spawnSync('python3', [script, '--env-file', file], { encoding: 'utf-8' });
    return { status: r.status, stdout: r.stdout.trim(), stderr: r.stderr };
  }

  test('operator settings pass, one pair of quotes removed; comments, blank values and deploy inputs do not', () => {
    const r = settings([
      '# a comment', '', 'WEBUI_NAME="Team Chat"', "DEFAULT_MODELS='a,b'", 'ENABLE_SIGNUP=', 'not a setting line',
      'FARGATE_CPU=2048', `OPEN_WEBUI_IMAGE=${DIGEST}`, 'AWS_REGION=us-east-1',
    ].join('\n'));
    expect(r.status).toBe(0);
    expect(JSON.parse(r.stdout)).toEqual({ WEBUI_NAME: 'Team Chat', DEFAULT_MODELS: 'a,b' });
    expect(r.stderr).toBe('');
  });

  test('a name the stacks derive, or one nobody knows, is said and not passed; neither stops', () => {
    const r = settings('WEBUI_URL=https://other.example.com\nSOME_OTHER_NAME=1\nWEBUI_NAME=A\n');
    expect(r.status).toBe(0);
    expect(JSON.parse(r.stdout)).toEqual({ WEBUI_NAME: 'A' });
    expect(r.stderr).toMatch(/not used: WEBUI_URL/);
    expect(r.stderr).toMatch(/not passed to the application: SOME_OTHER_NAME/);
  });

  test('a value the stack sets passes when it is the same and stops when it differs', () => {
    const fixed = JSON.parse(fs.readFileSync(path.join(REPO, 'config', 'app-settings.json'), 'utf-8')).setByStack as Record<string, string>;
    const [name, value] = Object.entries(fixed)[0];
    expect(settings(`${name}=${value}\n`)).toMatchObject({ status: 0, stdout: '{}' });
    const differs = settings(`${name}=${value}-changed\n`);
    expect(differs.status).toBe(2);
    expect(differs.stdout).toBe('');
    expect(differs.stderr).toContain(`STOP ${name}`);
  });

  test('sign-in cannot be switched off: WEBUI_AUTH is the stack\'s, and another value stops', () => {
    // Off, the application signs every visitor in as an administrator.
    for (const value of ['False', 'false', '0']) {
      const r = settings(`WEBUI_NAME=A\nWEBUI_AUTH=${value}\n`);
      expect(r.status).toBe(2);
      expect(r.stdout).toBe('');
      expect(r.stderr).toContain('STOP WEBUI_AUTH');
    }
    expect(settings('WEBUI_NAME=A\nWEBUI_AUTH=true\n')).toMatchObject({ status: 0, stdout: '{"WEBUI_NAME": "A"}' });
  });

  test.each([
    ['a credential by its name', 'SOME_SERVICE_TOKEN=example-value'],
    ['a task secret', 'WEBUI_SECRET_KEY=example-value'],
    ['user and password in a URL', 'OPENAI_API_BASE_URLS=https://user:example-value@proxy.example.com/v1'],
    ['a key in a URL query', 'OPENAI_API_BASE_URLS=https://proxy.example.com/v1?api_key=example-value'],
  ])('%s stops, prints no settings and not the value', (_what, line) => {
    const r = settings(`WEBUI_NAME=A\n${line}\n`);
    expect(r.status).toBe(2);
    expect(r.stdout).toBe('');
    expect(r.stderr).toContain(`STOP ${line.split('=')[0]}`);
    expect(r.stderr).not.toContain('example-value');
  });

  test('no file at all is no settings', () => {
    expect(settings(null)).toMatchObject({ status: 0, stdout: '{}' });
  });
});
