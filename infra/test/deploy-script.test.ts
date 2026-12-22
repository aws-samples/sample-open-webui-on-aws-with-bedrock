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
 *
 * One group runs the CDK CLI of infra/node_modules and the application
 * itself in place of the `npx` stand-in, up to `cdk deploy` and with no
 * credentials: what the CLI does with an application is not the stand-in's
 * to say (`realCdk`).
 */
import { spawn, spawnSync } from 'child_process';
import { createHash } from 'crypto';
import * as fs from 'fs';
import * as http from 'http';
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
  # The real CLI prints lines of the form: export AWS_ACCESS_KEY_ID=value (no quotes).
  *"configure export-credentials"*) printf '%s' "$STUB_CREDS";;
  *"ssm get-parameter"*)
    case "\${STUB_BOOTSTRAP:-missing}" in
      missing) echo "An error occurred (ParameterNotFound) when calling the GetParameter operation" >&2; exit 254;;
      denied)  echo "An error occurred (AccessDeniedException) when calling the GetParameter operation" >&2; exit 254;;
      *)       echo "$STUB_BOOTSTRAP";;
    esac;;
  # The image the Compute stack has: read only when its template has the service stopped.
  *"cloudformation describe-stacks"*AppImageUri*)
    [ "\${STUB_DEPLOYED_IMAGE:-}" = denied ] && { echo "An error occurred (AccessDenied) when calling the DescribeStacks operation" >&2; exit 254; }
    echo "\${STUB_DEPLOYED_IMAGE:-None}";;
  *"cloudformation describe-stacks"*)
    case "\${STUB_COMPUTE:-missing}" in
      missing) echo "An error occurred (ValidationError) when calling the DescribeStacks operation: Stack with id X does not exist" >&2; exit 254;;
      denied)  echo "An error occurred (AccessDenied) when calling the DescribeStacks operation" >&2; exit 254;;
      *)       echo "$STUB_COMPUTE";;
    esac;;
  # The DesiredCount of the service in the Compute stack's template, as --output text gives it.
  *"cloudformation get-template"*)
    # 'denied' is this read's own (STUB_SERVICE_COUNT): a denied describe-stacks is the address read's test.
    [ "\${STUB_SERVICE_COUNT:-1}" = denied ] && { echo "An error occurred (AccessDenied) when calling the GetTemplate operation" >&2; exit 254; }
    case "\${STUB_COMPUTE:-missing}" in
      missing) echo "An error occurred (ValidationError) when calling the GetTemplate operation: Stack with id X does not exist" >&2; exit 254;;
      *)       echo "\${STUB_SERVICE_COUNT:-1}";;
    esac;;
  # The Region's VPC Block Public Access: the mode and whether exclusions may be made, as --output text gives them.
  *"ec2 describe-vpc-block-public-access-options"*)
    case "\${STUB_VPC_BPA:-off}" in
      denied)  echo "An error occurred (UnauthorizedOperation) when calling the DescribeVpcBlockPublicAccessOptions operation" >&2; exit 254;;
      unknown) echo "aws: error: argument operation: Invalid choice, valid choices are:" >&2; exit 252;;
      *)       printf '%s\t%s\n' "\${STUB_VPC_BPA:-off}" "\${STUB_VPC_BPA_EXCLUSIONS:-allowed}";;
    esac;;
  # The network stack's VPC ("None": no such stack), its private subnets (one line, as --output text
  # gives a list) and the Region's allow-bidirectional exclusions (a line each: id, ARN, State).
  *"ec2 describe-vpcs"*)
    [ "\${STUB_VPC:-None}" = denied ] && { echo "An error occurred (UnauthorizedOperation) when calling the DescribeVpcs operation" >&2; exit 254; }
    echo "\${STUB_VPC:-None}";;
  *"ec2 describe-vpc-block-public-access-exclusions"*)
    [ "\${STUB_EXCLUSIONS:-}" = denied ] && { echo "An error occurred (UnauthorizedOperation) when calling the DescribeVpcBlockPublicAccessExclusions operation" >&2; exit 254; }
    [ -n "\${STUB_EXCLUSIONS:-}" ] && echo "$STUB_EXCLUSIONS"
    exit 0;;
  *"ec2 describe-subnets"*)
    [ "\${STUB_SUBNETS:-}" = denied ] && { echo "An error occurred (UnauthorizedOperation) when calling the DescribeSubnets operation" >&2; exit 254; }
    [ -n "\${STUB_SUBNETS:-}" ] && echo "$STUB_SUBNETS"
    exit 0;;
  *) echo "unexpected aws call: $*" >&2; exit 97;;
esac
`,
  npx: `#!/bin/bash
echo "npx $*" >> "$STUB_LOG"
all=("$@")
[ "$1" = "--no-install" ] && shift
if [ "$1" = "cdk" ] && [ "$2" = "deploy" ]; then
  out=""; prev=""
  for a in "$@"; do [ "$prev" = "--outputs-file" ] && out="$a"; prev="$a"; done
  [ -n "$out" ] && printf '%s' "$STUB_OUTPUTS" > "$out"
  env | grep '^AWS_' > "$STUB_LOG.env"
  exit "\${STUB_DEPLOY_RC:-0}"
fi
# A run with the CLI of infra/node_modules (realCdk): every other call is the real npx's.
[ -n "$STUB_REAL_NPX" ] && exec "$STUB_REAL_NPX" "\${all[@]}"
# The pinned CLI's bootstrap template, as far as the script reads it: the
# version sits under the resource CdkBootstrapVersion, after another Value.
if [ "$1" = "cdk" ] && [ "$2" = "bootstrap" ] && [ "$3" = "--show-template" ]; then
  [ "\${STUB_CLI_BOOTSTRAP:-34}" = none ] && exit 1
  [ "$STUB_CLI_BOOTSTRAP" = real ] && exec cat "$STUB_REAL_TEMPLATE"
  printf 'Resources:\n  Other:\n    Properties:\n      Value: "7"\n  CdkBootstrapVersion:\n    Type: AWS::SSM::Parameter\n    Properties:\n      Type: String\n      Value: "%s"\nOutputs:\n  BootstrapVersion:\n    Value: "99"\n' "\${STUB_CLI_BOOTSTRAP:-34}"
  exit 0
fi
[ "$2" = "--version" ] && echo "2.0.0 (build stub)"
exit 0
`,
  npm: '#!/bin/bash\necho "npm $*" >> "$STUB_LOG"\nexit "${STUB_NPM_RC:-0}"\n',
  // Stands for pip: installs, into --target, a directory and its metadata for each
  // `name==version` line of the -r file. STUB_PIP_RC is its exit status.
  pip3: `#!/bin/bash
[ "$1" = "--version" ] && exit 0
echo "pip3 $*" >> "$STUB_LOG"
[ "\${STUB_PIP_RC:-0}" = 0 ] || exit "$STUB_PIP_RC"
target=""; req=""; prev=""
for a in "$@"; do
  [ "$prev" = "--target" ] && target="$a"
  [ "$prev" = "-r" ] && req="$a"
  prev="$a"
done
grep -E '^[a-z0-9-]+==' "$req" | while read -r line _; do
  name="\${line%%==*}"; version="\${line##*==}"
  mkdir -p "$target/$name" "$target/$name-$version.dist-info"
  echo "$version" > "$target/$name/version"
done
`,
  // The script checks that pip exists; everything else goes to the real one.
  python3: `#!/bin/bash
