// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The guide's Cleanup section removes a deployment, also one whose first
 * deploy never completed.
 *
 * The section used to run `cdk destroy`, and the CDK CLI builds the
 * application for that too: with no address (a first deploy that failed
 * before deploy.sh could write one, or a new clone) bin/app.ts refused, and
 * nothing was removed. The section now deletes the stacks with CloudFormation
 * and builds nothing.
 *
 * These tests run the section's own commands, as the guide prints them, in an
 * empty directory, against a stand-in for `aws` that keeps a set of stacks.
 * The stand-in cancels the deletion of a stack while another stack still reads
 * one of its exports, as CloudFormation does, and which stack reads which is
 * taken from the templates of the real application (two syntheses: with metering, and without). `npx`,
 * `npm` and `cdk` are stand-ins that fail: the section may not need them.
 */
import { spawnSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { useConsolePlaceholder } from './console-placeholder';
import { OFFLINE_ARGS, Template, synthesize } from './offline';

const REPO = path.join(__dirname, '..', '..');
const GUIDE = fs.readFileSync(path.join(REPO, 'docs', 'AWS_DEPLOYMENT_GUIDE.md'), 'utf-8');

/** The Cleanup section, and its `bash` blocks in the order the guide gives them. */
const SECTION = /\n## Cleanup\n([\s\S]*?)\n## /.exec(GUIDE)?.[1] ?? '';
const BLOCKS = [...SECTION.matchAll(/^( *)```bash\n([\s\S]*?)\n\1```$/gm)]
  .map(([, indent, body]) => body.split('\n').map((line) => line.slice(indent.length)).join('\n'));
const blockWith = (text: string) => {
  const found = BLOCKS.filter((b) => b.includes(text));
  if (found.length !== 1) throw new Error(`expected one Cleanup block with "${text}", found ${found.length}`);
  return found[0];
};

// The values the guide's first block sets, as written.
const PROFILE = 'YOUR_PROFILE';
const REGION = 'YOUR_DEPLOYMENT_REGION';

/**
 * Stands for the AWS CLI. A stack is a file named after it that holds its
 * status. Every CloudFormation call must name the guide's profile and region.
 */
const FAKE_AWS = `#!/bin/bash
echo "aws $*" >> "$FAKE_LOG"
refuse() { echo "fake aws: $1: $ARGS" >&2; exit 97; }
ARGS="$*"
service="$1"; operation="$2"; shift 2
if [ "$service $operation" = "cloudformation wait" ]; then
  [ "$1" = stack-delete-complete ] || refuse "unexpected waiter"
  [ "$#" = 7 ] && [ "$2 $3 $4 $5 $6" = "--profile ${PROFILE} --region ${REGION} --stack-name" ] || refuse "unexpected waiter arguments"
  stack="$7"
  # As the CLI: a stack that is not there has been deleted.
  [ -e "$FAKE_STACKS/$stack" ] || exit 0
  if [ "$(cat "$FAKE_STACKS/$stack")" = DELETE_IN_PROGRESS ]; then rm "$FAKE_STACKS/$stack"; exit 0; fi
  # As the CLI (StackDeleteComplete in its waiters-2.json): these statuses end the wait with
  # an error at once, and any other is polled for an hour.
  case "$(cat "$FAKE_STACKS/$stack")" in
    DELETE_FAILED|CREATE_FAILED|ROLLBACK_FAILED|UPDATE_ROLLBACK_IN_PROGRESS|UPDATE_ROLLBACK_FAILED|UPDATE_ROLLBACK_COMPLETE|UPDATE_COMPLETE) ;;
    *) echo "fake aws: the waiter would not return for an hour: $stack is $(cat "$FAKE_STACKS/$stack")" >&2; exit 98;;
  esac
  echo 'Waiter StackDeleteComplete failed: Waiter encountered a terminal failure state: For expression "Stacks[].StackStatus" we matched expected path: "'"$(cat "$FAKE_STACKS/$stack")"'" at least once' >&2
  exit 255
fi
stack=""; profile=""; region=""; query=""; output=""; unprotect=""
while [ $# -gt 0 ]; do
  case "$1" in
    --stack-name) stack="$2"; shift 2;;
    --profile) profile="$2"; shift 2;;
    --region) region="$2"; shift 2;;
    --query) query="$2"; shift 2;;
    --output) output="$2"; shift 2;;
    --no-enable-termination-protection) unprotect=yes; shift;;
    *) refuse "unexpected option $1";;
  esac
done
[ "$profile" = "${PROFILE}" ] || refuse "not the guide's profile"
if [ "$service $operation" = "sts get-caller-identity" ]; then
  [ "$query $output" = "Account text" ] || refuse "not the guide's query"
  echo 111111111111; exit 0
fi
[ "$service" = cloudformation ] || refuse "unexpected service"
[ "$region" = "${REGION}" ] || refuse "not the guide's region"
missing() {
  echo "An error occurred (ValidationError) when calling the $1 operation: Stack with id $stack does not exist" >&2
  exit 254
}
case "$operation" in
  describe-stacks)
    if [ -z "$stack" ]; then
      [ "$query $output" = 'Stacks[?starts_with(StackName, \`OpenWebUI-\`)].[StackName,StackStatus] table' ] || refuse "not the guide's query"
      for f in "$FAKE_STACKS"/*; do [ -e "$f" ] && printf '%s\\t%s\\n' "$(basename "$f")" "$(cat "$f")"; done
      exit 0
    fi
    [ "$query $output" = 'Stacks[0].[StackName,StackStatus,StackStatusReason] text' ] || refuse "not the guide's query"
    if grep -qx "$stack" "$FAKE_DENIED" 2>/dev/null; then
      echo "An error occurred (AccessDenied) when calling the DescribeStacks operation: not authorized to perform: cloudformation:DescribeStacks" >&2
      exit 254
    fi
    [ -e "$FAKE_STACKS/$stack" ] || missing DescribeStacks
    printf '%s\\t%s\\t%s\\n' "$stack" "$(cat "$FAKE_STACKS/$stack")" "$(cat "$FAKE_REASONS/$stack" 2>/dev/null || echo None)";;
  delete-stack)
    [ -n "$stack" ] || refuse "no stack named"
    # As the service: deleting a stack that is not there succeeds and says nothing.
    [ -e "$FAKE_STACKS/$stack" ] || exit 0
    if grep -qx "$stack" "$FAKE_PROTECTED" 2>/dev/null; then
      echo "An error occurred (ValidationError) when calling the DeleteStack operation: Stack [$stack] cannot be deleted while TerminationProtection is enabled" >&2
      exit 254
    fi
    # As the service, measured on real stacks: while another stack reads one of its exports the
    # deletion is cancelled, the stack keeps its status and the call itself succeeds.
    for reader in $(sed -n "s/^$stack://p" "$FAKE_READERS"); do
      if [ -e "$FAKE_STACKS/$reader" ]; then
        echo "Delete canceled. Cannot delete export $stack:Export as it is in use by $reader." > "$FAKE_REASONS/$stack"
        exit 0
      fi
    done
    # A deletion that runs is left to run (measured: the second call succeeds and changes nothing).
    [ "$(cat "$FAKE_STACKS/$stack")" = DELETE_IN_PROGRESS ] && exit 0
    # A stack with a resource that cannot be deleted ends in DELETE_FAILED.
    status=DELETE_IN_PROGRESS
    grep -qx "$stack" "$FAKE_FAILING" 2>/dev/null && status=DELETE_FAILED
    echo "$status" > "$FAKE_STACKS/$stack";;
  describe-stack-events)
    [ -e "$FAKE_STACKS/$stack" ] || missing DescribeStackEvents
    [ "$query $output" = 'StackEvents[?ResourceStatus==\`DELETE_FAILED\`].[LogicalResourceId,ResourceStatusReason] text' ] || refuse "not the guide's query"
    [ "$(cat "$FAKE_STACKS/$stack")" = DELETE_FAILED ] && printf 'AuroraSecurityGroup75F699F6\\tresource sg-0 has a dependent object\\n'
    exit 0;;
  update-termination-protection)
    # As the CLI: one of --enable-termination-protection and --no-enable-termination-protection is required.
    [ "$unprotect" = yes ] || refuse "neither --enable-termination-protection nor --no-enable-termination-protection"
    [ -e "$FAKE_STACKS/$stack" ] || missing UpdateTerminationProtection
    grep -vx "$stack" "$FAKE_PROTECTED" > "$FAKE_PROTECTED.new"; mv "$FAKE_PROTECTED.new" "$FAKE_PROTECTED";;
  *) refuse "unexpected operation";;
esac
`;
const FAILS = (name: string) => `#!/bin/bash\necho "${name} $*" >> "$FAKE_LOG"\necho "${name} is not there" >&2\nexit 97\n`;

interface Account {
  dir: string;
  /** The stacks that exist, by name: their status. */
  stacks(): Record<string, string>;
  /** Runs these commands in an empty directory, with these lines typed. */
  run(script: string, typed?: string[]): { out: string; calls: string[] };
}

/**
 * An account with these stacks. `readers` says which stacks read from which
 * (a stack's line: `stack:reader reader`).
 */
function account(stacks: Record<string, string>, readers: Record<string, string[]>,
  options: { failing?: string[]; protectedStacks?: string[]; denied?: string[] } = {}): Account {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cleanup-guide-'));
  const bin = path.join(dir, 'bin');
  const stackDir = path.join(dir, 'stacks');
  const reasons = path.join(dir, 'reasons');
  const cwd = path.join(dir, 'empty');
  for (const d of [bin, stackDir, reasons, cwd]) fs.mkdirSync(d);
  fs.writeFileSync(path.join(bin, 'aws'), FAKE_AWS, { mode: 0o755 });
  for (const name of ['npx', 'npm', 'cdk']) fs.writeFileSync(path.join(bin, name), FAILS(name), { mode: 0o755 });
  for (const [name, status] of Object.entries(stacks)) fs.writeFileSync(path.join(stackDir, name), `${status}\n`);
  fs.writeFileSync(path.join(dir, 'readers'),
    Object.entries(readers).map(([stack, r]) => `${stack}:${r.join(' ')}\n`).join(''));
  fs.writeFileSync(path.join(dir, 'failing'), (options.failing ?? []).map((s) => `${s}\n`).join(''));
  fs.writeFileSync(path.join(dir, 'denied'), (options.denied ?? []).map((s) => `${s}\n`).join(''));
  fs.writeFileSync(path.join(dir, 'protected'), (options.protectedStacks ?? []).map((s) => `${s}\n`).join(''));
  const log = path.join(dir, 'log');
  return {
    dir,
    stacks: () => Object.fromEntries(fs.readdirSync(stackDir).sort()
      .map((name) => [name, fs.readFileSync(path.join(stackDir, name), 'utf-8').trim()])),
    run(script, typed = []) {
      fs.writeFileSync(log, '');
      const file = path.join(dir, 'section.sh');
      fs.writeFileSync(file, script);
      const r = spawnSync('bash', [file], {
        cwd,
        input: typed.map((line) => `${line}\n`).join(''),
        encoding: 'utf-8',
        timeout: 60_000,
        env: {
          PATH: `${bin}:${process.env.PATH}`, HOME: cwd,
          FAKE_LOG: log, FAKE_STACKS: stackDir, FAKE_REASONS: reasons, FAKE_READERS: path.join(dir, 'readers'),
          FAKE_FAILING: path.join(dir, 'failing'), FAKE_DENIED: path.join(dir, 'denied'), FAKE_PROTECTED: path.join(dir, 'protected'),
        },
      });
      return { out: `${r.stdout}\n${r.stderr}`, calls: fs.readFileSync(log, 'utf-8').split('\n').filter(Boolean) };
    },
  };
}

const deleted = (calls: string[]) => calls
  .filter((c) => c.startsWith('aws cloudformation delete-stack '))
  .map((c) => /--stack-name (\S+)/.exec(c)![1]);

/** Which stacks read an export of which, from the templates. */
function readersOf(templates: Record<string, Template>): Record<string, string[]> {
  const owner: Record<string, string> = {};
  for (const [stack, template] of Object.entries(templates)) {
    for (const output of Object.values(template.Outputs ?? {})) {
      if (typeof output.Export?.Name === 'string') owner[output.Export.Name] = stack;
    }
  }
  const readers: Record<string, Set<string>> = {};
  for (const [stack, template] of Object.entries(templates)) {
    for (const [, name] of JSON.stringify(template).matchAll(/"Fn::ImportValue":"([^"]+)"/g)) {
      if (!owner[name]) throw new Error(`${stack} imports ${name}, which no stack exports`);
      (readers[owner[name]] ??= new Set()).add(stack);
    }
  }
  return Object.fromEntries(Object.entries(readers).map(([stack, set]) => [stack, [...set].sort()]));
}