if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then echo "pip stub"; exit 0; fi
exec "$REAL_PYTHON3" "$@"
`,
};

interface Run {
  status: number | null; out: string; calls: string[]; config: Record<string, any>; dir: string;
  /** The AWS_ variables `cdk deploy` ran with. */
  cdkEnv: Record<string, string>;
}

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
  /** The DesiredCount of the service in the deployed Compute stack's template ('0': stopped by its stack), or 'denied'. */
  serviceCount?: string;
  /** The Compute stack's output AppImageUri, or 'denied'. */
  deployedImage?: string;
  /** Exit status of the stand-in `cdk deploy`. */
  deployRc?: number;
  /** Replaces scripts/resolve-owui-image.py, which asks the network for a tag's digest. */
  resolver?: string;
  /** The config file's text as it is, instead of `config`. */
  rawConfig?: string;
  /** Run again in the directory of an earlier run, as it left it. */
  dir?: string;
  /** Exit status of the stand-in `pip3 install`. */
  pipRc?: number;
  /** What the operator types, a line per question; without it the run has --yes. */
  typed?: string[];
  /** 'skip' (the default) passes --skip-bootstrap, 'check' passes nothing, 'force' passes --bootstrap. */
  bootstrap?: 'skip' | 'check' | 'force';
  /** The account's bootstrap version: a number, 'missing' (the default) or 'denied'. */
  accountBootstrap?: string;
  /**
   * The version in the pinned CLI's bootstrap template; 'none' when the CLI prints no
   * template, 'real' for the template of the CLI installed in infra/node_modules.
   */
  cliBootstrap?: string;
  /** Exit status of the stand-in `npm`. */
  npmRc?: number;
  /** Files written into the run's directory (its HOME too) before the run, by relative path. */
  files?: Record<string, string>;
  /** More of the environment the script starts with. */
  extraEnv?: Record<string, string>;
  /** Deploy with this named profile, whose exported credentials are `creds`. */
  profile?: string;
  creds?: string;
  /**
   * `npx` runs the CLI of infra/node_modules, and that CLI the application itself, for
   * everything but `cdk deploy`; `aws`, `npm` and pip stay stand-ins. The run has no credentials.
   */
  realCdk?: boolean;
}): Run {
  const dir = opts.dir ?? fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-script-'));
  for (const d of ['bin', 'infra', 'scripts', 'config', 'gateway/refresher']) {
    fs.mkdirSync(path.join(dir, d), { recursive: true });
  }
  if (!opts.dir) {
    fs.copyFileSync(path.join(REPO, 'gateway/refresher/requirements.txt'), path.join(dir, 'gateway/refresher/requirements.txt'));
  }
  fs.copyFileSync(path.join(REPO, 'deploy.sh'), path.join(dir, 'deploy.sh'));
  for (const f of ['scripts/deploy-settings.py', 'scripts/resolve-owui-image.py', 'scripts/vendor-gateway-packages.sh', 'config/app-settings.json']) {
    fs.copyFileSync(path.join(REPO, f), path.join(dir, f));
  }
  for (const [name, body] of Object.entries(STUBS)) {
    fs.writeFileSync(path.join(dir, 'bin', name), body, { mode: 0o755 });
  }
  if (opts.realCdk) realInfra(path.join(dir, 'infra'));
  if (opts.resolver) fs.writeFileSync(path.join(dir, 'scripts', 'resolve-owui-image.py'), opts.resolver);
  fs.writeFileSync(path.join(dir, '.env'), opts.env ?? '');
  for (const [file, text] of Object.entries(opts.files ?? {})) fs.writeFileSync(path.join(dir, file), text);
  if (opts.config || opts.rawConfig !== undefined) {
    fs.writeFileSync(path.join(dir, 'infra', 'deploy.config.json'), opts.rawConfig ?? JSON.stringify(opts.config));
  }
  const log = path.join(dir, 'calls.log');
  fs.rmSync(log, { force: true });
  const realPython = spawnSync('bash', ['-c', 'command -v python3'], { encoding: 'utf-8' }).stdout.trim();
  fs.rmSync(`${log}.env`, { force: true });
  const flags = [
    ...(opts.typed ? [] : ['--yes']),
    '--region', 'us-east-1',
    ...({ skip: ['--skip-bootstrap'], check: [], force: ['--bootstrap'] }[opts.bootstrap ?? 'skip']),
    ...(opts.profile ? ['--profile', opts.profile] : []),
  ];
  const r = spawnSync('bash', [path.join(dir, 'deploy.sh'), ...flags, ...(opts.args ?? [])], {
    encoding: 'utf-8',
    // A run with --yes reads nothing: its input is empty, so a question asked by mistake stops it.
    input: opts.typed ? opts.typed.map((l) => `${l}\n`).join('') : '',
    // The run's own directory: a command that ran from an answer would leave its file here.
    cwd: dir,
    env: {
      PATH: `${path.join(dir, 'bin')}:${process.env.PATH}`,
      HOME: dir,
      ...(opts.profile ? {} : { USE_AMBIENT_CREDS: '1' }),
      STUB_CREDS: opts.creds ?? '',
      STUB_BOOTSTRAP: opts.accountBootstrap ?? 'missing',
      STUB_CLI_BOOTSTRAP: opts.cliBootstrap ?? '34',
      STUB_REAL_TEMPLATE: REAL_TEMPLATE,
      STUB_NPM_RC: String(opts.npmRc ?? 0),
      STUB_REAL_NPX: opts.realCdk ? REAL_NPX : '',
      ...(opts.realCdk ? NO_CREDENTIALS : {}),
      ...(opts.extraEnv ?? {}),
      STUB_LOG: log,
      STUB_COMPUTE: opts.compute ?? 'missing',
      STUB_SERVICE_COUNT: opts.serviceCount ?? '1',
      STUB_DEPLOYED_IMAGE: opts.deployedImage ?? '',
      STUB_OUTPUTS: opts.stubOutputs ?? outputs('OpenWebUI-'),
      STUB_DEPLOY_RC: String(opts.deployRc ?? 0),
      STUB_PIP_RC: String(opts.pipRc ?? 0),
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
    cdkEnv: Object.fromEntries(
      (fs.existsSync(`${log}.env`) ? fs.readFileSync(`${log}.env`, 'utf-8') : '').split('\n').filter(Boolean)
        .map((l) => [l.slice(0, l.indexOf('=')), l.slice(l.indexOf('=') + 1)]),
    ),
  };
}

const REAL_NPX = spawnSync('bash', ['-c', 'command -v npx'], { encoding: 'utf-8' }).stdout.trim();
// No credentials from the machine either (the rest of a run's environment is written out), and nothing sent.
const NO_CREDENTIALS = { AWS_EC2_METADATA_DISABLED: 'true', CDK_DISABLE_CLI_TELEMETRY: 'true', CI: 'true' };

/**
 * Makes `infra` the application as the repository has it: its cdk.json and its code are
 * copies, so that it reads the settings of this directory and not the checkout's
 * (bin/app.ts looks beside itself); the installed packages are the checkout's.
 */
function realInfra(infra: string): void {
  fs.mkdirSync(infra, { recursive: true });
  fs.copyFileSync(path.join(REPO, 'infra', 'cdk.json'), path.join(infra, 'cdk.json'));
  for (const d of ['bin', 'lib']) fs.cpSync(path.join(REPO, 'infra', d), path.join(infra, d), { recursive: true });
  for (const f of ['node_modules', 'package.json', 'tsconfig.json']) {
    if (!fs.existsSync(path.join(infra, f))) fs.symlinkSync(path.join(REPO, 'infra', f), path.join(infra, f));
  }
}

const REAL_TEMPLATE = path.join(REPO, 'infra', 'node_modules', 'aws-cdk', 'lib', 'api', 'bootstrap', 'bootstrap-template.yaml');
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

  test('--metering-detach deploys the step between metering on and off, and says what is left to do', () => {
    const base = { config: { appHost: HOST, openWebuiImage: DIGEST } };
    const flag = run({ ...base, args: ['--metering-detach'] });
    expect(flag.status).toBe(0);
    expect(deploys(flag)).toHaveLength(1);
    expect(deploys(flag)[0]).toContain('-c metering=detach');
    // Nothing of the module is built for it: npm runs what a deploy without metering runs.
    const npm = (r: Run) => r.calls.filter((c) => c.startsWith('npm '));
    expect(npm(flag)).toEqual(npm(run(base)));
    expect(flag.out).not.toContain('Building metering admin console');
    // (A deploy with metering does build it: here, where there is no console, it stops there.)
    expect(run({ ...base, args: ['--metering'] }).out).toContain('Building metering admin console');
    // The summary says which step this is, and the end names the two that follow.
    expect(flag.out).toMatch(/Metering:.*detach: step 1 of 3/);
    expect(flag.out).toMatch(/step 2 of 3: delete OpenWebUI-Metering \(docs\/METERING\.md/);
    expect(flag.out).toMatch(/step 3 of 3/);
    // The redeploy command it prints is step 3: it does not repeat the option.
    expect(flag.out).toMatch(/Redeploy/);
    expect(flag.out).not.toMatch(/Redeploy.*--metering/);

    const env = run({ ...base, env: 'METERING=detach\n' });
    expect(env.status).toBe(0);
    expect(deploys(env)[0]).toContain('-c metering=detach');

    // METERING=on still in the file: the plain deploy of step 3 would wire the module again.
    // The run stops before anything is deployed and says which line to take out.
    const both = run({ ...base, args: ['--metering-detach'], env: 'METERING=on\n' });
    expect(both.status).not.toBe(0);
    expect(both.out).toContain('sets METERING=on, and this run takes the module out');
    expect(deploys(both)).toHaveLength(0);
    // The other way the flag wins over the file, as for every option.
    const back = run({ ...base, args: ['--metering'], env: 'METERING=detach\n' });
    expect(back.out).toContain('Building metering admin console');
    expect(back.out).not.toContain('step 1 of 3');

    // A named environment: its own stack.
    const dev = run({
      args: ['--metering-detach', '--environment', 'dev'],
      config: { devOpenWebuiImage: DIGEST }, compute: HOST, stubOutputs: outputs('OpenWebUI-Dev-'),
    });
    expect(dev.status).toBe(0);
    expect(deploys(dev)[0]).toContain('-c metering=detach');
    expect(deploys(dev)[0]).toContain('-c environment=dev');
    expect(dev.out).toMatch(/step 2 of 3: delete OpenWebUI-Dev-Metering/);

    // A plain deploy says nothing of the steps.
    const plain = run(base);
    expect(plain.status).toBe(0);
    expect(deploys(plain)[0]).toContain('-c metering=off');
    expect(plain.out).not.toMatch(/of 3/);

    const wrong = run({ ...base, env: 'METERING=detatch\n' });
    expect(wrong.status).not.toBe(0);
    expect(wrong.out).toContain("(got 'detatch')");
    expect(deploys(wrong)).toHaveLength(0);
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

  test('the service runs unless --stopped or SERVICE_STOPPED=on stops it for that run, and every deploy says which', () => {
    const base = { config: { appHost: HOST, openWebuiImage: DIGEST } };
    const off = run(base);
    expect(off.status).toBe(0);
    expect(deploys(off)).toHaveLength(1);
    expect(deploys(off)[0]).toContain('-c serviceStopped=off');
    expect(off.out).not.toMatch(/stopped/i);

    const flag = run({ ...base, args: ['--stopped'] });
    expect(flag.status).toBe(0);
    expect(deploys(flag)[0]).toContain('-c serviceStopped=on');
    expect(deploys(flag)[0]).not.toContain('serviceStopped=off');
    // The stop keeps the pinned image.
    expect(deploys(flag)[0]).toContain(`-c openWebuiImage=${DIGEST}`);
    expect(flag.config.openWebuiImage).toBe(DIGEST);
    expect(flag.out).toContain('stopped: deployed with no task (desired count 0)');
    expect(flag.out).toContain('The service is deployed stopped (desired count 0)');
    // It is for one run: not kept in the config file, and in no command the script prints.
    expect(JSON.stringify(flag.config)).not.toMatch(/stopped/i);
    expect(flag.out).not.toMatch(/Redeploy.*--stopped/);
    // The next plain deploy in the same directory starts the service again.
    const next = run({ dir: flag.dir });
    expect(next.status).toBe(0);
    expect(deploys(next).at(-1)).toContain('-c serviceStopped=off');

    const env = run({ ...base, env: 'SERVICE_STOPPED=on\n' });
    expect(env.status).toBe(0);
    expect(deploys(env)[0]).toContain('-c serviceStopped=on');
    // A deploy input: not an application setting, and not reported as one left out.
    expect(env.config.appEnv ?? {}).not.toHaveProperty('SERVICE_STOPPED');
    expect(env.out).not.toMatch(/not passed to the application:.*SERVICE_STOPPED/);

    const wrong = run({ ...base, env: 'SERVICE_STOPPED=yes\n' });
    expect(wrong.status).not.toBe(0);
    expect(wrong.out).toContain("SERVICE_STOPPED must be 'on' or 'off' (got 'yes')");
    expect(deploys(wrong)).toHaveLength(0);
  });

  // The stop is the step before the new image: a failed upgrade rolls back to it.
  test.each([
    ['--image', { args: ['--stopped', '--image', OTHER_DIGEST] }],
    ['--image-latest', { args: ['--stopped', '--image-latest'], resolver: RESOLVER_STUB }],
    ['OPEN_WEBUI_IMAGE in .env', { args: ['--stopped'], env: `OPEN_WEBUI_IMAGE=${OTHER_DIGEST}\n` }],
  ])('--stopped beside another image (%s) is refused while the service runs, and the pin stays', (_what, opts) => {
    for (const serviceCount of ['1', '2']) {
      const r = run({ ...opts, config: { appHost: HOST, openWebuiImage: DIGEST }, compute: HOST, serviceCount });
      expect(r.status).not.toBe(0);
      expect(r.out).toContain('keeps the pinned image while the service runs, and this run names another');
      expect(deploys(r)).toEqual([]);
      expect(r.config.openWebuiImage).toBe(DIGEST);
    }
  });

  // The order of a release that forbids mixed versions: the image changes while the service is
  // stopped, in a run that keeps it stopped; the run that starts it changes no image.
  test('once the service is stopped, --stopped registers the new image, and a run without --stopped may not change it', () => {
    const base = { config: { appHost: HOST, openWebuiImage: DIGEST }, compute: HOST, serviceCount: '0', deployedImage: DIGEST };
    const under = run({ ...base, args: ['--stopped', '--image', OTHER_DIGEST] });
    expect(under.status).toBe(0);
    expect(under.out).toContain('the new image is registered under a count of 0');
    expect(deploys(under)[0]).toContain('-c serviceStopped=on');
    expect(deploys(under)[0]).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);
    expect(under.config.openWebuiImage).toBe(OTHER_DIGEST);
    expect(under.calls.filter((c) => c.includes('cloudformation get-template'))[0]).toContain('--stack-name OpenWebUI-Compute');
    // A run that keeps the service stopped does not need the deployed image.
    expect(under.calls.some((c) => c.includes('AppImageUri'))).toBe(false);
    // The start: the stack has the new image, so the count is the only change.
    const start = run({ dir: under.dir, serviceCount: '0', compute: HOST, deployedImage: OTHER_DIGEST });
    expect(start.status).toBe(0);
    expect(deploys(start).at(-1)).toContain('-c serviceStopped=off');
    expect(deploys(start).at(-1)).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);

    // What the one run of the path did: the count and the image in one update.
    const both = run({ ...base, args: ['--image', OTHER_DIGEST] });
    expect(both.status).not.toBe(0);
    expect(both.out).toContain('this run would start it and change its image at once');
    expect(both.out).toContain('run this with --stopped first');
    expect(both.out).toContain('To start the deployed image instead');
    expect(deploys(both)).toEqual([]);
    // The same when the pin moved in a deploy that failed and rolled back: the stack's image decides, not the pin.
    const rolledBack = run({ config: { appHost: HOST, openWebuiImage: OTHER_DIGEST }, compute: HOST, serviceCount: '0', deployedImage: DIGEST });
    expect(rolledBack.status).not.toBe(0);
    expect(rolledBack.out).toContain(`deployed: ${DIGEST}`);
    expect(rolledBack.out).toContain(`named:    ${OTHER_DIGEST}`);
    expect(deploys(rolledBack)).toEqual([]);
    // A stop taken back on the same image starts the service.
    const back = run({ config: base.config, compute: HOST, serviceCount: '0', deployedImage: DIGEST });
    expect(back.status).toBe(0);
    expect(deploys(back)[0]).toContain('-c serviceStopped=off');
  });

  test('every run reads whether the Compute stack has the service stopped: a read that fails stops the run, no stack is nothing to stop', () => {
    const config = { appHost: HOST, openWebuiImage: DIGEST };
    const denied = run({ config, compute: HOST, serviceCount: 'denied' });
    expect(denied.status).not.toBe(0);
    expect(denied.out).toContain('Could not read OpenWebUI-Compute to see whether its service is stopped');
    expect(deploys(denied)).toEqual([]);
    const image = run({ config, compute: HOST, serviceCount: '0', deployedImage: 'denied' });
    expect(image.status).not.toBe(0);
    expect(image.out).toContain('A run must not start a stopped service and change its image at once');
    expect(deploys(image)).toEqual([]);
    const none = run({ config, compute: 'missing', args: ['--image', OTHER_DIGEST] });
    expect(none.status).toBe(0);
    expect(deploys(none)[0]).toContain(`-c openWebuiImage=${OTHER_DIGEST}`);
    // An answer that is no count is not read as a running service.
    for (const serviceCount of ['None', 'null']) {
      const odd = run({ config, compute: HOST, serviceCount, args: ['--image', OTHER_DIGEST] });
      expect(odd.status).not.toBe(0);
      expect(odd.out).toContain('no ECS service with a DesiredCount that is a number');
      expect(deploys(odd)).toEqual([]);
      expect(odd.config.openWebuiImage).toBe(DIGEST);
    }
    // A plain run reads it too, and --network-only, which deploys no service, does not.
    const plain = run({ config, compute: HOST });
    expect(plain.status).toBe(0);
    expect(plain.calls.filter((c) => c.includes('cloudformation get-template'))).toHaveLength(1);
    const net = run({ config, compute: HOST, serviceCount: '0', args: ['--network-only', '--image', OTHER_DIGEST] });
    expect(net.calls.some((c) => c.includes('cloudformation get-template'))).toBe(false);
    expect(net.out).not.toContain('would start it and change its image at once');
    // An upgrade of a running service goes on as before; --environment names the stack.
    const dev = run({ args: ['--environment', 'dev', '--image', OTHER_DIGEST], config: { devAppHost: HOST, devOpenWebuiImage: DIGEST }, compute: HOST, stubOutputs: outputs('OpenWebUI-Dev-') });
    expect(dev.status).toBe(0);
    expect(dev.calls.filter((c) => c.includes('cloudformation get-template'))[0]).toContain('--stack-name OpenWebUI-Dev-Compute');
    expect(dev.calls.some((c) => c.includes('AppImageUri'))).toBe(false);
  });

  test('--stopped with the pinned image named again is the stop', () => {
    const r = run({ args: ['--stopped', '--image', DIGEST], config: { appHost: HOST, openWebuiImage: DIGEST } });
    expect(r.status).toBe(0);
    expect(deploys(r)[0]).toContain('-c serviceStopped=on');
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${DIGEST}`);
  });

  test('the gateway\'s group check is named only by a run that sets it: --no-gateway-group-check or GATEWAY_GROUP_CHECK', () => {
    const base = { config: { appHost: HOST, openWebuiImage: DIGEST } };
    // Not named: the stacks' default (on), or what infra/deploy.config.json says.
    const unset = run(base);
    expect(unset.status).toBe(0);
    expect(deploys(unset)).toHaveLength(1);
    expect(deploys(unset)[0]).not.toContain('gatewayGroupCheck');
    expect(unset.out).not.toMatch(/Redeploy.*--no-gateway-group-check/);

    const flag = run({ ...base, args: ['--no-gateway-group-check'] });
    expect(flag.status).toBe(0);
    expect(deploys(flag)[0]).toContain('-c gatewayGroupCheck=off');
    // The redeploy command it prints keeps the check off.
    expect(flag.out).toMatch(/Redeploy.*--no-gateway-group-check/);

    const env = run({ ...base, env: 'GATEWAY_GROUP_CHECK=off\n' });
    expect(env.status).toBe(0);
    expect(deploys(env)[0]).toContain('-c gatewayGroupCheck=off');
    // A deploy input: not an application setting, and not reported as one left out.
    expect(env.config.appEnv ?? {}).not.toHaveProperty('GATEWAY_GROUP_CHECK');
    expect(env.out).not.toMatch(/not passed to the application:.*GATEWAY_GROUP_CHECK/);

    const on = run({ ...base, env: 'GATEWAY_GROUP_CHECK=on\n' });
    expect(on.status).toBe(0);
    expect(deploys(on)[0]).toContain('-c gatewayGroupCheck=on');

    // The flag wins over the file.
    const both = run({ ...base, args: ['--no-gateway-group-check'], env: 'GATEWAY_GROUP_CHECK=on\n' });
    expect(both.status).toBe(0);
    expect(deploys(both)[0]).toContain('-c gatewayGroupCheck=off');
    expect(deploys(both)[0]).not.toContain('gatewayGroupCheck=on');

    const wrong = run({ ...base, env: 'GATEWAY_GROUP_CHECK=no\n' });
    expect(wrong.status).not.toBe(0);
    expect(wrong.out).toContain("GATEWAY_GROUP_CHECK must be 'on' or 'off' (got 'no')");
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

// deploy.sh holds none of this itself: it runs scripts/vendor-gateway-packages.sh, the
// one command that does (test/gateway-packages.test.ts runs it alone). These tests keep
// to what a deployment sees of it.
describe('deploy.sh vendors the model refresher\'s packages from its lock file', () => {
  const saved = { openWebuiImage: DIGEST, appHost: HOST };
  const REFRESHER = 'gateway/refresher';
  /** The refresher on, as an operator turns it on: the line in .env. */
  const ON = 'ENABLE_MODEL_REFRESH=true\n';
  const installs = (r: Run) => r.calls.filter((c) => c.startsWith('pip3 install'));
  const WHEELS = '--platform manylinux2014_x86_64 --implementation cp --python-version 3.12';
  /** The first line of .vendored: the lock file's SHA-256 and the platform asked for. */
  const key = (file: string) => `${createHash('sha256').update(fs.readFileSync(file)).digest('hex')} ${WHEELS}`;
  const target = (call: string) => /--target (\S+)/.exec(call)![1];
  const version = (r: Run, d = REFRESHER) => fs.readFileSync(path.join(r.dir, d, 'boto3', 'version'), 'utf-8').trim();
  const stamp = (r: Run, d = REFRESHER) => fs.readFileSync(path.join(r.dir, d, '.vendored'), 'utf-8').split('\n').filter(Boolean);
  const has = (r: Run, ...p: string[]) => fs.existsSync(path.join(r.dir, ...p));
  const lock = (r: Run, text: string, d = REFRESHER) => fs.writeFileSync(path.join(r.dir, d, 'requirements.txt'), text);

  test('with the refresher off, a deploy installs nothing and leaves its directory as it was', () => {
    const r = run({ config: saved });
    expect(r.status).toBe(0);
    expect(installs(r)).toEqual([]);
    expect(r.out).toContain('nothing to vendor');
    expect(fs.readdirSync(path.join(r.dir, REFRESHER))).toEqual(['requirements.txt']);
    expect(deploys(r)).toHaveLength(1);
  });

  test('a first deploy with the refresher on installs its lock file, hashes required, as the function\'s platform', () => {
    const r = run({ config: saved, env: ON });
    expect(r.status).toBe(0);
    expect(installs(r)).toHaveLength(1);
    const call = installs(r)[0];
    for (const flag of [
      '--require-hashes', '--only-binary=:all:', '--no-compile', WHEELS,
      `-r ${path.join(r.dir, REFRESHER, 'requirements.txt')}`,
    ]) {
      expect(call).toContain(flag);
    }
    // pip writes to a directory of its own, outside the checkout; the script moves the
    // result beside the handler and removes the directory.
    expect(path.resolve(target(call)).startsWith(path.resolve(r.dir) + path.sep)).toBe(false);
    expect(fs.existsSync(target(call))).toBe(false);
    expect(has(r, REFRESHER, 'boto3', 'version')).toBe(true);
    const [hash, ...names] = stamp(r);
    expect(hash).toBe(key(path.join(r.dir, REFRESHER, 'requirements.txt')));
    expect(names).toEqual(expect.arrayContaining(['boto3', 'requests']));
    expect(names.every((n) => has(r, REFRESHER, n))).toBe(true);
    expect(has(r, REFRESHER, 'requests', 'version')).toBe(true);
    expect(deploys(r)).toHaveLength(1);
  });

  test('an unchanged lock file does not install again', () => {
    const first = run({ config: saved, env: ON });
    const again = run({ config: saved, env: ON, dir: first.dir });
    expect(again.status).toBe(0);
    expect(installs(again)).toEqual([]);
    expect(again.out).toContain('already vendored');
    expect(deploys(again)).toHaveLength(1);
  });

  test('a changed lock file installs again, and what the last one left is removed', () => {
    const first = run({ config: saved, env: ON });
    lock(first, 'boto3==1.0.0 \\\n    --hash=sha256:00\nleft-behind==1.0.0 \\\n    --hash=sha256:00\n');
    const one = run({ config: saved, env: ON, dir: first.dir });
    expect(installs(one)).toHaveLength(1);
    expect(fs.readFileSync(path.join(one.dir, REFRESHER, 'boto3', 'version'), 'utf-8').trim()).toBe('1.0.0');
    expect(has(one, REFRESHER, 'left-behind')).toBe(true);
    fs.writeFileSync(path.join(one.dir, REFRESHER, 'index.py'), '# the handler\n');

    lock(one, 'boto3==2.0.0 \\\n    --hash=sha256:00\n');
    const two = run({ config: saved, env: ON, dir: one.dir });
    expect(two.status).toBe(0);
    expect(installs(two)).toHaveLength(1);
    expect(fs.readFileSync(path.join(two.dir, REFRESHER, 'boto3', 'version'), 'utf-8').trim()).toBe('2.0.0');
    expect(has(two, REFRESHER, 'boto3-2.0.0.dist-info')).toBe(true);
    expect(has(two, REFRESHER, 'boto3-1.0.0.dist-info')).toBe(false);
    expect(has(two, REFRESHER, 'left-behind')).toBe(false);
    expect(has(two, REFRESHER, 'left-behind-1.0.0.dist-info')).toBe(false);
    expect(has(two, REFRESHER, 'index.py')).toBe(true);
    expect(stamp(two)).toEqual([key(path.join(two.dir, REFRESHER, 'requirements.txt')), 'boto3', 'boto3-2.0.0.dist-info']);
  });

  test('a vendored package that is gone installs again', () => {
    const first = run({ config: saved, env: ON });
    fs.rmSync(path.join(first.dir, REFRESHER, 'boto3'), { recursive: true });
    const again = run({ config: saved, env: ON, dir: first.dir });
    expect(installs(again)).toHaveLength(1);
    expect(has(again, REFRESHER, 'boto3', 'version')).toBe(true);
  });

  test('a tree vendored before the record existed is installed over, its older metadata removed', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-script-'));
    for (const d of ['boto3', 'boto3-0.0.1.dist-info']) fs.mkdirSync(path.join(dir, REFRESHER, d), { recursive: true });
    fs.writeFileSync(path.join(dir, REFRESHER, 'boto3', 'version'), '0.0.1\n');
    fs.writeFileSync(path.join(dir, REFRESHER, 'requirements.txt'), 'boto3==2.0.0 \\\n    --hash=sha256:00\n');
    const r = run({ config: saved, env: ON, dir });
    expect(r.status).toBe(0);
    expect(installs(r)).toHaveLength(1);
    expect(fs.readFileSync(path.join(dir, REFRESHER, 'boto3', 'version'), 'utf-8').trim()).toBe('2.0.0');
    expect(has(r, REFRESHER, 'boto3-0.0.1.dist-info')).toBe(false);
  });

  test('an install that fails stops before cdk deploy and leaves the last tree and its record as they were', () => {
    const first = run({ config: saved, env: ON });
    const before = stamp(first);
    const installed = version(first);
    lock(first, 'boto3==2.0.0 \\\n    --hash=sha256:00\n');
    const r = run({ config: saved, env: ON, dir: first.dir, pipRc: 1 });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('Failed to vendor the refresher packages');
    expect(deploys(r)).toEqual([]);
    expect(stamp(r)).toEqual(before);
    expect(version(r)).toBe(installed);
    expect(fs.existsSync(target(installs(r)[0]))).toBe(false);
    // The next run, with pip working, installs: the record still names the old lock file.
    expect(installs(run({ config: saved, env: ON, dir: first.dir }))).toHaveLength(1);
  });

  test('an install that leaves nothing stops before cdk deploy and keeps the last tree and its record', () => {
    const first = run({ config: saved, env: ON });
    const before = stamp(first);
    lock(first, '# no requirement\n');
    const r = run({ config: saved, env: ON, dir: first.dir });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('pip installed nothing for the refresher');
    expect(deploys(r)).toEqual([]);
    expect(stamp(r)).toEqual(before);
    expect(fs.existsSync(target(installs(r)[0]))).toBe(false);
    fs.copyFileSync(path.join(REPO, REFRESHER, 'requirements.txt'), path.join(r.dir, REFRESHER, 'requirements.txt'));
    // The lock file put back: the tree that was kept is still the one it installs.
    const back = run({ config: saved, env: ON, dir: first.dir });
    expect(back.status).toBe(0);
    expect(installs(back)).toEqual([]);
  });

  test.each([
    ['only the key, no name', (k: string) => `${k}\n`],
    ['a last name that is gone, on a line with no newline', (k: string) => `${k}\nboto3\ngone`],
    ['the key of another platform', (k: string) => `${k.replace('x86_64', 'aarch64')}\nboto3\n`],
  ])('a record holding %s is not "already vendored"', (_what, text) => {
    const first = run({ config: saved, env: ON });
    const [k] = stamp(first);
    fs.writeFileSync(path.join(first.dir, REFRESHER, '.vendored'), text(k));
    const again = run({ config: saved, env: ON, dir: first.dir });
    expect(again.status).toBe(0);
    expect(installs(again)).toHaveLength(1);
    expect(stamp(again)[0]).toBe(k);
  });

  test.each([REFRESHER])('%s/requirements.txt is a lock file: every requirement exact, with a hash, compiled from requirements.in', (d) => {
    const text = fs.readFileSync(path.join(REPO, d, 'requirements.txt'), 'utf-8');
    expect(text).toContain(`uv pip compile --python-version 3.12 --generate-hashes ${d}/requirements.in -o ${d}/requirements.txt`);
    // A requirement starts in the first column; its hashes and "via" comments are indented.
    const requirements = text.split('\n').filter((l) => l && !l.startsWith('#') && !l.startsWith(' '));
    expect(requirements.length).toBeGreaterThan(0);
    for (const line of requirements) expect(line).toMatch(/^[A-Za-z0-9._-]+==[^\s=<>~!*]+ \\$/);
    const blocks = text.split(/\n(?=[A-Za-z0-9])/).filter((b) => !b.startsWith('#'));
    for (const block of blocks) expect(block).toMatch(/--hash=sha256:[0-9a-f]{64}/);
    const direct = fs.readFileSync(path.join(REPO, d, 'requirements.in'), 'utf-8')
      .split('\n').filter((l) => l && !l.startsWith('#')).map((l) => l.split(/[<>=~!]/)[0].trim());
    for (const name of direct) expect(requirements.some((l) => l.startsWith(`${name}==`))).toBe(true);
    // Each locked version is inside its range: the floor is why the package is vendored.
    const floors = fs.readFileSync(path.join(REPO, d, 'requirements.in'), 'utf-8').matchAll(/^([a-z0-9-]+)>=([0-9.]+)$/gm);
    for (const [, name, floor] of floors) {
      const locked = requirements.find((l) => l.startsWith(`${name}==`))!.slice(name.length + 2).replace(/ \\$/, '');
      const [a, b] = [locked, floor].map((v) => v.split('.').map(Number));
      const at = a.findIndex((n, i) => n !== (b[i] ?? 0));
      expect(at === -1 || a[at] > (b[at] ?? 0)).toBe(true);
    }
  });

  test('the wheels asked for are those of the functions as the stack declares them', () => {
    // The command asks pip for x86_64 and Python 3.12 (test/gateway-packages.test.ts holds
    // its flags to the stack's). A function moved to another runtime or to arm64 needs the
    // install moved with it.
    const stack = fs.readFileSync(path.join(REPO, 'infra', 'lib', 'gateway-stack.ts'), 'utf-8');
    for (const [id, d] of [['ModelRefresher', 'refresher']]) {
      const at = stack.indexOf(`new lambda.Function(this, '${id}'`);
      expect(at).toBeGreaterThan(0);
      // The function's properties: up to the first line that is only the closing of the call.
      const props = stack.slice(at, at + stack.slice(at).search(/^\s*\}\);$/m));
      expect(props).toContain('lambda.Runtime.PYTHON_3_12');
      expect(props).not.toMatch(/architecture\s*:/);
      // The directory is packaged in one place, and through the check.
      const sites = stack.split(`'gateway', '${d}'`);
      expect(sites).toHaveLength(2);
      expect(sites[0].slice(-90)).toContain('vendoredPackagesDir(');
    }
  });
});

describe('deploy.sh runs nothing of what it is told: answers, .env values and exported credentials are text', () => {
  const saved = { openWebuiImage: DIGEST, appHost: HOST };
  // Each would leave a file in the run's directory if any part of it ran.
  const HOSTILE = [
    ['a command substitution', 'x$(touch RAN-1)y'],
    ['backticks', 'x`touch RAN-2`y'],
    ['a double quote that ends the assignment', 'x"; touch RAN-3; echo "y'],
    // Under the old eval this one ran nothing either; it lost its backslash, which the stored value shows.
    ['a single quote and a backslash', "x'; touch RAN-4; \\$(touch RAN-5) 'y"],
  ];
  // The script works in the run's directory and, from the bootstrap on, in infra.
  const ran = (r: Run) => [r.dir, path.join(r.dir, 'infra')]
    .flatMap((d) => fs.readdirSync(d)).filter((f) => f.startsWith('RAN'));

  test('the script has no eval left', () => {
    const script = fs.readFileSync(path.join(REPO, 'deploy.sh'), 'utf-8');
    expect(script.split('\n').filter((l) => !l.trimStart().startsWith('#')).join('\n')).not.toMatch(/\beval\b/);
  });

  test.each(HOSTILE)('%s typed at a prompt is stored as typed', (_what, text) => {
    // The questions, in order: region (a number), domain, certificate, CPU, memory, proceed.
    // Domain and certificate have no value yet; CPU has one, and takes the other path of the helper.
    const r = run({ config: saved, typed: ['1', text, `cert ${text}`, text, '', 'y'] });
    expect(ran(r)).toEqual([]);
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toContain(`-c fargateCpu=${text} -c fargateMemory=2048`);
    expect(r.config.domainName).toBe(text);
    expect(r.config.certificateArn).toBe(`cert ${text}`);
  });

  test.each(HOSTILE)('%s as a value of .env is kept as written when --yes answers for it', (_what, text) => {
    const r = run({ config: saved, env: `APP_DOMAIN=${text}\nCERTIFICATE_ARN=${CERTIFICATE}\n` });
    expect(ran(r)).toEqual([]);
    expect(r.status).toBe(0);
    expect(r.config.domainName).toBe(text);
  });

  test.each([
    ['a command substitution', 'a[$(touch RAN-6)]'],
    ['text', 'us-east-1'],
    ['a number past the last choice', '8'],
    ['a number past the last choice that is no octal number', '08'],
    ['zero', '0'],
  ])('a choice from a list takes a number of the list: %s stops and runs nothing', (_what, choice) => {
    const r = run({ config: saved, typed: [choice, '', '', '', 'y'] });
    expect(ran(r)).toEqual([]);
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('Not one of the choices 1 to 7');
    expect(deploys(r)).toEqual([]);
  });

  test('a choice from a list is the option of that number', () => {
    const picked = run({ config: saved, typed: ['04', '', '', '', 'y'] });
    expect(picked.status).toBe(0);
    expect(picked.out).toMatch(/AWS Region:\s+\S*us-west-2/);
  });

  test('exported credentials are read as lines, not run: the three values reach cdk as written', () => {
    const creds = [
      'export AWS_ACCESS_KEY_ID=stand-in-key-id',
      'export AWS_SECRET_ACCESS_KEY=secret$(touch RAN-7)`touch RAN-8`"; touch RAN-9; "',
      'export AWS_SESSION_TOKEN=token=with=equals\r',
      'touch RAN-10',
      'export PATH=/nowhere',
      'export AWS_REGION=$(touch RAN-11)',
      '',
    ].join('\n');
    const r = run({ config: saved, profile: 'work', creds });
    expect(ran(r)).toEqual([]);
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(r.cdkEnv).toMatchObject({
      AWS_ACCESS_KEY_ID: 'stand-in-key-id',
      AWS_SECRET_ACCESS_KEY: 'secret$(touch RAN-7)`touch RAN-8`"; touch RAN-9; "',
      AWS_SESSION_TOKEN: 'token=with=equals',
      AWS_PROFILE: 'work',
    });
    // A name that is not a credential is not taken from that text.
    expect(r.cdkEnv.AWS_REGION).toBeUndefined();
  });

  test('credentials the shell already held do not outlive the profile\'s: a token it did not export is gone', () => {
    const r = run({
      config: saved, profile: 'work',
      creds: 'export AWS_ACCESS_KEY_ID=stand-in-key-id\nexport AWS_SECRET_ACCESS_KEY=stand-in-secret\n',
      extraEnv: { AWS_SESSION_TOKEN: 'of-another-session', AWS_ACCESS_KEY_ID: 'of-another-session' },
    });
    expect(r.status).toBe(0);
    expect(r.cdkEnv.AWS_ACCESS_KEY_ID).toBe('stand-in-key-id');
    expect(r.cdkEnv.AWS_SESSION_TOKEN).toBeUndefined();
  });

  test('exported credentials with no access key stop the deploy', () => {
    const r = run({ config: saved, profile: 'work', creds: 'export AWS_SESSION_TOKEN=only\n' });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('hold no access key');
    expect(deploys(r)).toEqual([]);
  });
});