describe('the guide\'s Cleanup section', () => {
  useConsolePlaceholder();
  let readers: Record<string, string[]>;
  let withMetering: Record<string, Template>;
  let withoutMetering: Record<string, Template>;
  let synthesized: string[];
  let devReaders: Record<string, string[]>;
  let inventory: string;
  let loop: string;
  let all: string;
  const made: string[] = [];
  const an = (...args: Parameters<typeof account>) => {
    const a = account(...args);
    made.push(a.dir);
    return a;
  };

  beforeAll(() => {
    const s = synthesize([...OFFLINE_ARGS, '-c', 'metering=on']);
    if (s.status !== 0) throw new Error(s.output);
    const off = synthesize(OFFLINE_ARGS);
    if (off.status !== 0) throw new Error(off.output);
    withMetering = s.templates;
    withoutMetering = off.templates;
    readers = readersOf(s.templates);
    synthesized = Object.keys(s.templates);
    devReaders = Object.fromEntries(Object.entries(readers).map(([stack, r]) => [
      stack.replace('OpenWebUI-', 'OpenWebUI-Dev-'), r.map((name) => name.replace('OpenWebUI-', 'OpenWebUI-Dev-')),
    ]));
    inventory = blockWith('sts get-caller-identity');
    loop = blockWith('delete-stack');
    all = `${inventory}\n${loop}\n`;
  }, 480_000);
  afterAll(() => made.forEach((dir) => fs.rmSync(dir, { recursive: true, force: true })));

  const COMPLETE = {
    'OpenWebUI-Network': 'CREATE_COMPLETE', 'OpenWebUI-Data': 'CREATE_COMPLETE', 'OpenWebUI-Auth': 'CREATE_COMPLETE',
    'OpenWebUI-Gateway': 'UPDATE_COMPLETE', 'OpenWebUI-Compute': 'UPDATE_COMPLETE',
  };
  const ORDER = ['OpenWebUI-Compute', 'OpenWebUI-Gateway', 'OpenWebUI-Auth', 'OpenWebUI-Data', 'OpenWebUI-Network'];

  test('the application\'s stacks do read from each other: an order is needed', () => {
    // Compute reads from every other stack, and Data from Network.
    expect(readers['OpenWebUI-Network']).toEqual(expect.arrayContaining(['OpenWebUI-Compute', 'OpenWebUI-Data']));
    for (const stack of ['OpenWebUI-Data', 'OpenWebUI-Auth', 'OpenWebUI-Gateway', 'OpenWebUI-Metering']) {
      expect(readers[stack]).toContain('OpenWebUI-Compute');
    }
    // The loop names every stack the application has, and no other.
    const names = /for name in ([^;]+); do/.exec(loop)![1].split(' ').map((n) => `OpenWebUI-${n}`);
    expect([...names].sort()).toEqual([...synthesized].sort());
    expect(synthesized).toHaveLength(6);
  });

  test('a deployment whose first Compute never completed, no address anywhere, from an empty directory', () => {
    const a = an({ ...COMPLETE, 'OpenWebUI-Gateway': 'CREATE_COMPLETE', 'OpenWebUI-Compute': 'ROLLBACK_COMPLETE' }, readers);
    const r = a.run(all, ORDER);
    expect(a.stacks()).toEqual({});
    expect(deleted(r.calls)).toEqual(ORDER);
    expect(r.out).toContain('OpenWebUI-Compute\tROLLBACK_COMPLETE\tNone');
    // No Metering stack: passed with the service's own words, and not asked about.
    expect(r.out).toContain('Stack with id OpenWebUI-Metering does not exist');
    expect(r.out).not.toContain('Type OpenWebUI-Metering');
    // Nothing is built and nothing is read from a clone.
    expect(r.calls.filter((c) => !c.startsWith('aws '))).toEqual([]);
    expect(r.out).not.toContain('fake aws');
  });

  test('the same when Compute was never created at all', () => {
    const { 'OpenWebUI-Compute': _, ...rest } = COMPLETE;
    const a = an(rest, readers);
    const r = a.run(all, ORDER.slice(1));
    expect(a.stacks()).toEqual({});
    expect(deleted(r.calls)).toEqual(ORDER.slice(1));
  });

  test('a complete deployment with metering: each stack after the stacks that read from it', () => {
    const a = an({ ...COMPLETE, 'OpenWebUI-Metering': 'CREATE_COMPLETE' }, readers);
    const order = ['OpenWebUI-Compute', 'OpenWebUI-Metering', ...ORDER.slice(1)];
    const r = a.run(all, order);
    // A stack deleted before one of its readers would have stayed.
    expect(a.stacks()).toEqual({});
    expect(deleted(r.calls)).toEqual(order);
    // Each deletion is waited for before the next starts.
    const steps = r.calls.filter((c) => / (delete-stack|wait) /.test(c)).map((c) => c.split(' ')[2]);
    expect(steps).toEqual(order.flatMap(() => ['delete-stack', 'wait']));
  });

  test('the stand-in does keep a stack deleted before its reader: the order is what removes them', () => {
    const a = an(COMPLETE, readers);
    const backwards = all.replace('Compute Metering Gateway Auth Data Network', 'Network Data Auth Gateway Metering Compute');
    expect(backwards).not.toBe(all);
    const r = a.run(backwards, [...ORDER].reverse());
    expect(a.stacks()).toEqual(COMPLETE);
    expect(deleted(r.calls)).toEqual(['OpenWebUI-Network']);
    expect(r.out).toContain('the waiter would not return for an hour: OpenWebUI-Network is CREATE_COMPLETE');
    // Run again, the loop's own line says what holds the stack.
    expect(a.run(backwards).out).toMatch(/OpenWebUI-Network\tCREATE_COMPLETE\tDelete canceled\. Cannot delete export .* as it is in use by OpenWebUI-(Compute|Data)\./);
    // A stack last updated: the wait ends with an error at once, and the loop stops there too.
    const updated = an({ ...COMPLETE, 'OpenWebUI-Network': 'UPDATE_COMPLETE' }, readers);
    const u = updated.run(backwards, [...ORDER].reverse());
    expect(u.out).toContain('we matched expected path: "UPDATE_COMPLETE" at least once');
    expect(deleted(u.calls)).toEqual(['OpenWebUI-Network']);
    expect(updated.stacks()).toEqual({ ...COMPLETE, 'OpenWebUI-Network': 'UPDATE_COMPLETE' });
  });

  test('a stack that cannot be read stops the loop: the stacks it reads from are not offered', () => {
    const a = an(COMPLETE, readers, { denied: ['OpenWebUI-Compute'] });
    const r = a.run(all, ORDER);
    expect(r.out).toContain('(AccessDenied) when calling the DescribeStacks operation');
    expect(r.out).not.toContain('Type OpenWebUI-');
    expect(deleted(r.calls)).toEqual([]);
    expect(a.stacks()).toEqual(COMPLETE);
  });

  test('run again while a deletion is still in progress: it is waited for, and the rest follows', () => {
    const a = an({ ...COMPLETE, 'OpenWebUI-Compute': 'DELETE_IN_PROGRESS' }, readers);
    const r = a.run(all, ORDER);
    expect(r.out).toContain('OpenWebUI-Compute\tDELETE_IN_PROGRESS\tNone');
    expect(a.stacks()).toEqual({});
    expect(deleted(r.calls)).toEqual(ORDER);
  });

  test('a stack is deleted only when its name is typed, and the loop stops at any other answer', () => {
    const a = an(COMPLETE, readers);
    const r = a.run(all, ['OpenWebUI-Compute', 'y', 'OpenWebUI-Auth']);
    expect(deleted(r.calls)).toEqual(['OpenWebUI-Compute']);
    const { 'OpenWebUI-Compute': _, ...rest } = COMPLETE;
    expect(a.stacks()).toEqual(rest);
    expect(r.out).toContain('Type OpenWebUI-Gateway to delete it from account 111111111111 in YOUR_DEPLOYMENT_REGION: ');
    // Nothing typed at all (no terminal): nothing deleted.
    const none = an(COMPLETE, readers);
    expect(deleted(none.run(all).calls)).toEqual([]);
    expect(none.stacks()).toEqual(COMPLETE);
  });

  test('a stack that does not delete stops the loop; the section shows why, and a second run finishes', () => {
    const a = an(COMPLETE, readers, { failing: ['OpenWebUI-Data'] });
    const r = a.run(`${all}\n${blockWith('describe-stack-events')}\n`, ORDER);
    expect(a.stacks()).toEqual({ 'OpenWebUI-Data': 'DELETE_FAILED', 'OpenWebUI-Network': 'CREATE_COMPLETE' });
    expect(deleted(r.calls)).toEqual(ORDER.slice(0, 4));
    expect(r.out).toContain('AuroraSecurityGroup75F699F6\tresource sg-0 has a dependent object');
    // The events are read for the stack the loop stopped on.
    expect(r.calls.filter((c) => c.includes('describe-stack-events'))).toEqual([
      expect.stringContaining('--stack-name OpenWebUI-Data '),
    ]);
    fs.writeFileSync(path.join(a.dir, 'failing'), '');
    const again = a.run(all, ['OpenWebUI-Data', 'OpenWebUI-Network']);
    expect(a.stacks()).toEqual({});
    expect(deleted(again.calls)).toEqual(['OpenWebUI-Data', 'OpenWebUI-Network']);
  });

  test('a protected stack is refused and the loop stops; the section\'s command turns the protection off', () => {
    const a = an(COMPLETE, readers, { protectedStacks: Object.keys(COMPLETE) });
    const r = a.run(`${all}\n${blockWith('update-termination-protection')}\n`, ORDER);
    expect(r.out).toContain('cannot be deleted while TerminationProtection is enabled');
    expect(a.stacks()).toEqual(COMPLETE);
    expect(deleted(r.calls)).toEqual(['OpenWebUI-Compute']);
    expect(r.calls.filter((c) => c.includes(' wait '))).toEqual([]);
    // Every stack of the deployment, and the absent Metering stack said so.
    expect(fs.readFileSync(path.join(a.dir, 'protected'), 'utf-8')).toBe('');
    expect(r.out).toContain('Stack with id OpenWebUI-Metering does not exist');
    a.run(all, ORDER);
    expect(a.stacks()).toEqual({});
  });

  test('a named environment: its prefix removes its stacks and leaves the other environment\'s', () => {
    const dev = Object.fromEntries(Object.entries(COMPLETE).map(([name, status]) => [name.replace('OpenWebUI-', 'OpenWebUI-Dev-'), status]));
    const prod = { 'OpenWebUI-Prod-Network': 'CREATE_COMPLETE', 'OpenWebUI-Prod-Compute': 'UPDATE_COMPLETE' };
    const a = an({ ...dev, ...prod }, devReaders);
    // The prefixes the guide names are the application's (infra/lib/environment-config.ts).
    expect(SECTION).toContain('set `STACK_PREFIX` to `OpenWebUI-Dev-` or\n`OpenWebUI-Prod-`');
    const forDev = all.replace('STACK_PREFIX=OpenWebUI-\n', 'STACK_PREFIX=OpenWebUI-Dev-\n');
    expect(forDev).not.toBe(all);
    const r = a.run(forDev, ORDER.map((name) => name.replace('OpenWebUI-', 'OpenWebUI-Dev-')));
    expect(a.stacks()).toEqual(prod);
    expect(deleted(r.calls)).toEqual(ORDER.map((name) => name.replace('OpenWebUI-', 'OpenWebUI-Dev-')));
    // The default prefix matches neither environment's stacks.
    const b = an({ ...dev, ...prod }, devReaders);
    expect(deleted(b.run(all, ORDER).calls)).toEqual([]);
    expect(b.stacks()).toEqual({ ...dev, ...prod });
  });

  test('no command of the section builds the application, and the section says what it needs', () => {
    expect(BLOCKS).toHaveLength(4);
    // Every fenced block of the section is one of those: none in another language is left out.
    expect(SECTION.match(/^ *```/gm)).toHaveLength(2 * BLOCKS.length);
    for (const block of BLOCKS) {
      // No comment line either: an interactive zsh runs it as a command.
      expect(block).not.toMatch(/#/);
      expect(block).not.toMatch(/\b(cdk|npx|npm|node|deploy\.sh|cd)\b/);
    }
    expect(SECTION).toContain('nothing from a clone of this repository');
    expect(SECTION).toContain('`infra/deploy.config.json`');
    expect(SECTION).not.toContain('clean clone');
  });

  test('the section names the permission of every call it makes, and no other', () => {
    // The operations of the section's commands, as IAM names them. `wait` polls DescribeStacks
    // (StackDeleteComplete in the CLI's waiters-2.json).
    const operations = BLOCKS.flatMap((block) => [...block.matchAll(/aws cloudformation ([a-z-]+)/g)].map((m) => m[1]));
    expect(operations).toContain('wait');
    const needed = new Set(operations.map((operation) => (operation === 'wait' ? 'describe-stacks' : operation))
      .map((operation) => `cloudformation:${operation.split('-').map((w) => w[0].toUpperCase() + w.slice(1)).join('')}`));
    // A describe-stacks that names no stack reads them all, and CloudFormation then asks for
    // ListStacks as well (API reference, DescribeStacks, StackName). The inventory is that call.
    const unnamed = BLOCKS.flatMap((block) => block.split(/\n(?=\S)/))
      .filter((command) => /aws cloudformation describe-stacks/.test(command) && !command.includes('--stack-name'));
    expect(unnamed).toHaveLength(1);
    needed.add('cloudformation:ListStacks');
    expect([...needed].sort()).toEqual([
      'cloudformation:DeleteStack', 'cloudformation:DescribeStackEvents', 'cloudformation:DescribeStacks',
      'cloudformation:ListStacks', 'cloudformation:UpdateTerminationProtection',
    ]);
    // Each is a row of the section's table, and the section names no other permission as needed.
    const rows = [...SECTION.matchAll(/^\| `([a-z0-9-]+:[A-Za-z0-9*]+)` \|/gm)].map((m) => m[1]);
    expect(rows.sort()).toEqual([...needed].sort());
    const named = new Set([...SECTION.matchAll(/`([a-z0-9-]+:[A-Z*][A-Za-z0-9*]*)`/g)].map((m) => m[1]));
    expect([...named].sort()).toEqual([...needed, 'iam:PassRole'].sort());
    expect(SECTION).toContain('So the profile needs neither `iam:PassRole` nor any permission on the\nresources in the stacks');
    // No command of the section names a role: CloudFormation uses the one the stack was given.
    for (const block of BLOCKS) expect(block).not.toContain('--role-arn');
    // The only other service the section calls needs no permission.
    expect(BLOCKS.flatMap((block) => [...block.matchAll(/aws (?!cloudformation )(\S+ \S+)/g)].map((m) => m[1])))
      .toEqual(['sts get-caller-identity']);
  });

  test('the Metering stack alone: METERING.md says why neither order removes it, as the templates have it', () => {
    const exportsOf = (templates: Record<string, Template>) => Object.values(templates)
      .flatMap((t) => Object.values(t.Outputs ?? {})).map((o) => o.Export?.Name).filter((n) => typeof n === 'string');
    const reads = [...JSON.stringify(withMetering['OpenWebUI-Metering']).matchAll(/"Fn::ImportValue":"([^"]+)"/g)].map((m) => m[1]);
    // What the Metering stack reads and a deploy without metering no longer exports.
    const gone = [...new Set(reads)].filter((name) => !exportsOf(withoutMetering).includes(name)).sort();
    expect(gone).toEqual([
      expect.stringMatching(/^OpenWebUI-Auth:ExportsOutputFnGetAttOpenWebUIUserPool\w+Arn\w+$/),
      expect.stringMatching(/^OpenWebUI-Gateway:ExportsOutputRefMeteringCanaryClient\w+$/),
    ]);
    // And Compute reads the Metering stack: its deletion first is cancelled.
    expect(readers['OpenWebUI-Metering']).toEqual(['OpenWebUI-Compute']);
    expect(Object.keys(withoutMetering)).not.toContain('OpenWebUI-Metering');
    const importsOf = (t: Template) => [...new Set([...JSON.stringify(t).matchAll(/"Fn::ImportValue":"([^"]+)"/g)].map((m) => m[1]))];
    expect(importsOf(withMetering['OpenWebUI-Compute']).filter((name) => name.startsWith('OpenWebUI-Metering:')).sort()).toEqual([
      expect.stringMatching(/^OpenWebUI-Metering:ExportsOutputRefMeteringBus\w+$/),
      expect.stringMatching(/^OpenWebUI-Metering:ExportsOutputRefMeteringTable\w+$/),
    ]);
    // The order the text gives as the one CloudFormation would accept starts with Compute alone
    // deployed without metering: all it then reads is exported by the stacks as they stand.
    for (const name of importsOf(withoutMetering['OpenWebUI-Compute'])) expect(exportsOf(withMetering)).toContain(name);
    // When this fails because the stacks no longer hold each other, the warning goes and the
    // section gets the commands that remove the one stack.
    const metering = fs.readFileSync(path.join(REPO, 'docs', 'METERING.md'), 'utf-8');
    const dewire = /\n### De-wire the module\n([\s\S]*?)\n## /.exec(metering)?.[1] ?? '';
    expect(dewire).toContain('that deploy does not complete');
    expect(dewire).toContain('cannot be deleted first');
    expect(dewire).toContain('as it is in use by OpenWebUI-Metering');
    expect(dewire).toContain('as it is in use by OpenWebUI-Compute');
    expect(dewire).toContain('the user pool\'s ARN from the Auth stack');
    expect(dewire).toContain('app client from the Gateway stack');
    expect(dewire).toContain('](AWS_DEPLOYMENT_GUIDE.md#cleanup)');
    expect(dewire).toContain('does not delete the metering table');
    // The loop of the section this sends to does delete Compute before Metering.
    expect(/for name in ([^;]+); do/.exec(loop)![1]).toMatch(/^Compute Metering /);
  });
});