describe('deploy.sh installs the lock file and bootstraps only when the account needs it', () => {
  const saved = { openWebuiImage: DIGEST, appHost: HOST };
  const bootstraps = (r: Run) => r.calls.filter((c) => c.startsWith('npx cdk bootstrap aws://'));
  const reads = (r: Run) => r.calls.filter((c) => c.includes('ssm get-parameter'));
  const before = (r: Run, a: string, b: string) => {
    const [ia, ib] = [a, b].map((p) => r.calls.findIndex((c) => c.startsWith(p)));
    return ia >= 0 && ib >= 0 && ia < ib;
  };
  const script = fs.readFileSync(path.join(REPO, 'deploy.sh'), 'utf-8');

  test('the infra dependencies come from the lock file, once, before cdk bootstrap and cdk deploy', () => {
    const r = run({ config: saved, bootstrap: 'check' });
    expect(r.status).toBe(0);
    expect(r.calls.filter((c) => c.startsWith('npm '))).toEqual(['npm ci --loglevel=error']);
    expect(before(r, 'npm ci', 'npx cdk bootstrap')).toBe(true);
    expect(before(r, 'npm ci', 'npx cdk deploy')).toBe(true);
    // Nowhere in the script, the console's build included.
    expect(script.split('\n').filter((l) => !l.trimStart().startsWith('#')).join('\n')).not.toMatch(/\bnpm (install|i)\b/);
  });

  test('npm ci failing stops before any bootstrap or deploy', () => {
    const r = run({ config: saved, bootstrap: 'check', npmRc: 1 });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('npm ci failed');
    expect(r.calls.filter((c) => c.startsWith('npx cdk bootstrap') || c.startsWith('npx cdk deploy'))).toEqual([]);
  });

  test('the version is read from the template of the CLI the lock file installs', () => {
    const real = /\n  CdkBootstrapVersion:\n(?: {4}.*\n)*? {6}Value: ['"](\d+)['"]/.exec(fs.readFileSync(REAL_TEMPLATE, 'utf-8'));
    expect(real).not.toBeNull();
    const r = run({ config: saved, bootstrap: 'check', cliBootstrap: 'real', accountBootstrap: '1' });
    expect(r.status).toBe(0);
    expect(r.out).toContain(`is at version 1; the pinned CLI brings ${real![1]}.`);
  });

  test.each([
    ['infra/cdk.json', 'infra/cdk.json', { context: { '@aws-cdk/core:bootstrapQualifier': 'team1' } }],
    ['infra/cdk.context.json', 'infra/cdk.context.json', { '@aws-cdk/core:bootstrapQualifier': 'team1' }],
    ['~/.cdk.json', '.cdk.json', { context: { '@aws-cdk/core:bootstrapQualifier': 'team1' } }],
  ])('a qualifier set in %s is the one whose version is read', (_what, file, content) => {
    const r = run({ files: { [file]: JSON.stringify(content) }, config: saved, bootstrap: 'check', accountBootstrap: '34' });
    expect(r.status).toBe(0);
    expect(reads(r)).toHaveLength(1);
    expect(reads(r)[0]).toContain('--name /cdk-bootstrap/team1/version ');
    expect(bootstraps(r)).toEqual([]);
  });

  test.each([
    ['two files that name different qualifiers', { 'infra/cdk.json': '{"context": {"@aws-cdk/core:bootstrapQualifier": "team1"}}', '.cdk.json': '{"context": {"@aws-cdk/core:bootstrapQualifier": "team2"}}' }],
    ['a context file that is not JSON', { 'infra/cdk.context.json': '{' }],
    ['a qualifier that is not one', { 'infra/cdk.json': '{"context": {"@aws-cdk/core:bootstrapQualifier": "a/../b"}}' }],
  ])('%s: no read, and the account is bootstrapped as before', (_what, files: Record<string, string>) => {
    const r = run({ files, config: saved, bootstrap: 'check', accountBootstrap: '34' });
    expect(r.status).toBe(0);
    expect(reads(r)).toEqual([]);
    expect(bootstraps(r)).toHaveLength(1);
  });

  test('FORCE_CDK_BOOTSTRAP in .env is not the flag', () => {
    const r = run({ config: saved, bootstrap: 'check', accountBootstrap: '34', env: 'FORCE_CDK_BOOTSTRAP=true\n' });
    expect(r.status).toBe(0);
    expect(bootstraps(r)).toEqual([]);
  });

  test.each([['at the version the pinned CLI brings', '34'], ['above it', '100']])(
    'an account %s is not bootstrapped: one read, then the deploy',
    (_what, accountBootstrap) => {
      const r = run({ config: saved, bootstrap: 'check', accountBootstrap });
      expect(r.status).toBe(0);
      expect(reads(r)).toEqual(['aws --region us-east-1 ssm get-parameter --name /cdk-bootstrap/hnb659fds/version --query Parameter.Value --output text']);
      expect(bootstraps(r)).toEqual([]);
      expect(r.out).toContain(`is at version ${accountBootstrap} (the pinned CLI brings 34): not run`);
      expect(deploys(r)).toHaveLength(1);
    },
  );

  test.each([
    ['below the version the pinned CLI brings', '33', '34'],
    ['below it by digits, not by text', '9', '34'],
    ['with no bootstrap version', 'missing', '34'],
    ['whose version cannot be read', 'denied', '34'],
    ['whose version is not a number', 'None', '34'],
    ['whose version is a number and more', '34 $(touch RAN-12)', '34'],
    ['read by a CLI that names no version', '34', 'none'],
    ['read by a CLI whose version is not a number', '34', 'x'],
  ])('an account %s is bootstrapped before the deploy', (_what, accountBootstrap, cliBootstrap) => {
    const r = run({ config: saved, bootstrap: 'check', accountBootstrap, cliBootstrap });
    expect(r.status).toBe(0);
    // The last argument is the empty --app.
    expect(bootstraps(r)).toEqual(['npx cdk bootstrap aws://111111111111/us-east-1 --app ']);
    expect(before(r, 'npx cdk bootstrap aws://', 'npx cdk deploy')).toBe(true);
    expect(deploys(r)).toHaveLength(1);
  });

  test('a profile goes to cdk bootstrap after the empty --app', () => {
    const r = run({ config: saved, bootstrap: 'check', profile: 'work', creds: 'export AWS_ACCESS_KEY_ID=AKIAEXAMPLE\nexport AWS_SECRET_ACCESS_KEY=example\n' });
    expect(r.status).toBe(0);
    expect(bootstraps(r)).toEqual(['npx cdk bootstrap aws://111111111111/us-east-1 --app  --profile work']);
  });

  // The stand-in cannot say what the CLI does with an application. These runs
  // have the CLI the lock file installs and the application itself, as a first
  // deployment has them: no address, no image, no bootstrap in the account.
  // They have no credentials either, so the CLI ends at its first call to AWS:
  // past the application, and before anything is made.
  describe('cdk bootstrap builds no application (the pinned CLI itself)', () => {
    const NO_ADDRESS = 'No application address';
    const FIRST_AWS_CALL = 'Need to perform AWS calls for account 111111111111, but no credentials have been configured';

    test.each([
      ['infra/cdk.json', {}, {}],
      // Alone: beside infra/cdk.json's, the CLI never took this one.
      ['~/.cdk.json', { 'infra/cdk.json': '{}', '.cdk.json': '{"app": "echo RAN-HOME-APP; exit 7"}' }, {}],
      ['CDK_APP too', {}, { CDK_APP: 'echo RAN-ENV-APP; exit 8' }],
    ])('with an application named in %s, deploy.sh gets as far as the CLI\'s first AWS call', (_what, files, extraEnv) => {
      const r = run({ realCdk: true, bootstrap: 'check', accountBootstrap: 'missing', files, extraEnv });
      expect(r.out).not.toContain(NO_ADDRESS);
      expect(r.out).not.toContain('No Open WebUI image given');
      expect(r.out).not.toMatch(/RAN-(HOME|ENV)-APP|Subprocess exited/);
      // The CLI gave its template's version with the application named, too.
      expect(r.out).toMatch(/bootstrapping \(version \d+\)/);
      expect(r.out).toContain(FIRST_AWS_CALL);
      expect(r.status).not.toBe(0);
      expect(r.out).not.toContain('CDK bootstrap complete');
      expect(deploys(r)).toEqual([]);
    }, 120_000);

    // With CDK_VERBOSE the CLI prints each settings file it took, and the settings it works with.
    const QUALIFIER = { '@aws-cdk/core:bootstrapQualifier': 'team1' };
    const withQualifier = JSON.parse(fs.readFileSync(path.join(REPO, 'infra', 'cdk.json'), 'utf-8'));
    Object.assign(withQualifier.context, QUALIFIER);
    test.each([
      ['infra/cdk.json', 'cdk.json', { 'infra/cdk.json': JSON.stringify(withQualifier) }],
      ['infra/cdk.context.json', 'cdk.context.json', { 'infra/cdk.context.json': JSON.stringify(QUALIFIER) }],
      ['~/.cdk.json', '~/.cdk.json', { '.cdk.json': JSON.stringify({ context: QUALIFIER }) }],
    ])('a qualifier set in %s: the CLI that bootstraps took that file, and has no application', (_what, label, files: Record<string, string>) => {
      const r = run({ realCdk: true, bootstrap: 'check', accountBootstrap: 'missing', files, extraEnv: { CDK_VERBOSE: '1' } });
      expect(r.out).toContain('(/cdk-bootstrap/team1/version)');
      const settings = /merged settings: \{\n([\s\S]*?)\n\}/.exec(r.out);
      expect(settings).not.toBeNull();
      expect(settings![1]).toMatch(/^ {2}app: '',$/m);
      // The file's own block: its lines are indented, up to the brace that closes it.
      const took = new RegExp(`\\] ${label.replace(/[.]/g, '\\.')}: \\{\\n(?: .*\\n)*? +"@aws-cdk/core:bootstrapQualifier": "team1"`);
      expect(r.out).toMatch(took);
      expect(r.out).not.toContain(NO_ADDRESS);
      expect(r.out).toContain(FIRST_AWS_CALL);
    }, 120_000);

    test('the same CLI in the same directory, without the empty --app, builds the application and stops there', () => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'deploy-script-'));
      realInfra(path.join(dir, 'infra'));
      const r = spawnSync(REAL_NPX, ['cdk', 'bootstrap', 'aws://111111111111/us-east-1'], {
        cwd: path.join(dir, 'infra'), encoding: 'utf-8',
        env: { PATH: process.env.PATH, HOME: dir, CDK_DEFAULT_ACCOUNT: '111111111111', CDK_DEFAULT_REGION: 'us-east-1', ...NO_CREDENTIALS },
      });
      expect(r.status).not.toBe(0);
      expect(`${r.stdout}\n${r.stderr}`).toContain(NO_ADDRESS);
      expect(`${r.stdout}\n${r.stderr}`).not.toContain(FIRST_AWS_CALL);
    }, 120_000);
  });

  test('--bootstrap runs it on an account that is up to date, without the read', () => {
    const r = run({ config: saved, bootstrap: 'force', accountBootstrap: '34' });
    expect(r.status).toBe(0);
    expect(reads(r)).toEqual([]);
    expect(bootstraps(r)).toHaveLength(1);
    expect(deploys(r)).toHaveLength(1);
  });

  test('--skip-bootstrap neither reads nor runs it, on an account that has none', () => {
    const r = run({ config: saved, accountBootstrap: 'missing' });
    expect(r.status).toBe(0);
    expect(reads(r)).toEqual([]);
    expect(r.calls.filter((c) => c.includes('cdk bootstrap'))).toEqual([]);
    expect(deploys(r)).toHaveLength(1);
  });

  test('the commands printed at the end name --skip-bootstrap only when this run had it', () => {
    const line = (r: Run) => r.out.split('\n').find((l) => l.includes('Redeploy (settings')) ?? '';
    expect(line(run({ config: saved, bootstrap: 'check', accountBootstrap: '34' }))).toMatch(/\.\/deploy\.sh --region us-east-1 /);
    expect(line(run({ config: saved }))).toMatch(/\.\/deploy\.sh --skip-bootstrap --region us-east-1 /);
  });

  test('--bootstrap and --skip-bootstrap exclude each other', () => {
    const r = run({ config: saved, args: ['--bootstrap'] });
    expect(r.status).not.toBe(0);
    expect(r.out).toContain('exclude each other');
    expect(r.calls).toEqual([]);
  });

  test('the guide and the help name what the script reads and both flags', () => {
    const guide = fs.readFileSync(path.join(REPO, 'docs', 'AWS_DEPLOYMENT_GUIDE.md'), 'utf-8');
    // The default qualifier and the context key are the script's own words.
    const qualifier = /print\("([a-z0-9]+)"\)/.exec(script)![1];
    expect(script).toContain('"/cdk-bootstrap/$1/version"');
    expect(guide).toContain(`/cdk-bootstrap/${qualifier}/version`);
    const key = /KEY = "([^"]+)"/.exec(script)![1];
    expect(guide).toContain(key);
    const help = run({ args: ['--help'] }).out;
    for (const flag of ['--bootstrap', '--skip-bootstrap']) {
      expect(guide).toContain(`\`${flag}\``);
      expect(help).toMatch(new RegExp(`^  ${flag} `, 'm'));
    }
    expect(guide).not.toContain('bootstraps the target account/region unless skipped');
  });
});

describe('deploy.sh reads VPC Block Public Access before it makes anything', () => {
  const saved = { openWebuiImage: DIGEST, appHost: HOST };
  const VPC = 'vpc-0123456789abcdef0';
  const EXCLUSION = 'vpcbpa-exclude-0123456789abcdef0';
  const script = fs.readFileSync(path.join(REPO, 'deploy.sh'), 'utf-8');
  const modeReads = (r: Run) => r.calls.filter((c) => c.includes('describe-vpc-block-public-access-options'));
  const exclusionReads = (r: Run) => r.calls.filter((c) => c.includes('describe-vpc-block-public-access-exclusions'));
  /** Nothing was written or made: no config file, no install, no bootstrap, no deploy.
   *  (The preflight's read of the pinned CDK version is the one npx call before the check.) */
  const nothingMade = (r: Run) => {
    expect(r.calls.filter((c) => !c.startsWith('aws ') && c !== 'npx --no-install cdk --version')).toEqual([]);
    expect(r.calls.filter((c) => /cloudformation (create|update|delete)|ecr |s3 /.test(c))).toEqual([]);
    expect(fs.existsSync(path.join(r.dir, 'infra', 'deploy.config.json'))).toBe(false);
  };
  const subnetReads = (r: Run) => r.calls.filter((c) => c.includes('describe-subnets'));
  // The two private subnets of the network stack, and a line of the exclusions' read.
  const SUBNETS = ['subnet-0aaaaaaaaaaaaaaa1', 'subnet-0bbbbbbbbbbbbbbb2'];
  const exclusion = (id: string, of: string, state = 'create-complete') =>
    `${id}\tarn:aws:ec2:us-east-1:111111111111:${of.startsWith('vpc-') ? 'vpc' : 'subnet'}/${of}\t${state}`;
  const BOTH = SUBNETS.map((subnet, i) => exclusion(`vpcbpa-exclude-0123456789abcde${i}0`, subnet));
  /** The block is on, the network stack is there: its VPC and its two private subnets. */
  const on = { STUB_VPC_BPA: 'block-ingress', STUB_VPC: VPC, STUB_SUBNETS: SUBNETS.join('\t') };
  const ERROR_TEXT = "You can't update an endpoint group that has endpoints in a subnet with Block Public Access enabled";

  test('off: one read, in the deployment\'s Region, before anything else is made, and the deploy goes on', () => {
    const r = run({ config: saved, bootstrap: 'check' });
    expect(r.status).toBe(0);
    expect(modeReads(r)).toHaveLength(1);
    expect(modeReads(r)[0]).toContain('--region us-east-1');
    expect(r.out).toContain('VPC Block Public Access is off');
    // Only the mode is read: nothing asks for the VPC or for exclusions.
    expect(r.calls.filter((c) => c.includes('describe-vpcs'))).toEqual([]);
    expect(exclusionReads(r)).toEqual([]);
    const at = r.calls.indexOf(modeReads(r)[0]);
    for (const made of ['npm ci', 'npx cdk bootstrap aws://', 'npx cdk deploy']) {
      const first = r.calls.findIndex((c) => c.startsWith(made));
      expect(first).toBeGreaterThan(at);
    }
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toContain('--all');
  });

  test.each(['block-ingress', 'block-bidirectional'])('%s and no network stack yet: stops before anything is made and says what would fail and what to do', (mode) => {
    const r = run({ args: ['--image', DIGEST], extraEnv: { STUB_VPC_BPA: mode } });
    expect(r.status).toBe(1);
    nothingMade(r);
    expect(r.out).toContain(`InternetGatewayBlockMode: ${mode}`);
    expect(r.out).toContain('OpenWebUI-Compute, the last stack');
    expect(r.out).toContain('CloudFront VPC origin');
    expect(r.out).toContain(ERROR_TEXT);
    expect(r.out).toContain('There is no OpenWebUI-Network yet');
    expect(r.out).toContain('--network-only');
    expect(r.out).toContain('create-vpc-block-public-access-exclusion');
    expect(r.out).toContain('--internet-gateway-exclusion-mode allow-bidirectional');
    expect(r.out).toContain('--ignore-vpc-block-public-access');
    expect(r.out).not.toContain('Deployment Summary');
    // The command the steps give: each private subnet under block-ingress, as measured; the VPC under
    // block-bidirectional, where the NAT gateways in the public subnets are blocked too (AWS's statement).
    expect(r.out).toContain(mode === 'block-ingress' ? '--subnet-id <a private subnet>' : '--vpc-id <the VPC>');
    expect(r.out).not.toContain(mode === 'block-ingress' ? '--vpc-id' : '--subnet-id');
    expect(r.out).toContain('prints the VPC and');
    // With no VPC there is no exclusion or subnet to look for.
    expect(exclusionReads(r)).toEqual([]);
    expect(subnetReads(r)).toEqual([]);
  });

  test('on, and the account may not make exclusions: says so, and offers no exclusion', () => {
    const r = run({ config: saved, extraEnv: { STUB_VPC_BPA: 'block-ingress', STUB_VPC_BPA_EXCLUSIONS: 'not-allowed' } });
    expect(r.status).toBe(1);
    expect(deploys(r)).toEqual([]);
    expect(r.out).toContain('ExclusionsAllowed: not-allowed');
    expect(r.out).toContain('an account or Region where the mode is off');
    expect(r.out).not.toContain('create-vpc-block-public-access-exclusion');
    expect(r.out).not.toContain('with --network-only added');
  });

  test('block-ingress, the network stack is there and nothing is excluded: stops and names each private subnet in a command', () => {
    const r = run({ config: saved, extraEnv: on });
    expect(r.status).toBe(1);
    expect(deploys(r)).toEqual([]);
    expect(r.calls.filter((c) => c.includes('describe-vpcs'))[0]).toContain('Name=tag:aws:cloudformation:stack-name,Values=OpenWebUI-Network');
    // One read of the exclusions, whatever they name: the script matches them to the VPC and the subnets.
    expect(exclusionReads(r)).toHaveLength(1);
    expect(exclusionReads(r)[0]).toContain("InternetGatewayExclusionMode=='allow-bidirectional'");
    expect(exclusionReads(r)[0]).toContain('[ExclusionId,ResourceArn,State]');
    // The private subnets of this deployment's network stack, in its VPC.
    expect(subnetReads(r)).toHaveLength(1);
    for (const filter of [`Name=vpc-id,Values=${VPC}`, 'Name=tag:aws:cloudformation:stack-name,Values=OpenWebUI-Network',
      'Name=tag:aws-cdk:subnet-type,Values=Private']) {
      expect(subnetReads(r)[0]).toContain(filter);
    }
    expect(r.out).toContain(`The deployment's VPC ${VPC} holds no finished allow-bidirectional exclusion, and of its private subnets`);
    expect(r.out).toContain(`(${SUBNETS.join(' ')}) these hold none either: ${SUBNETS.join(' ')}.`);
    for (const subnet of SUBNETS) {
      expect(r.out).toContain(`--subnet-id ${subnet} --internet-gateway-exclusion-mode allow-bidirectional`);
    }
    expect(r.out).not.toContain('--vpc-id');
    expect(r.out).not.toContain('with --network-only added');
  });

  test('each private subnet is excluded, the VPC is not: goes on without a flag, and says what one run measured', () => {
    // What the measured run had: two exclusions, one for each private subnet. Others in the Region do not matter.
    const r = run({
      config: saved,
      extraEnv: { ...on, STUB_EXCLUSIONS: [exclusion('vpcbpa-exclude-0ccccccccccccccc3', 'subnet-0dddddddddddddd04'), ...BOTH].join('\n') },
    });
    expect(r.status).toBe(0);
    expect(r.out).toContain(`Each private subnet of the deployment's VPC ${VPC} is excluded from it (allow-bidirectional: ${SUBNETS.join(' ')}): going on.`);
    // The same run, with the same dates, as the guide gives it; and not as a run of this check.
    expect(r.out).toContain('Measured in one run of this sample (us-east-1, 2026-12-14 to 15, block-ingress)');
    expect(r.out).toContain('made its exclusions beside the deploy, not after this check');
    expect(r.out).not.toContain('--ignore-vpc-block-public-access');
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toContain('--all');
  });

  test('one private subnet of the two is excluded: stops, and the command names the other alone', () => {
    const r = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: BOTH[0] } });
    expect(r.status).toBe(1);
    expect(deploys(r)).toEqual([]);
    expect(r.out).toContain(`these hold none either: ${SUBNETS[1]}.`);
    expect(r.out).toContain(`--subnet-id ${SUBNETS[1]} --internet-gateway-exclusion-mode`);
    expect(r.out).not.toContain(`--subnet-id ${SUBNETS[0]}`);
  });

  test('an exclusion of another VPC\'s subnet, or of a public subnet here, is not one of the load balancer\'s', () => {
    const r = run({
      config: saved,
      extraEnv: { ...on, STUB_EXCLUSIONS: [exclusion(EXCLUSION, 'subnet-0eeeeeeeeeeeeeee5'), exclusion('vpcbpa-exclude-0ccccccccccccccc3', 'vpc-0fffffffffffffff6')].join('\n') },
    });
    expect(r.status).toBe(1);
    expect(r.out).toContain(`these hold none either: ${SUBNETS.join(' ')}.`);
  });

  test('the deployment\'s VPC is excluded: goes on, and says that this is AWS\'s statement, not measured', () => {
    const r = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: exclusion(EXCLUSION, VPC) } });
    expect(r.status).toBe(0);
    expect(r.out).toContain(`The deployment's VPC ${VPC} is excluded from it (${EXCLUSION}, allow-bidirectional)`);
    expect(r.out).toContain('has not measured it');
    // The VPC's exclusion covers its subnets: they are not read.
    expect(subnetReads(r)).toEqual([]);
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toContain('--all');
  });

  test.each(['create-in-progress', 'update-in-progress'])('the VPC\'s exclusion is still being made (%s): says so with its id, prints no create command, and stops', (state) => {
    const r = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: exclusion(EXCLUSION, VPC, state) } });
    expect(r.status).toBe(1);
    expect(deploys(r)).toEqual([]);
    expect(r.out).toContain(`An exclusion this check accepts is still being made: ${EXCLUSION} (${state}) of the VPC ${VPC}.`);
    expect(r.out).not.toContain('create-vpc-block-public-access-exclusion');
    expect(r.out).not.toContain('holds no finished');
    expect(r.out).toContain('Run this command again as it is once the State below reads create-complete');
    expect(r.out).toContain(`--exclusion-ids ${EXCLUSION} `);
    expect(r.out).toContain('To deploy as things are: --ignore-vpc-block-public-access');
    const go = run({ config: saved, args: ['--ignore-vpc-block-public-access'], extraEnv: { ...on, STUB_EXCLUSIONS: exclusion(EXCLUSION, VPC, state) } });
    expect(go.status).toBe(0);
    expect(go.out).toContain(`still being made: ${EXCLUSION} (${state})`);
    expect(deploys(go)).toHaveLength(1);
  });

  test.each(['create-in-progress', 'update-in-progress'])('a private subnet\'s exclusion is still being made (%s): says so with its id, prints no create command, and stops', (state) => {
    const second = 'vpcbpa-exclude-0bbbbbbbbbbbbbbb2';
    const listing = [BOTH[0], exclusion(second, SUBNETS[1], state)].join('\n');
    const r = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: listing } });
    expect(r.status).toBe(1);
    expect(deploys(r)).toEqual([]);
    expect(r.out).toContain(`An exclusion this check accepts is still being made: ${second} (${state}) of the subnet ${SUBNETS[1]}.`);
    expect(r.out).not.toContain('create-vpc-block-public-access-exclusion');
    expect(r.out).toContain(`--exclusion-ids ${second} `);
    // Both still being made: both ids, in the one read the script gives.
    const both = run({
      config: saved,
      extraEnv: { ...on, STUB_EXCLUSIONS: [exclusion(EXCLUSION, SUBNETS[0], state), exclusion(second, SUBNETS[1], state)].join('\n') },
    });
    expect(both.status).toBe(1);
    expect(both.out).toContain(`--exclusion-ids ${EXCLUSION} ${second} `);
    expect(both.out).not.toContain('create-vpc-block-public-access-exclusion');
    const go = run({ config: saved, args: ['--ignore-vpc-block-public-access'], extraEnv: { ...on, STUB_EXCLUSIONS: listing } });
    expect(go.status).toBe(0);
    expect(deploys(go)).toHaveLength(1);
  });

  test('one private subnet\'s exclusion is being made and the other has none: the command is for the other alone', () => {
    const r = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: exclusion(EXCLUSION, SUBNETS[0], 'create-in-progress') } });
    expect(r.status).toBe(1);
    expect(r.out).toContain(`these hold none either: ${SUBNETS[1]}.`);
    expect(r.out).toContain(`Still being made: ${EXCLUSION} (create-in-progress) of the subnet ${SUBNETS[0]}.`);
    expect(r.out).toContain(`--subnet-id ${SUBNETS[1]} --internet-gateway-exclusion-mode`);
    expect(r.out).not.toContain(`--subnet-id ${SUBNETS[0]}`);
  });

  test.each(['create-failed', 'update-failed', 'delete-in-progress', 'delete-complete', 'disable-in-progress', 'disable-complete'])(
    'an exclusion that failed or is going (%s) counts as none: the message and the commands of no exclusion', (state) => {
      const listing = [exclusion(EXCLUSION, VPC, state), ...SUBNETS.map((subnet, i) => exclusion(`vpcbpa-exclude-0aaaaaaaaaaaaaaa${i}`, subnet, state))].join('\n');
      const r = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: listing } });
      expect(r.status).toBe(1);
      expect(deploys(r)).toEqual([]);
      expect(r.out).toContain(`these hold none either: ${SUBNETS.join(' ')}.`);
      expect(r.out).not.toContain('still being made');
      expect(r.out).not.toContain('Still being made');
      for (const subnet of SUBNETS) expect(r.out).toContain(`--subnet-id ${subnet} --internet-gateway-exclusion-mode allow-bidirectional`);
    });

  test('a finished exclusion beside a failed one of the same subnet is the one that counts', () => {
    const listing = [exclusion('vpcbpa-exclude-0ccccccccccccccc3', SUBNETS[0], 'delete-complete'), ...BOTH].join('\n');
    expect(run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: listing } }).status).toBe(0);
  });

  test('the states the script tells apart are those of the Amazon EC2 API reference', () => {
    // VpcBlockPublicAccessExclusion, "state" (API version 2016-11-15).
    const states = ['create-in-progress', 'create-complete', 'create-failed', 'update-in-progress', 'update-complete',
      'update-failed', 'delete-in-progress', 'delete-complete', 'disable-in-progress', 'disable-complete'];
    expect(script.replace(/\n# /g, ' ')).toContain(states.join(' | '));
    expect(script).toContain('create-complete|update-complete) echo "done $id"');
    expect(script).toContain('create-in-progress|update-in-progress)');
    const r = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: BOTH.map((line) => line.replace('create-complete', 'update-complete')).join('\n') } });
    expect(r.status).toBe(0);
  });

  test('block-bidirectional: the command is the VPC\'s, with AWS\'s reason; excluded private subnets go on with a warning', () => {
    const bidirectional = { ...on, STUB_VPC_BPA: 'block-bidirectional' };
    const r = run({ config: saved, extraEnv: bidirectional });
    expect(r.status).toBe(1);
    expect(r.out).toContain(`--vpc-id ${VPC} --internet-gateway-exclusion-mode allow-bidirectional`);
    expect(r.out).not.toContain('--subnet-id');
    expect(r.out).toContain('block-bidirectional also blocks the NAT');
    expect(r.out).toContain('This sample has measured neither under block-bidirectional');
    const excluded = run({ config: saved, extraEnv: { ...bidirectional, STUB_EXCLUSIONS: BOTH.join('\n') } });
    expect(excluded.status).toBe(0);
    expect(excluded.out).toContain('Not measured under block-bidirectional');
    expect(excluded.out).not.toContain('Measured in one run');
    expect(deploys(excluded)).toHaveLength(1);
  });

  test('no private subnet of the network stack is found in its VPC: says so, and the command is the VPC\'s', () => {
    const r = run({ config: saved, extraEnv: { ...on, STUB_SUBNETS: '' } });
    expect(r.status).toBe(1);
    expect(r.out).toContain('no private subnet of');
    expect(r.out).toContain('OpenWebUI-Network was found in it (tag aws-cdk:subnet-type = Private)');
    expect(r.out).toContain(`--vpc-id ${VPC} --internet-gateway-exclusion-mode allow-bidirectional`);
  });

  test('a named environment looks for its own network stack and its subnets', () => {
    const named = { args: ['--environment', 'dev'], config: { devOpenWebuiImage: DIGEST, devAppHost: HOST }, stubOutputs: outputs('OpenWebUI-Dev-') };
    const r = run({ ...named, extraEnv: { ...on, STUB_EXCLUSIONS: BOTH.join('\n') } });
    expect(r.status).toBe(0);
    expect(r.calls.filter((c) => c.includes('describe-vpcs'))[0]).toContain('Values=OpenWebUI-Dev-Network');
    expect(subnetReads(r)[0]).toContain('Name=tag:aws:cloudformation:stack-name,Values=OpenWebUI-Dev-Network');
  });

  test('on, and the VPC, the exclusions or the subnets cannot be read: stops and names the action that was refused', () => {
    const refused: [string, Record<string, string>][] = [
      ['ec2:DescribeVpcs', { STUB_VPC: 'denied' }],
      ['ec2:DescribeVpcBlockPublicAccessExclusions', { STUB_VPC: VPC, STUB_EXCLUSIONS: 'denied' }],
      ['ec2:DescribeSubnets', { STUB_VPC: VPC, STUB_SUBNETS: 'denied' }],
    ];
    for (const [action, env] of refused) {
      const r = run({ config: saved, extraEnv: { STUB_VPC_BPA: 'block-ingress', ...env } });
      expect(r.status).toBe(1);
      expect(deploys(r)).toEqual([]);
      expect(r.out).toContain(`could not be read (${action} refused;`);
      expect(r.out).toContain('ec2:DescribeVpcs, ec2:DescribeSubnets and ec2:DescribeVpcBlockPublicAccessExclusions');
      // What it offers is a way out of this state, not steps that end at the same stop.
      expect(r.out).toContain('as an identity that may read them');
      expect(r.out).not.toContain('Run this command again as it is');
      expect(r.out).toContain('--subnet-id <a private subnet');
      expect(r.out).toContain('--ignore-vpc-block-public-access');
      const go = run({ config: saved, args: ['--ignore-vpc-block-public-access'], extraEnv: { STUB_VPC_BPA: 'block-ingress', ...env } });
      expect(go.status).toBe(0);
      expect(deploys(go)).toHaveLength(1);
    }
    // The subnets are not needed, and so not missed, where the VPC itself is excluded.
    const covered = run({ config: saved, extraEnv: { ...on, STUB_SUBNETS: 'denied', STUB_EXCLUSIONS: exclusion(EXCLUSION, VPC) } });
    expect(covered.status).toBe(0);
  });

  test('a read is refused where the VPC is known: the command names it, and nothing sends the reader to --network-only', () => {
    const r = run({ config: saved, extraEnv: { ...on, STUB_SUBNETS: 'denied' } });
    expect(r.status).toBe(1);
    expect(r.out).toContain(`--subnet-id <a private subnet of ${VPC}>`);
    expect(r.out).not.toContain('--network-only makes it');
    // Under block-bidirectional the command is the VPC's, with its id and AWS's reason.
    const bidirectional = run({ config: saved, extraEnv: { ...on, STUB_VPC_BPA: 'block-bidirectional', STUB_EXCLUSIONS: 'denied' } });
    expect(bidirectional.status).toBe(1);
    expect(bidirectional.out).toContain(`--vpc-id ${VPC} --internet-gateway-exclusion-mode allow-bidirectional`);
    expect(bidirectional.out).toContain('block-bidirectional also blocks the NAT');
    // No VPC could be read at all: the placeholder, and the way to make the network.
    const unknown = run({ config: saved, extraEnv: { STUB_VPC_BPA: 'block-bidirectional', STUB_VPC: 'denied' } });
    expect(unknown.out).toContain('--vpc-id <the VPC>');
    expect(unknown.out).toContain('--network-only makes it');
    // An account that may not make exclusions is not given the command to make one.
    const forbidden = run({ config: saved, extraEnv: { ...on, STUB_SUBNETS: 'denied', STUB_VPC_BPA_EXCLUSIONS: 'not-allowed' } });
    expect(forbidden.status).toBe(1);
    expect(forbidden.out).toContain('ExclusionsAllowed: not-allowed');
    expect(forbidden.out).not.toContain('create-vpc-block-public-access-exclusion');
  });

  test('the VPC\'s exclusion is being made and the subnets cannot be read: still the wait, with its id, and no create command', () => {
    const pending = exclusion(EXCLUSION, VPC, 'create-in-progress');
    const r = run({ config: saved, extraEnv: { ...on, STUB_SUBNETS: 'denied', STUB_EXCLUSIONS: pending } });
    expect(r.status).toBe(1);
    expect(r.out).toContain(`An exclusion this check accepts is still being made: ${EXCLUSION} (create-in-progress) of the VPC ${VPC}.`);
    expect(r.out).not.toContain('create-vpc-block-public-access-exclusion');
    expect(r.out).toContain(`--exclusion-ids ${EXCLUSION} `);
    // The same where the account may make no more exclusions: one is on its way already.
    const forbidden = run({ config: saved, extraEnv: { ...on, STUB_VPC_BPA_EXCLUSIONS: 'not-allowed', STUB_EXCLUSIONS: pending } });
    expect(forbidden.status).toBe(1);
    expect(forbidden.out).toContain('still being made');
    // And the finished exclusions of both private subnets are enough beside it.
    const covered = run({ config: saved, extraEnv: { ...on, STUB_EXCLUSIONS: [pending, ...BOTH].join('\n') } });
    expect(covered.status).toBe(0);
    expect(covered.out).toContain('Each private subnet of the deployment\'s VPC');
  });

  test('--network-only where the account may not make exclusions: goes on and says the VPC cannot be excluded', () => {
    const r = run({ config: saved, args: ['--network-only'], extraEnv: { STUB_VPC_BPA: 'block-bidirectional', STUB_VPC_BPA_EXCLUSIONS: 'not-allowed' } });
    expect(r.status).toBe(0);
    expect(r.out).toContain('ExclusionsAllowed: not-allowed');
    expect(r.out).toContain('under block-bidirectional this sample has not measured');
    expect(deploys(r)).toHaveLength(1);
  });

  test('--ignore-vpc-block-public-access: says what will fail and goes on', () => {
    const r = run({ config: saved, args: ['--ignore-vpc-block-public-access'], extraEnv: { STUB_VPC_BPA: 'block-ingress' } });
    expect(r.status).toBe(0);
    expect(r.out).toContain('InternetGatewayBlockMode: block-ingress');
    expect(r.out).toContain('OpenWebUI-Compute, the last stack');
    expect(r.out).toContain('--ignore-vpc-block-public-access: going on.');
    expect(r.out).not.toContain('What you can do');
    expect(deploys(r)).toHaveLength(1);
  });

  test('.env cannot say to go on, nor to deploy the network alone: both are flags only', () => {
    const r = run({ config: saved, env: 'IGNORE_VPC_BPA=true\nNETWORK_ONLY=true\n', extraEnv: { STUB_VPC_BPA: 'block-ingress' } });
    expect(r.status).toBe(1);
    expect(deploys(r)).toEqual([]);
    const off = run({ config: saved, env: 'NETWORK_ONLY=true\n' });
    expect(off.status).toBe(0);
    expect(deploys(off)[0]).toContain('--all');
  });

  test.each([
    ['refused', 'denied'],
    ['unknown to the AWS CLI', 'unknown'],
    ['answered with a mode the script does not know', 'None'],
  ])('the read is %s: says it could not read and goes on', (_name, answer) => {
    const r = run({ config: saved, extraEnv: { STUB_VPC_BPA: answer } });
    expect(r.status).toBe(0);
    expect(modeReads(r)).toHaveLength(1);
    expect(r.out).toContain('going on without the check');
    expect(r.out).toContain('OpenWebUI-Compute fails at its CloudFront VPC origin');
    expect(r.out).not.toContain('VPC Block Public Access is off');
    expect(r.calls.filter((c) => c.includes('describe-vpcs'))).toEqual([]);
    expect(deploys(r)).toHaveLength(1);
  });

  test('--network-only under the block: deploys the network stack alone, once, with the deploy\'s input, and names the VPC and its private subnets', () => {
    const r = run({
      args: ['--network-only', '--image', DIGEST], extraEnv: { STUB_VPC_BPA: 'block-ingress' },
      stubOutputs: JSON.stringify({ 'OpenWebUI-Network': { VpcId: VPC, PrivateSubnetIds: SUBNETS.join(',') } }),
    });
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toMatch(/^npx cdk deploy OpenWebUI-Network /);
    expect(deploys(r)[0]).not.toContain('--all');
    expect(deploys(r)[0]).toContain(`-c openWebuiImage=${DIGEST}`);
    expect(deploys(r)[0]).toContain('-c appHostPending=true');
    expect(r.out).toContain(VPC);
    // The subnets to have excluded, beside the VPC: from the stack's own output.
    expect(r.out).toMatch(new RegExp(`Private subnets:.*${SUBNETS.join(',')}`));
    expect(r.out).toContain('have each of these private subnets');
    expect(r.out).toContain('Then run the same command without --network-only');
    expect(r.out).not.toContain('Deployment Complete');
    // No address was made, so none is saved, and the block is not asked about twice.
    expect(r.config.appHost).toBeUndefined();
    expect(r.calls.filter((c) => c.includes('describe-vpcs'))).toEqual([]);
    expect(subnetReads(r)).toEqual([]);
    const at = r.calls.indexOf(deploys(r)[0]);
    expect(r.calls.slice(at + 1).filter((c) => c.startsWith('aws '))).toEqual([]);
    // Under block-bidirectional the ending asks for what the stop asked for: the VPC.
    const bidirectional = run({
      args: ['--network-only', '--image', DIGEST], extraEnv: { STUB_VPC_BPA: 'block-bidirectional' },
      stubOutputs: JSON.stringify({ 'OpenWebUI-Network': { VpcId: VPC, PrivateSubnetIds: SUBNETS.join(',') } }),
    });
    expect(bidirectional.status).toBe(0);
    expect(bidirectional.out).toContain('have the VPC excluded');
    expect(bidirectional.out).not.toContain('have each of these private subnets');
  });

  test('--network-only with a named environment deploys that environment\'s network stack', () => {
    const r = run({
      args: ['--network-only', '--environment', 'prod', '--image', DIGEST],
      stubOutputs: JSON.stringify({ 'OpenWebUI-Prod-Network': { VpcId: VPC } }),
    });
    expect(r.status).toBe(0);
    expect(deploys(r)).toHaveLength(1);
    expect(deploys(r)[0]).toMatch(/^npx cdk deploy OpenWebUI-Prod-Network /);
    expect(r.out).toContain(VPC);
  });

  test('a --network-only deploy that fails stops with its status', () => {
    const r = run({ args: ['--network-only', '--image', DIGEST], deployRc: 1 });
    expect(r.status).not.toBe(0);
    expect(r.out).not.toContain('Network deployed');
  });

  test('the network stack the script names has the two outputs it prints, and depends on no other stack', () => {
    // That PrivateSubnetIds names the load balancer's subnets is held by test/network.test.ts.
    const network = fs.readFileSync(path.join(REPO, 'infra', 'lib', 'network-stack.ts'), 'utf-8');
    expect(network).toMatch(/new cdk\.CfnOutput\(this, 'VpcId'/);
    expect(network).toMatch(/new cdk\.CfnOutput\(this, 'PrivateSubnetIds'/);
    expect(script).toContain('"${STACK_PREFIX}Network" "PrivateSubnetIds"');
    const app = fs.readFileSync(path.join(REPO, 'infra', 'bin', 'app.ts'), 'utf-8');
    expect(app).toContain('new NetworkStack(app, `${prefix}Network`');
    expect(app).not.toMatch(/networkStack\.addDependency/);
  });

  test('the guide and the help name the read, the error, both flags and the exclusion', () => {
    const guide = fs.readFileSync(path.join(REPO, 'docs', 'AWS_DEPLOYMENT_GUIDE.md'), 'utf-8');
    const flat = guide.replace(/\s+/g, ' ');
    expect(script).toContain('ec2 describe-vpc-block-public-access-options');
    expect(guide).toContain('aws ec2 describe-vpc-block-public-access-options');
    expect(flat).toContain(ERROR_TEXT);
    expect(script).toContain(ERROR_TEXT);
    const help = run({ args: ['--help'] }).out;
    for (const flag of ['--network-only', '--ignore-vpc-block-public-access']) {
      expect(guide).toContain(`\`${flag}\``);
      expect(help).toMatch(new RegExp(`^  ${flag}( |$)`, 'm'));
    }
    const section = /\n### VPC Block Public Access\n([\s\S]*?)\n### /.exec(guide)?.[1] ?? '';
    for (const action of ['ec2:DescribeVpcBlockPublicAccessOptions', 'ec2:DescribeVpcs', 'ec2:DescribeSubnets',
      'ec2:DescribeVpcBlockPublicAccessExclusions']) {
      expect(section).toContain(`\`${action}\``);
    }
    expect(guide).toContain('--internet-gateway-exclusion-mode allow-bidirectional');
    // The steps give the exclusion that was measured, one for each private subnet, found as the script
    // finds them; the whole VPC is the other way, and AWS's statement.
    const steps = section.slice(0, section.indexOf('**An exclusion for the whole VPC**'));
    expect(steps).toContain('--subnet-id subnet-XXXXXXXXXXXXXXXXX');
    expect(steps).not.toContain('--vpc-id');
    expect(steps).toContain('"Name=tag:aws-cdk:subnet-type,Values=Private"');
    expect(script).toContain('"Name=tag:aws-cdk:subnet-type,Values=Private"');
    expect(section).toContain('`--vpc-id vpc-XXXXXXXXXXXXXXXXX`');
    const sectionFlat = section.replace(/\s+/g, ' ');
    expect(sectionFlat).toContain("That is AWS's statement: it is not measured with this sample");
    // What one run measured, and what it did not exercise.
    expect(sectionFlat).toContain('Measured, in one run (us-east-1, 2026-12-14 to 15, `block-ingress`');
    expect(sectionFlat).toContain('two `allow-bidirectional` exclusions, one for each private subnet of `OpenWebUI-Network`');
    expect(sectionFlat).toContain('What that run did not exercise');
    expect(sectionFlat).toContain('Not measured: `block-bidirectional`');
    expect(sectionFlat).toContain('Not measured: an `allow-egress` exclusion');
    // The states the guide names for an exclusion still being made are the script's.
    for (const state of ['create-in-progress', 'update-in-progress']) expect(section).toContain(`\`${state}\``);
    // A public sample: no account, no resource of the run, no link to where it was recorded.
    expect(section).not.toMatch(/\b\d{12}\b/);
    expect(section).not.toMatch(/\b(vpc|subnet|vpcbpa-exclude)-[0-9a-f]{8,}\b/);
    const guardDuty = /\n### Amazon GuardDuty Runtime Monitoring\n([\s\S]*?)\n### /.exec(guide)?.[1] ?? '';
    expect(guardDuty.replace(/\s+/g, ' ')).toContain('**Measured**, in one run (us-east-1, 2026-12-15');
    expect(guardDuty).not.toMatch(/\b\d{12}\b/);
    expect(guardDuty).not.toMatch(/\b(vpc|subnet|vpce|sg)-[0-9a-f]{8,}\b/);
    // The section the script's messages send the reader to.
    expect(guide).toMatch(/^### VPC Block Public Access$/m);
    expect(script).toContain('docs/AWS_DEPLOYMENT_GUIDE.md, "VPC Block Public Access"');
  });
});

describe('scripts/set-quota.sh shows what the admin API answered', () => {
  // The real curl, kept to this machine: no proxy, and no ~/.curlrc of the person running the tests.
  const CURL_ENV = {
    ...process.env, NO_PROXY: '127.0.0.1', no_proxy: '127.0.0.1',
    HOME: fs.mkdtempSync(path.join(os.tmpdir(), 'set-quota-')),
  };
  // Stands for the admin API: answers every request with the status and body given.
  async function quota(status: number, body: string, args: string[]) {
    const seen: { method?: string; url?: string; auth?: string; sent: string }[] = [];
    const server = http.createServer((req, res) => {
      let sent = '';
      req.on('data', (d) => { sent += d; });
      req.on('end', () => {
        seen.push({ method: req.method, url: req.url, auth: req.headers.authorization, sent });
        res.writeHead(status, { 'Content-Type': 'application/json' });
        res.end(body);
      });
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    const { port } = server.address() as { port: number };
    try {
      return await new Promise<{ code: number | null; stdout: string; stderr: string; seen: typeof seen }>((resolve) => {
        const child = spawn('bash', [path.join(REPO, 'scripts', 'set-quota.sh'), ...args,
          '--api', `http://127.0.0.1:${port}`, '--token', 'stand-in-token'], { env: CURL_ENV });
        let stdout = ''; let stderr = '';
        child.stdout.on('data', (d) => { stdout += d; });
        child.stderr.on('data', (d) => { stderr += d; });
        child.on('close', (code) => resolve({ code, stdout, stderr, seen }));
      });
    } finally {
      server.close();
    }
  }
  const CALLS: [string, string[], string, string, string][] = [
    ['policy (write)', ['policy', 'GROUP#power-users', '--hard', '25'], 'PUT', '/policy/GROUP%23power-users', '{"hard_limit_usd": 25}'],
    ['policy (read)', ['policy', 'DEFAULT'], 'GET', '/policy/DEFAULT', ''],
    ['usage', ['usage', 'sub-1', '--window', '2026-01'], 'GET', '/usage/sub-1?window=2026-01', ''],
    ['override', ['override', 'sub-1', '--hard', '20'], 'POST', '/override', '{"sub": "sub-1", "hard_limit_usd": 20}'],
    ['reset', ['reset', 'sub-1'], 'POST', '/counter-reset', '{"sub": "sub-1"}'],
  ];

  test.each(CALLS)('%s: a 400 that names the field is printed on stderr, and the exit is not 0', async (_n, args, method, url, sent) => {
    const body = '{"error": "hard_limit_usd must be a number"}';
    const r = await quota(400, body, args);
    // The request is the one the script always sent.
    expect(r.seen).toEqual([{ method, url, auth: 'Bearer stand-in-token', sent }]);
    expect(r.code).toBe(22);
    expect(r.stderr).toContain('HTTP 400');
    expect(r.stderr).toContain(body);
    expect(r.stdout).toBe('');
    expect(r.stderr).not.toContain('stand-in-token');
  });

  test.each(CALLS)('%s: a 409 from a busy counter is printed with its estimates_closed', async (_n, args) => {
    const body = '{"error": "counter busy", "estimates_closed": 3}';
    const r = await quota(409, body, args);
    expect(r.code).toBe(22);
    expect(r.stderr).toContain('HTTP 409');
    expect(r.stderr).toContain(body);
    expect(r.stdout).toBe('');
  });

  test.each(CALLS)('%s: a 200 prints the answer on stdout as before, and nothing on stderr', async (_n, args) => {
    const body = '{"ok": true}';
    const r = await quota(200, body, args);
    expect(r.code).toBe(0);
    expect(r.stdout).toBe(`${body}\n`);
    expect(r.stderr).toBe('');
  });

  test('a 500 is printed the same way', async () => {
    const r = await quota(500, '{"message": "Internal Server Error"}', ['usage', 'sub-1']);
    expect(r.code).toBe(22);
    expect(r.stderr).toContain('HTTP 500\n{"message": "Internal Server Error"}');
  });

  test('no answer at all: curl\'s own message and status', async () => {
    // A port that was just open and is closed again.
    const closed = http.createServer();
    await new Promise<void>((resolve) => closed.listen(0, '127.0.0.1', resolve));
    const { port } = closed.address() as { port: number };
    await new Promise((resolve) => closed.close(resolve));
    const r = await new Promise<{ code: number | null; stderr: string }>((resolve) => {
      const child = spawn('bash', [path.join(REPO, 'scripts', 'set-quota.sh'), 'usage', 'sub-1',
        '--api', `http://127.0.0.1:${port}`, '--token', 'stand-in-token'], { env: CURL_ENV });
      let stderr = '';
      child.stderr.on('data', (d) => { stderr += d; });
      child.on('close', (code) => resolve({ code, stderr }));
    });
    expect(r.code).toBe(7);
    expect(r.stderr).toContain('curl');
  });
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

  test('the browser origin list passes as written, its `;` kept', () => {
    const r = settings('CORS_ALLOW_ORIGIN=https://chat.example.com;https://chat.example.org\n');
    expect(r.status).toBe(0);
    expect(JSON.parse(r.stdout)).toEqual({ CORS_ALLOW_ORIGIN: 'https://chat.example.com;https://chat.example.org' });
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

  test('orjson cannot be switched on: ENABLE_ORJSON is the stack\'s, and another value stops', () => {
    // On, the orjson library parses every request body (PYSEC-2026-4403 to 4406).
    for (const value of ['True', 'true', '1']) {
      const r = settings(`WEBUI_NAME=A\nENABLE_ORJSON=${value}\n`);
      expect(r.status).toBe(2);
      expect(r.stdout).toBe('');
      expect(r.stderr).toContain('STOP ENABLE_ORJSON');
    }
    expect(settings('WEBUI_NAME=A\nENABLE_ORJSON=false\n')).toMatchObject({ status: 0, stdout: '{"WEBUI_NAME": "A"}' });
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
