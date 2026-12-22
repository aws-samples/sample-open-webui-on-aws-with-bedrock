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
 * taken from the templates of the real application (three syntheses: with metering, without, and
 * with `metering=detach`, the step between the two; the named environment once more). `npx`,
 * `npm` and `cdk` are stand-ins that fail: the section may not need them.
 *
 * Two things the section removes are in no stack: the exclusions from VPC Block
 * Public Access, and the interface endpoint and security group that Amazon
 * GuardDuty makes in the VPC for its Runtime Monitoring agent. The stand-in keeps
 * them too, and fails the network stack's deletion while the endpoint or the group
 * is there, as measured in one run (us-east-1, 2026-12-15).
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
// What the stand-in's account holds outside the stacks.
const FAKE_VPC = 'vpc-0a1b2c3d4e5f60718';
const FAKE_ENDPOINT = 'vpce-0123456789abcdef0';
const FAKE_GROUP = 'sg-0fedcba9876543210';
const FAKE_SUBNETS = ['subnet-0aaaaaaaaaaaaaaa1', 'subnet-0bbbbbbbbbbbbbbb2', 'subnet-0ccccccccccccccc3', 'subnet-0ddddddddddddddd4'];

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
filters=""; maxresults=""; exclusion=""; endpoint=""; group=""
while [ $# -gt 0 ]; do
  case "$1" in
    --filters)
      shift
      while [ $# -gt 0 ]; do
        case "$1" in --*) break;; esac
        filters="$filters$1 "; shift
      done;;
    --max-results) maxresults="$2"; shift 2;;
    --exclusion-id) exclusion="$2"; shift 2;;
    --vpc-endpoint-ids) endpoint="$2"; shift 2;;
    --group-id) group="$2"; shift 2;;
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
[ "$region" = "${REGION}" ] || refuse "not the guide's region"
if [ "$service" = ec2 ]; then
  [ -z "$stack$unprotect" ] || refuse "a CloudFormation option on an Amazon EC2 call"
  # The guide's two filters: a VPC, and GuardDuty's tag. Another VPC holds nothing.
  inVpc() {
    case "$1" in
      "Name=vpc-id,Values=${FAKE_VPC} Name=tag:GuardDutyManaged,Values=true ") ;;
      "Name=vpc-id,Values="*" Name=tag:GuardDutyManaged,Values=true ") exit 0;;
      *) refuse "not the guide's filters";;
    esac
  }
  case "$operation" in
    describe-vpcs)
      [ "$query $output" = 'Vpcs[0].VpcId text' ] || refuse "not the guide's query"
      network=$(printf '%s' "$filters" | sed -n 's/^Name=tag:aws:cloudformation:stack-name,Values=\\(.*Network\\) $/\\1/p')
      [ -n "$network" ] || refuse "not the guide's filter"
      # As the CLI: a query that finds nothing prints None.
      if [ -e "$FAKE_STACKS/$network" ]; then echo ${FAKE_VPC}; else echo None; fi;;
    describe-subnets)
      [ "$query $output" = 'Subnets[].[SubnetId,VpcId] text' ] || refuse "not the guide's query"
      network=$(printf '%s' "$filters" | sed -n 's/^Name=tag:aws:cloudformation:stack-name,Values=\\(.*Network\\) $/\\1/p')
      [ -n "$network" ] || refuse "not the guide's filter"
      # The subnets are the network stack's: gone with it.
      [ -e "$FAKE_STACKS/$network" ] || exit 0
      for subnet in ${FAKE_SUBNETS.join(' ')}; do printf '%s\\t${FAKE_VPC}\\n' "$subnet"; done;;
    describe-vpc-endpoints)
      inVpc "$filters"
      [ "$query $output" = 'VpcEndpoints[].[VpcEndpointId,ServiceName,State] text' ] || refuse "not the guide's query"
      [ -e "$FAKE_EC2/endpoint" ] || exit 0
      printf '${FAKE_ENDPOINT}\\tcom.amazonaws.us-east-1.guardduty-data\\t%s\\n' "$(cat "$FAKE_EC2/endpoint")"
      # Measured: the endpoint reads deleting for a while, and is then no longer listed.
      [ "$(cat "$FAKE_EC2/endpoint")" = deleting ] && rm "$FAKE_EC2/endpoint"
      exit 0;;
    describe-security-groups)
      inVpc "$filters"
      [ "$query $output" = 'SecurityGroups[].[GroupId,GroupName] text' ] || refuse "not the guide's query"
      [ -e "$FAKE_EC2/group" ] || exit 0
      printf '${FAKE_GROUP}\\tGuardDutyManagedSecurityGroup-${FAKE_VPC}\\n';;
    delete-vpc-endpoints)
      if [ "$endpoint" != ${FAKE_ENDPOINT} ] || [ ! -e "$FAKE_EC2/endpoint" ]; then
        echo "An error occurred (InvalidVpcEndpointId.NotFound) when calling the DeleteVpcEndpoints operation: The Vpc Endpoint Id '$endpoint' does not exist" >&2
        exit 254
      fi
      echo deleting > "$FAKE_EC2/endpoint";;
    delete-security-group)
      if [ "$group" != ${FAKE_GROUP} ] || [ ! -e "$FAKE_EC2/group" ]; then
        echo "An error occurred (InvalidGroup.NotFound) when calling the DeleteSecurityGroup operation: The security group '$group' does not exist" >&2
        exit 254
      fi
      # As the service: a group an endpoint's network interfaces still use is not deleted.
      if [ -e "$FAKE_EC2/endpoint" ]; then
        echo "An error occurred (DependencyViolation) when calling the DeleteSecurityGroup operation: resource $group has a dependent object" >&2
        exit 254
      fi
      rm "$FAKE_EC2/group";;
    describe-vpc-block-public-access-exclusions)
      [ "$maxresults" = 100 ] || refuse "not the guide's page size"
      [ "$query $output" = 'VpcBlockPublicAccessExclusions[].[ExclusionId,ResourceArn,State] text' ] || refuse "not the guide's query"
      cat "$FAKE_EC2/exclusions" 2>/dev/null
      exit 0;;
    delete-vpc-block-public-access-exclusion)
      if ! awk -F'\\t' -v id="$exclusion" '$1 == id && $3 == "create-complete" { found = 1 } END { exit !found }' "$FAKE_EC2/exclusions" 2>/dev/null; then
        echo "An error occurred (InvalidVpcBlockPublicAccessExclusionId.NotFound) when calling the DeleteVpcBlockPublicAccessExclusion operation: '$exclusion' does not exist" >&2
        exit 254
      fi
      # Measured: a deleted exclusion is still listed, as delete-complete.
      awk -F'\\t' -v OFS='\\t' -v id="$exclusion" '$1 == id { $3 = "delete-complete" } { print }' "$FAKE_EC2/exclusions" > "$FAKE_EC2/exclusions.new"
      mv "$FAKE_EC2/exclusions.new" "$FAKE_EC2/exclusions";;
    *) refuse "unexpected operation";;
  esac
  exit 0
fi
[ "$service" = cloudformation ] || refuse "unexpected service"
[ -z "$filters$maxresults$exclusion$endpoint$group" ] || refuse "an Amazon EC2 option on a CloudFormation call"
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
    # Measured: the network stack's private subnets are not deleted while GuardDuty's endpoint
    # or its security group is in the VPC.
    case "$stack" in
      *Network) if [ -e "$FAKE_EC2/endpoint" ] || [ -e "$FAKE_EC2/group" ]; then status=DELETE_FAILED; fi;;
    esac
    echo "$status" > "$FAKE_STACKS/$stack";;
  describe-stack-events)
    [ -e "$FAKE_STACKS/$stack" ] || missing DescribeStackEvents
    [ "$query $output" = 'StackEvents[?ResourceStatus==\`DELETE_FAILED\`].[LogicalResourceId,ResourceStatusReason] text' ] || refuse "not the guide's query"
    [ "$(cat "$FAKE_STACKS/$stack")" = DELETE_FAILED ] || exit 0
    case "$stack" in
      *Network) printf "VpcPrivateSubnet1Subnet536B997A\\tThe subnet 'subnet-0a' has dependencies and cannot be deleted.\\n";;
      *) printf 'AuroraSecurityGroup75F699F6\\tresource sg-0 has a dependent object\\n';;
    esac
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
  options: { failing?: string[]; protectedStacks?: string[]; denied?: string[];
    /** Amazon GuardDuty's endpoint and security group are in the VPC. */
    guardDuty?: boolean;
    /** Exclusions from VPC Block Public Access: id, ARN and state of each. */
    exclusions?: string[][] } = {}): Account {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cleanup-guide-'));
  const bin = path.join(dir, 'bin');
  const stackDir = path.join(dir, 'stacks');
  const reasons = path.join(dir, 'reasons');
  const cwd = path.join(dir, 'empty');
  const ec2 = path.join(dir, 'ec2');
  for (const d of [bin, stackDir, reasons, cwd, ec2]) fs.mkdirSync(d);
  if (options.guardDuty) {
    fs.writeFileSync(path.join(ec2, 'endpoint'), 'available\n');
    fs.writeFileSync(path.join(ec2, 'group'), '');
  }
  if (options.exclusions) {
    fs.writeFileSync(path.join(ec2, 'exclusions'), options.exclusions.map((e) => `${e.join('\t')}\n`).join(''));
  }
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
          FAKE_EC2: ec2,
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

  test('Metering stopped on a concurrent update of a function: nothing changed, the loop again removes it', () => {
    const a = an({ ...COMPLETE, 'OpenWebUI-Metering': 'CREATE_COMPLETE' }, readers, { failing: ['OpenWebUI-Metering'] });
    const first = a.run(all, ['OpenWebUI-Compute', 'OpenWebUI-Metering', ...ORDER.slice(1)]);
    expect(deleted(first.calls)).toEqual(['OpenWebUI-Compute', 'OpenWebUI-Metering']);
    expect(a.stacks()['OpenWebUI-Metering']).toBe('DELETE_FAILED');
    // What the service did at the second ask in the measured run: the same delete went through.
    fs.writeFileSync(path.join(a.dir, 'failing'), '');
    const again = a.run(all, ['OpenWebUI-Metering', ...ORDER.slice(1)]);
    expect(again.out).toContain('OpenWebUI-Metering\tDELETE_FAILED');
    expect(a.stacks()).toEqual({});
    // The section says so, with the service's words, and asks for nothing else.
    const bullet = /\n- \*\*`OpenWebUI-Metering` on one `AWS::Lambda::Permission`\*\*([\s\S]*?)\n- \*\*/.exec(SECTION)?.[1] ?? '';
    expect(bullet).toContain('The function\n  could not be updated due to a concurrent update operation');
    expect(bullet).toContain('409');
    expect(bullet).toContain('run the loop again');
    expect(bullet).not.toContain('```');
  });

  test('Network stopped on GuardDuty\'s endpoint and group: the section\'s reads and two deletes, then the loop', () => {
    const reads = blockWith('describe-vpc-endpoints');
    const dropEndpoint = blockWith('delete-vpc-endpoints').replace('vpce-XXXXXXXXXXXXXXXXX', FAKE_ENDPOINT);
    const dropGroup = blockWith('delete-security-group').replace('sg-XXXXXXXXXXXXXXXXX', FAKE_GROUP);
    expect(dropEndpoint).toContain(`ENDPOINT=${FAKE_ENDPOINT}\n`);
    expect(dropGroup).toContain(`GROUP=${FAKE_GROUP}\n`);

    const a = an(COMPLETE, readers, { guardDuty: true });
    const stopped = a.run(`${all}\n${blockWith('describe-stack-events')}\n${reads}\n`, ORDER);
    expect(a.stacks()).toEqual({ 'OpenWebUI-Network': 'DELETE_FAILED' });
    // How the reader sees it: the text of the event, as the section quotes it.
    expect(stopped.out).toContain("The subnet 'subnet-0a' has dependencies and cannot be deleted");
    expect(SECTION).toContain("\"The subnet\n  'subnet-…' has dependencies and cannot be deleted\"");
    // The reads find the two by GuardDuty's tag, in the VPC of this deployment's network stack.
    expect(stopped.out).toContain(`${FAKE_ENDPOINT}\tcom.amazonaws.us-east-1.guardduty-data\tavailable`);
    expect(stopped.out).toContain(`${FAKE_GROUP}\tGuardDutyManagedSecurityGroup-${FAKE_VPC}`);
    expect(stopped.out).not.toContain('fake aws');

    // The group before the endpoint is gone: refused, and the stack still does not delete.
    const early = a.run(`${inventory}\n${loop.split('\n')[0]}\n${dropEndpoint}\n${dropGroup}\n`);
    expect(early.out).toContain('DependencyViolation');
    expect(a.run(all, ['OpenWebUI-Network']).out).toContain('OpenWebUI-Network\tDELETE_FAILED');
    expect(a.stacks()).toEqual({ 'OpenWebUI-Network': 'DELETE_FAILED' });

    // As the section says: read until the endpoint is no longer listed, then the group, then the loop.
    const prefix = `${inventory}\n${loop.split('\n')[0]}\n`;
    expect(a.run(`${prefix}${reads}\n`).out).toContain(`${FAKE_ENDPOINT}\tcom.amazonaws.us-east-1.guardduty-data\tdeleting`);
    const gone = a.run(`${prefix}${reads}\n${dropGroup}\n${loop}\n`, ['OpenWebUI-Network']);
    expect(gone.out).not.toContain(FAKE_ENDPOINT);
    expect(gone.out).not.toMatch(/DependencyViolation|NotFound/);
    expect(gone.out).not.toContain('fake aws');
    expect(a.stacks()).toEqual({});
    // Every call of the three blocks names the guide's profile and Region (the stand-in refuses another).
    for (const block of [reads, dropEndpoint, dropGroup]) {
      for (const command of block.split(/\n(?=\S)/).filter((c) => c.includes('aws '))) {
        expect(command).toContain('--profile "$PROFILE" --region "$REGION"');
      }
    }
  });

  test('a named environment: the reads look in its own network stack\'s VPC', () => {
    const reads = blockWith('describe-vpc-endpoints');
    const a = an({ 'OpenWebUI-Dev-Network': 'DELETE_FAILED' }, devReaders, { guardDuty: true });
    const dev = a.run(`${inventory}\nSTACK_PREFIX=OpenWebUI-Dev-\n${reads}\n`);
    expect(dev.calls.find((c) => c.includes('describe-vpcs'))).toContain('Values=OpenWebUI-Dev-Network ');
    expect(dev.out).toContain(FAKE_ENDPOINT);
    // The default prefix finds no VPC there, and so neither of the two.
    const other = a.run(`${inventory}\nSTACK_PREFIX=OpenWebUI-\n${reads}\n`);
    expect(other.out).not.toContain(FAKE_ENDPOINT);
    expect(other.out).not.toContain('fake aws');
  });

  test('exclusions from VPC Block Public Access: after Compute, before Network, each deleted by its id', () => {
    const listing = blockWith('describe-vpc-block-public-access-exclusions');
    const drop = blockWith('delete-vpc-block-public-access-exclusion');
    // Two of the deployment's subnets and one of another VPC, as a Region's list holds them.
    const ids = ['vpcbpa-exclude-0aaaaaaaaaaaaaaa1', 'vpcbpa-exclude-0bbbbbbbbbbbbbbb2'];
    const other = 'vpcbpa-exclude-0eeeeeeeeeeeeeee5';
    const exclusions = [
      ...ids.map((id, i) => [id, `arn:aws:ec2:us-east-1:111111111111:subnet/${FAKE_SUBNETS[i]}`, 'create-complete']),
      [other, 'arn:aws:ec2:us-east-1:111111111111:subnet/subnet-0ffffffffffffffff', 'create-complete'],
    ];
    const a = an(COMPLETE, readers, { exclusions });
    // The reader is told before the loop, and any answer but the stack's name at Network stops it there.
    expect(SECTION.indexOf('read "Exclusions from VPC Block Public Access" below the loop')).toBeGreaterThan(0);
    expect(SECTION.indexOf('read "Exclusions from VPC Block Public Access" below the loop')).toBeLessThan(SECTION.indexOf(loop.split('\n')[1]));
    expect(SECTION).toContain('answer the loop\'s question for `OpenWebUI-Network` with anything\nbut its name');
    // The loop and the listing in one shell, as the reader has them: the loop's prefix names the stack.
    const first = a.run(`${all}\n${listing}\n`, [...ORDER.slice(0, 4), 'not yet']);
    expect(a.stacks()).toEqual({ 'OpenWebUI-Network': 'CREATE_COMPLETE' });
    expect(deleted(first.calls)).toEqual(ORDER.slice(0, 4));
    expect(first.out).not.toContain('fake aws');
    // What tells this deployment's exclusions from another's: its subnets, with their VPC.
    for (const subnet of FAKE_SUBNETS) expect(first.out).toContain(`${subnet}\t${FAKE_VPC}`);
    const mine = first.out.split('\n').filter((line) => line.startsWith('vpcbpa-exclude-'))
      .filter((line) => FAKE_SUBNETS.some((subnet) => line.split('\t')[1].endsWith(`/${subnet}`)))
      .map((line) => line.split('\t')[0]);
    expect(mine).toEqual(ids);
    const prefix = `${inventory}\n${loop.split('\n')[0]}\n`;
    for (const id of mine) {
      const r = a.run(`${prefix}${drop.replace('vpcbpa-exclude-XXXXXXXXXXXXXXXXX', id)}\n`);
      expect(r.out).not.toContain('An error occurred');
      expect(r.out).not.toContain('fake aws');
    }
    // Listed again: the deployment's two read delete-complete, the other one stands.
    const after = a.run(`${prefix}${listing}\n`).out;
    expect(after.match(/delete-complete/g)).toHaveLength(2);
    expect(after).toContain(`${other}\tarn:aws:ec2:us-east-1:111111111111:subnet/subnet-0ffffffffffffffff\tcreate-complete`);
    expect(SECTION).toContain('List them again until each reads `delete-complete`');
    a.run(all, ['OpenWebUI-Network']);
    expect(a.stacks()).toEqual({});
    // The section gives the order as what one run did, and says what it did not measure.
    expect(SECTION).toContain('Whether `OpenWebUI-Network` deletes while\nan exclusion of its subnets or VPC still stands is not measured.');
    expect(SECTION).toContain('Do not delete them while\n`OpenWebUI-Compute` stands');
  });

  test('a public sample: the section gives no account, no resource of the measured run', () => {
    expect(SECTION).not.toMatch(/\b\d{12}\b/);
    expect(SECTION).not.toMatch(/\b(vpc|subnet|vpce|sg|vpcbpa-exclude)-[0-9a-f]{8,}\b/);
    expect(SECTION).not.toMatch(/github\.com\/(?!aws-samples\/)/);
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
    expect(BLOCKS).toHaveLength(9);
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
    // What is in no stack is removed with Amazon EC2's own calls: the exclusions, and GuardDuty's
    // endpoint and group.
    const ec2 = [...new Set(BLOCKS.flatMap((block) => [...block.matchAll(/aws ec2 ([a-z-]+)/g)].map((m) => m[1])))]
      .map((operation) => `ec2:${operation.split('-').map((w) => w[0].toUpperCase() + w.slice(1)).join('')}`);
    expect(ec2.sort()).toEqual([
      'ec2:DeleteSecurityGroup', 'ec2:DeleteVpcBlockPublicAccessExclusion', 'ec2:DeleteVpcEndpoints',
      'ec2:DescribeSecurityGroups', 'ec2:DescribeSubnets', 'ec2:DescribeVpcBlockPublicAccessExclusions',
      'ec2:DescribeVpcEndpoints', 'ec2:DescribeVpcs',
    ]);
    for (const permission of ec2) needed.add(permission);
    // Each is a row of the section's table, and the section names no other permission as needed.
    const rows = [...SECTION.matchAll(/^\| `([a-z0-9-]+:[A-Za-z0-9*]+)` \|/gm)].map((m) => m[1]);
    expect(rows.sort()).toEqual([...needed].sort());
    const named = new Set([...SECTION.matchAll(/`([a-z0-9-]+:[A-Z*][A-Za-z0-9*]*)`/g)].map((m) => m[1]));
    expect([...named].sort()).toEqual([...needed, 'iam:PassRole'].sort());
    expect(SECTION).toContain('So the profile needs neither `iam:PassRole` nor any permission on the\nresources in the stacks');
    // No command of the section names a role: CloudFormation uses the one the stack was given.
    for (const block of BLOCKS) expect(block).not.toContain('--role-arn');
    // The only other service the section calls needs no permission.
    expect(BLOCKS.flatMap((block) => [...block.matchAll(/aws (?!cloudformation |ec2 )(\S+ \S+)/g)].map((m) => m[1])))
      .toEqual(['sts get-caller-identity']);
  });

  describe('the Metering stack alone (METERING.md, "De-wire the module")', () => {
    const METERING = fs.readFileSync(path.join(REPO, 'docs', 'METERING.md'), 'utf-8');
    const DEWIRE = /\n### De-wire the module\n([\s\S]*?)\n## /.exec(METERING)?.[1] ?? '';
    const DEWIRE_BLOCKS = [...DEWIRE.matchAll(/^( *)```bash\n([\s\S]*?)\n\1```$/gm)]
      .map(([, indent, body]) => body.split('\n').map((line) => line.slice(indent.length)).join('\n'));
    const exportsOf = (t: Template | undefined) => Object.values(t?.Outputs ?? {})
      .map((o) => o.Export?.Name).filter((n): n is string => typeof n === 'string');
    const importsOf = (t: Template | undefined) => [...new Set(
      [...JSON.stringify(t ?? {}).matchAll(/"Fn::ImportValue":"([^"]+)"/g)].map((m) => m[1]))];
    const valueOf = (t: Template, name: string) => Object.values(t.Outputs ?? {}).find((o) => o.Export?.Name === name)?.Value;
    /** The order `cdk deploy --all` and the release pipeline both keep: a stack after the stacks it reads. */
    const DEPLOY_ORDER = ['Network', 'Data', 'Auth', 'Gateway', 'Metering', 'Compute'].map((n) => `OpenWebUI-${n}`);

    /**
     * Deploys an application's stacks one by one onto a deployment, as CloudFormation
     * decides each update: a stack may not import a name nobody exports, and may neither
     * stop exporting a name a deployed stack imports nor change what that name stands for.
     * It stops at the first stack that is refused, as `cdk deploy` does; the stacks before
     * it keep their update. (A template does not show a resource that is replaced behind an
     * unchanged export: the canaries' client is compared whole for that.)
     */
    function deploy(deployed: Record<string, Template>, app: Record<string, Template>):
      { deployed: Record<string, Template>; stopped?: string } {
      const now = { ...deployed };
      for (const stack of DEPLOY_ORDER.filter((name) => app[name])) {
        const published = Object.entries(now).flatMap(([name, t]) => (name === stack ? [] : exportsOf(t)));
        for (const name of importsOf(app[stack])) {
          if (!published.includes(name)) return { deployed: now, stopped: `${stack}: no export named ${name}` };
        }
        for (const name of exportsOf(now[stack])) {
          const reader = Object.keys(now).find((other) => other !== stack && importsOf(now[other]).includes(name));
          if (!reader) continue;
          if (!exportsOf(app[stack]).includes(name)) {
            return { deployed: now, stopped: `${stack}: cannot delete export ${name} as it is in use by ${reader}` };
          }
          if (JSON.stringify(valueOf(app[stack], name)) !== JSON.stringify(valueOf(now[stack], name))) {
            return { deployed: now, stopped: `${stack}: cannot update export ${name} as it is in use by ${reader}` };
          }
        }
        now[stack] = app[stack];
      }
      return { deployed: now };
    }
    const statuses = (deployed: Record<string, Template>) => Object.fromEntries(
      Object.keys(deployed).map((name) => [name, 'UPDATE_COMPLETE']));

    let detach: Record<string, Template>;
    let deleteBlock: string;
    beforeAll(() => {
      const d = synthesize([...OFFLINE_ARGS, '-c', 'metering=detach']);
      if (d.status !== 0) throw new Error(d.output);
      detach = d.templates;
      const found = DEWIRE_BLOCKS.filter((b) => b.includes('delete-stack'));
      if (found.length !== 1) throw new Error(`expected one De-wire block with delete-stack, found ${found.length}`);
      [deleteBlock] = found;
    }, 240_000);

    test('the order of the model is the application\'s: no stack reads from one deployed after it', () => {
      for (const app of [withMetering, withoutMetering, detach]) {
        expect(Object.keys(app).filter((name) => !DEPLOY_ORDER.includes(name))).toEqual([]);
        for (const [owner, stackReaders] of Object.entries(readersOf(app))) {
          for (const reader of stackReaders) expect(DEPLOY_ORDER.indexOf(reader)).toBeGreaterThan(DEPLOY_ORDER.indexOf(owner));
        }
      }
      // The model does refuse an export in use whose value changes.
      const auth = JSON.parse(JSON.stringify(withMetering['OpenWebUI-Auth'])) as Template;
      const pool = Object.values(auth.Outputs!).find((o) => /UserPool\w+Arn/.test(String(o.Export?.Name)))!;
      pool.Value = 'another';
      expect(deploy(withMetering, { ...withMetering, 'OpenWebUI-Auth': auth }).stopped)
        .toMatch(/^OpenWebUI-Auth: cannot update export .* as it is in use by OpenWebUI-Metering$/);
    });

    test('why an order is needed: a deploy without metering stops at Auth, and the stack is not deleted first', () => {
      const reads = importsOf(withMetering['OpenWebUI-Metering']);
      // What the Metering stack reads and a deploy without metering no longer exports.
      const published = Object.values(withoutMetering).flatMap(exportsOf);
      expect(reads.filter((name) => !published.includes(name)).sort()).toEqual([
        expect.stringMatching(/^OpenWebUI-Auth:ExportsOutputFnGetAttOpenWebUIUserPool\w+Arn\w+$/),
        expect.stringMatching(/^OpenWebUI-Gateway:ExportsOutputRefMeteringCanaryClient\w+$/),
      ]);
      expect(importsOf(withMetering['OpenWebUI-Compute']).filter((name) => name.startsWith('OpenWebUI-Metering:')).sort()).toEqual([
        expect.stringMatching(/^OpenWebUI-Metering:ExportsOutputRefMeteringBus\w+$/),
        expect.stringMatching(/^OpenWebUI-Metering:ExportsOutputRefMeteringTable\w+$/),
      ]);
      expect(readers['OpenWebUI-Metering']).toEqual(['OpenWebUI-Compute']);
      expect(Object.keys(withoutMetering)).not.toContain('OpenWebUI-Metering');
      expect(DEWIRE.replace(/\s+/g, ' ')).toContain('the user pool\'s ARN from the Auth stack');
      expect(DEWIRE.replace(/\s+/g, ' ')).toContain('app client from the Gateway stack');

      // Step 3 with no step 1: nothing is changed, the first stack with something to drop is refused.
      const plain = deploy(withMetering, withoutMetering);
      expect(plain.stopped).toMatch(/^OpenWebUI-Auth: cannot delete export OpenWebUI-Auth:ExportsOutputFnGetAttOpenWebUIUserPool\w+ as it is in use by OpenWebUI-Metering$/);

      // Step 2 with no step 1: the stack's name is typed, CloudFormation cancels the deletion.
      const a = an(statuses(withMetering), readersOf(withMetering));
      const r = a.run(deleteBlock, ['OpenWebUI-Metering']);
      expect(deleted(r.calls)).toEqual(['OpenWebUI-Metering']);
      expect(a.stacks()).toEqual(statuses(withMetering));
      expect(r.out).toContain('we matched expected path: "UPDATE_COMPLETE" at least once');
      // Run again, as the section says, the block's first command gives the reason the section quotes.
      expect(a.run(deleteBlock).out).toMatch(/OpenWebUI-Metering\tUPDATE_COMPLETE\tDelete canceled\. Cannot delete export .* as it is in use by OpenWebUI-Compute\./);
      expect(DEWIRE).toContain('as it is in use by OpenWebUI-Compute');
      expect(DEWIRE).toContain('as it is in use by OpenWebUI-Metering');
      // A Metering stack never updated since it was created (one deploy with --metering): the wait
      // does not end by itself, and the section says to stop it.
      const fresh = an({ ...statuses(withMetering), 'OpenWebUI-Metering': 'CREATE_COMPLETE' }, readersOf(withMetering));
      expect(fresh.run(deleteBlock, ['OpenWebUI-Metering']).out).toContain('the waiter would not return for an hour: OpenWebUI-Metering is CREATE_COMPLETE');
      expect(fresh.stacks()['OpenWebUI-Metering']).toBe('CREATE_COMPLETE');
      expect(DEWIRE.replace(/\s+/g, ' ')).toContain('polls for up to an hour');
    });

    test('metering=detach is a deploy without metering that keeps the two exports, and nothing else', () => {
      expect(Object.keys(detach).sort()).toEqual(Object.keys(withoutMetering).sort());
      for (const name of ['Network', 'Data', 'Compute'].map((n) => `OpenWebUI-${n}`)) {
        expect(detach[name]).toEqual(withoutMetering[name]);
      }
      // The CDK's own record of the construct types in a stack; not a resource of the deployment.
      const comparable = (t: Template) => {
        const { CDKMetadata: _, ...resources } = (t.Resources ?? {}) as Record<string, unknown>;
        return { ...t, Resources: resources };
      };
      const extra = (name: string, part: 'Resources' | 'Outputs') => {
        const more = Object.keys((comparable(detach[name]) as Record<string, any>)[part] ?? {})
          .filter((id) => !(id in ((comparable(withoutMetering[name]) as Record<string, any>)[part] ?? {})));
        return more.sort();
      };
      const without = (name: string, ids: string[]) => {
        const t = JSON.parse(JSON.stringify(comparable(detach[name]))) as Record<string, any>;
        for (const id of ids) { delete t.Resources[id]; delete t.Outputs[id]; }
        return t;
      };

      // Auth: one output more, the export the Metering stack reads, as a deploy with metering has it.
      const authOutput = extra('OpenWebUI-Auth', 'Outputs');
      expect(authOutput).toEqual([expect.stringMatching(/^ExportsOutputFnGetAttOpenWebUIUserPool\w+Arn\w+$/)]);
      expect(extra('OpenWebUI-Auth', 'Resources')).toEqual([]);
      expect(detach['OpenWebUI-Auth'].Outputs![authOutput[0]]).toEqual(withMetering['OpenWebUI-Auth'].Outputs![authOutput[0]]);
      expect(without('OpenWebUI-Auth', authOutput)).toEqual(comparable(withoutMetering['OpenWebUI-Auth']));

      // Gateway: the canaries' app client, unchanged (a changed one would be replaced, and its
      // export with it), and its export.
      const gatewayOutput = extra('OpenWebUI-Gateway', 'Outputs');
      const gatewayResource = extra('OpenWebUI-Gateway', 'Resources');
      expect(gatewayOutput).toEqual([expect.stringMatching(/^ExportsOutputRefMeteringCanaryClient\w+$/)]);
      expect(gatewayResource).toEqual([expect.stringMatching(/^MeteringCanaryClient\w+$/)]);
      expect(detach['OpenWebUI-Gateway'].Outputs![gatewayOutput[0]]).toEqual(withMetering['OpenWebUI-Gateway'].Outputs![gatewayOutput[0]]);
      expect((detach['OpenWebUI-Gateway'].Resources as Record<string, unknown>)[gatewayResource[0]])
        .toEqual((withMetering['OpenWebUI-Gateway'].Resources as Record<string, unknown>)[gatewayResource[0]]);
      expect(without('OpenWebUI-Gateway', [...gatewayOutput, ...gatewayResource])).toEqual(comparable(withoutMetering['OpenWebUI-Gateway']));
      // So nothing else of the stack names that client: the gateway does not admit it.
    });

    test('a Metering stack of an earlier version that reads the interceptor from the Gateway: step 1 stops there', () => {
      const gatewayOnly = exportsOf(withMetering['OpenWebUI-Gateway']).filter((name) => !exportsOf(detach['OpenWebUI-Gateway']).includes(name));
      expect(gatewayOnly.length).toBeGreaterThan(0);
      const older = JSON.parse(JSON.stringify(withMetering['OpenWebUI-Metering'])) as Template;
      older.Outputs = { ...older.Outputs, Older: { Value: { 'Fn::ImportValue': gatewayOnly[0] } } };
      const r = deploy({ ...withMetering, 'OpenWebUI-Metering': older }, detach);
      expect(r.stopped).toBe(`OpenWebUI-Gateway: cannot delete export ${gatewayOnly[0]} as it is in use by OpenWebUI-Metering`);
      expect(DEWIRE.replace(/\s+/g, ' ')).toContain('If step 1 rolls back at the Gateway stack');
      // The way out the section gives: this version's Metering stack reads none of them.
      expect(importsOf(withMetering['OpenWebUI-Metering']).filter((name) => gatewayOnly.includes(name))).toEqual([]);
    });

    test('a named environment: the same two exports under its own stack names', () => {
      const on = synthesize([...OFFLINE_ARGS, '-c', 'environment=dev', '-c', 'metering=on']);
      const dev = synthesize([...OFFLINE_ARGS, '-c', 'environment=dev', '-c', 'metering=detach']);
      if (on.status !== 0) throw new Error(on.output);
      if (dev.status !== 0) throw new Error(dev.output);
      expect(Object.keys(dev.templates)).not.toContain('OpenWebUI-Dev-Metering');
      const published = Object.values(dev.templates).flatMap(exportsOf);
      const reads = importsOf(on.templates['OpenWebUI-Dev-Metering']);
      expect(reads.length).toBeGreaterThan(1);
      for (const name of reads) {
        expect(published).toContain(name);
        const owner = Object.keys(on.templates).find((stack) => exportsOf(on.templates[stack]).includes(name))!;
        expect(valueOf(dev.templates[owner], name)).toEqual(valueOf(on.templates[owner], name));
      }
      expect(DEWIRE).toContain('OpenWebUI-Dev-Metering');
    }, 480_000);

    test('what the three steps leave: the canaries\' users, the filter and the functions\' log groups, as the section names them', () => {
      const flat = DEWIRE.replace(/\s+/g, ' ');
      const metering = withMetering['OpenWebUI-Metering'];
      const functions = Object.entries(metering.Resources).filter(([, r]) => r.Type === 'AWS::Lambda::Function');

      // The users: the names the Metering stack gives its canaries, each named in the text
      // and each deleted by the section's block, in the pool the reader names, and no other.
      const users = functions.map(([, r]) => r.Properties.Environment?.Variables?.USERNAME)
        .filter((name): name is string => typeof name === 'string').sort();
      expect(users).toEqual(['block', 'capture', 'served'].map((mode) => `metering-${mode}-canary@example.invalid`));
      for (const user of users) expect(DEWIRE).toContain(`\`${user}\``);
      const blocks = DEWIRE_BLOCKS.filter((b) => b.includes('admin-delete-user'));
      expect(blocks.length).toBe(1);
      const [block] = blocks;
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-dewire-users-'));
      try {
        fs.writeFileSync(path.join(dir, 'aws'), '#!/bin/bash\nprintf \'%s\\n\' "$*" >> "$FAKE_LOG"\n', { mode: 0o755 });
        const log = path.join(dir, 'log');
        const r = spawnSync('bash', ['-c', block], {
          encoding: 'utf-8', timeout: 60_000, env: { PATH: `${dir}:${process.env.PATH}`, FAKE_LOG: log },
        });
        expect(r.status).toBe(0);
        expect(fs.readFileSync(log, 'utf-8').split('\n').filter(Boolean).sort()).toEqual(users.map((user) =>
          `cognito-idp admin-delete-user --profile YOUR_PROFILE --region YOUR_DEPLOYMENT_REGION --user-pool-id YOUR_USER_POOL_ID --username ${user}`));
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
      expect(flat).toContain('Delete them after step 2');
      expect(flat).toContain('`cognito-idp:AdminDeleteUser`');
      // The pool's ID is an output of the Auth stack under the name the text gives.
      expect(flat).toContain('the Auth stack\'s `UserPoolId` output');
      expect(JSON.stringify(withoutMetering['OpenWebUI-Auth'].Outputs?.UserPoolId?.Value)).toMatch(/^\{"Ref":"OpenWebUIUserPool\w+"\}$/);
      // Nothing in any stack is one of these users or their memberships: the canaries make them
      // by API (metering/canary/index.py), which is why no deletion of a stack removes them.
      for (const app of [withMetering, detach]) {
        for (const t of Object.values(app)) {
          expect(Object.values(t.Resources).map((r) => r.Type).filter((type) => /UserPoolUser/.test(type))).toEqual([]);
        }
      }
      // Their group is of the Gateway stack with metering on, and gone from step 1 on.
      const groups = (t: Template) => Object.values(t.Resources)
        .filter((r) => r.Type === 'AWS::Cognito::UserPoolGroup').map((r) => r.Properties.GroupName);
      expect(groups(withMetering['OpenWebUI-Gateway'])).toContain('metering-canary');
      expect(groups(detach['OpenWebUI-Gateway'])).not.toContain('metering-canary');
      expect(flat).toContain('the group `metering-canary` is deleted');
      // Their password is a secret of the Metering stack, generated with it and gone with it
      // (no policy keeps it): a Metering stack made later has another password.
      const secret = Object.values(metering.Resources)
        .filter((r) => r.Type === 'AWS::SecretsManager::Secret' && r.Properties.Name === 'open-webui/metering-canary-password');
      expect(secret.map((r) => [r.DeletionPolicy, typeof r.Properties.GenerateSecretString, r.Properties.SecretString]))
        .toEqual([['Delete', 'object', undefined]]);
      const canaryEnv = functions.map(([, r]) => r.Properties.Environment?.Variables).filter((v) => v?.USERNAME);
      for (const v of canaryEnv) expect(JSON.stringify(v.PASSWORD_SECRET_ARN)).toMatch(/^\{"Ref":"CanaryPassword\w+"\}$/);
      // A canary sets its user's password from the secret at every run, for a user it finds as
      // for one it creates (metering/tests/test_canary_auth.py holds the function to it), so the
      // users of an earlier deployment may stay: the text asks for no deletion before metering
      // returns. The canaries' role holds the call on the pool (sign-in-surface.test.ts).
      expect(flat).toContain('Deleting them is tidying, not a condition of a later deploy with `--metering`');
      expect(flat).toContain('each canary sets its user\'s password from the new secret at every run');
      expect(flat).not.toContain('Delete the users before a later deploy');
      expect(flat).not.toContain('`NotAuthorizedException`');
      // Nor does any other passage: "The table outlives the stack" asked for it, and the
      // canaries' own passage said the password is set only when the user is made.
      const whole = METERING.replace(/\s+/g, ' ');
      expect(whole).not.toContain('Delete the canaries\' users');
      expect(whole).not.toContain('which it sets only then');
      expect(whole).toContain('with the stack\'s generated password, which it sets at every run');

      // The filter: the name and ID the seeder writes, and the two names the filter reads from the
      // task's environment, which only a task with metering has.
      const seeder = fs.readFileSync(path.join(REPO, 'pipe', 'metering_seed.py'), 'utf-8');
      const filter = fs.readFileSync(path.join(REPO, 'pipe', 'metering_filter.py'), 'utf-8');
      expect(seeder).toContain('FUNCTION_ID = "metering"');
      expect(seeder).toContain('"Usage Metering"');
      expect(flat).toContain('**The filter `Usage Metering`** (function ID `metering`)');
      const taskEnv = (app: Record<string, Template>) => JSON.stringify(Object.values(app['OpenWebUI-Compute'].Resources)
        .filter((r) => r.Type === 'AWS::ECS::TaskDefinition').map((r) => r.Properties.ContainerDefinitions));
      for (const name of ['METERING_BUS', 'METERING_TABLE']) {
        expect(filter).toContain(`default=os.environ.get("${name}", "")`);
        expect(DEWIRE).toContain(`\`${name}\``);
        expect(taskEnv(withMetering)).toContain(`"Name":"${name}"`);
        expect(taskEnv(detach)).not.toContain(name);
      }
      expect(taskEnv(withMetering)).toContain('metering_seed.py');
      expect(taskEnv(detach)).not.toContain('metering_seed.py');
      expect(filter).toContain('METERING_USAGE_DROP');
      expect(DEWIRE).toContain('`METERING_USAGE_DROP`');
      expect(DEWIRE).toContain('**Admin Panel → Functions**');
      // metering/tests/test_seeders.py holds the seeder to "content only" on a filter that exists.
      expect(flat).toContain('changes only the code of one that exists');
      // From step 1 the task's role holds neither grant a filter with a saved name would need.
      const taskGrants = (app: Record<string, Template>) => JSON.stringify(Object.values(app['OpenWebUI-Compute'].Resources)
        .filter((r) => r.Type === 'AWS::IAM::Policy').map((r) => r.Properties.PolicyDocument.Statement));
      expect(taskGrants(withMetering)).toContain('events:PutEvents');
      expect(taskGrants(detach)).not.toContain('events:PutEvents');
      expect(taskGrants(withMetering)).toMatch(/dynamodb:GetItem.*OpenWebUI-Metering:ExportsOutputRefMeteringTable/);
      expect(taskGrants(detach)).not.toMatch(/dynamodb:GetItem|OpenWebUI-Metering/);
      expect(filter).toContain('metering_filter: {where} failed (chat unaffected)');
      expect(DEWIRE).toContain('`metering_filter: inlet failed`');

      // The log groups: every function the steps delete has 30 days, by a resource that keeps
      // the group when it is deleted. Those are the Metering stack's, and the Gateway stack's
      // that a deploy without metering does not have. In each stack the one function without
      // it is the CDK's own that sets the retention (the deployment guide says what it sets).
      const lambdas = (t: Template) => Object.entries(t.Resources).filter(([, r]) => r.Type === 'AWS::Lambda::Function');
      const kept = (t: Template) => Object.values(t.Resources).filter((r) => r.Type === 'Custom::LogRetention');
      const retentionOf = (t: Template, id: string) => kept(t)
        .filter((r) => JSON.stringify(r.Properties.LogGroupName) === JSON.stringify({ 'Fn::Join': ['', ['/aws/lambda/', { Ref: id }]] }));
      const setter = (id: string) => id.startsWith('LogRetention');
      const gatewayOnly = lambdas(withMetering['OpenWebUI-Gateway'])
        .filter(([id]) => !detach['OpenWebUI-Gateway'].Resources[id] && !setter(id));
      expect(gatewayOnly.map(([id]) => id.replace(/[0-9A-F]{8}$/, '')).sort())
        .toEqual(['MeteringInterceptor', 'ProjectsProviderframeworkonEvent', 'ProjectsProvisioner']);
      expect(gatewayOnly.map(([, r]) => r.Properties.FunctionName).filter(Boolean)).toEqual(['open-webui-gw-metering-interceptor']);
      expect(DEWIRE).toContain('`open-webui-gw-metering-interceptor`');
      expect(functions.filter(([id]) => setter(id)).length).toBe(1);
      for (const [stack, deletedFunctions] of [
        ['OpenWebUI-Metering', functions.filter(([id]) => !setter(id))], ['OpenWebUI-Gateway', gatewayOnly],
      ] as const) {
        for (const [id] of deletedFunctions) {
          const r = retentionOf(withMetering[stack], id);
          expect([id, r.length]).toEqual([id, 1]);
          expect(r[0].Properties.RetentionInDays).toBe(30);
          expect(r[0].Properties.RemovalPolicy).toBeUndefined();
        }
      }
      expect(flat).toContain('](AWS_DEPLOYMENT_GUIDE.md#application-and-lambda-logs)');
      expect(flat).toContain('the 30 days of retention the stacks set on them');
    });

    test('a boolean in the deploy config is refused with the message the upgrade runbook quotes, and false is still off', () => {
      const RUNBOOK = fs.readFileSync(path.join(REPO, 'docs', 'UPGRADE_RUNBOOK.md'), 'utf-8').replace(/\s+/g, ' ');
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-metering-boolean-'));
      const withConfig = (config: object, extra: string[] = []) => {
        const file = path.join(dir, 'deploy.config.json');
        fs.writeFileSync(file, JSON.stringify(config));
        return synthesize([...OFFLINE_ARGS.map((a) => (a.startsWith('deployConfig=') ? `deployConfig=${file}` : a)), ...extra]);
      };
      try {
        const refused = withConfig({ metering: true });
        expect(refused.status).not.toBe(0);
        expect(refused.output).toContain('metering must be on, off or detach, got true.');
        expect(RUNBOOK).toContain('`"metering": true`');
        expect(RUNBOOK).toContain('`metering must be on, off or detach, got true.`');
        const context = synthesize([...OFFLINE_ARGS, '-c', 'metering=true']);
        expect(context.status).not.toBe(0);
        expect(context.output).toContain('metering must be on, off or detach, got "true".');
        expect(RUNBOOK).toContain('`-c metering=true`, is refused with `got "true"`');
        // The word in quotes is no boolean: refused, as the runbook says.
        const word = withConfig({ metering: 'false' });
        expect(word.status).not.toBe(0);
        expect(word.output).toContain('metering must be on, off or detach, got "false".');
        expect(RUNBOOK).toContain('the word in quotes, `"false"`, is refused');
        // What the runbook says to write instead, and what it says still passes.
        expect(RUNBOOK).toContain('`"metering": "off"`, or the key taken out, keeps the deployment as it is');
        expect(RUNBOOK).toContain('`"metering": false` is still read as off');
        for (const config of [{ metering: 'off' }, { metering: false }]) {
          const off = withConfig(config);
          expect(off.status).toBe(0);
          expect(off.templates).toEqual(withoutMetering);
        }
        // deploy.sh's own value wins over the file's, so a run of the script does not meet the refusal.
        expect(withConfig({ metering: true }, ['-c', 'metering=off']).templates).toEqual(withoutMetering);
        expect(RUNBOOK).toContain('`deploy.sh` passes the setting itself on every run');
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    }, 600_000);

    test('any other value of the setting is refused: a mistyped detach is not a deploy without metering', () => {
      const wrong = synthesize([...OFFLINE_ARGS, '-c', 'metering=detatch']);
      expect(wrong.status).not.toBe(0);
      expect(wrong.output).toContain('metering must be on, off or detach, got "detatch"');
    }, 240_000);

    test('the three steps, in the section\'s order, take the module out and keep the deployment', () => {
      // Step 1: every stack's update is accepted, and the Metering stack is not touched.
      const one = deploy(withMetering, detach);
      expect(one.stopped).toBeUndefined();
      // Nothing reads the Metering stack now, and it still reads the two exports.
      const readersNow = readersOf(one.deployed);
      expect(readersNow['OpenWebUI-Metering']).toBeUndefined();
      expect(readersNow['OpenWebUI-Auth']).toContain('OpenWebUI-Metering');
      expect(readersNow['OpenWebUI-Gateway']).toContain('OpenWebUI-Metering');
      // Step 3 here, before step 2, is refused as the section says.
      expect(deploy(one.deployed, withoutMetering).stopped).toMatch(/^OpenWebUI-Auth: cannot delete export .* as it is in use by OpenWebUI-Metering$/);

      // Step 2: the section's block. Any other answer than the stack's name deletes nothing.
      const a = an(statuses(one.deployed), readersNow);
      for (const typed of [[], ['y'], ['OpenWebUI-Compute']]) {
        expect(deleted(a.run(deleteBlock, typed).calls)).toEqual([]);
        expect(a.stacks()).toEqual(statuses(one.deployed));
      }
      const r = a.run(deleteBlock, ['OpenWebUI-Metering']);
      expect(r.out).toContain('Type OpenWebUI-Metering to delete it from account 111111111111 in YOUR_DEPLOYMENT_REGION: ');
      expect(r.calls.map((c) => c.split(' ').slice(1, 4).join(' '))).toEqual([
        'sts get-caller-identity --profile', 'cloudformation describe-stacks --profile',
        'cloudformation delete-stack --profile', 'cloudformation wait stack-delete-complete',
      ]);
      const { 'OpenWebUI-Metering': _, ...rest } = one.deployed;
      expect(a.stacks()).toEqual(statuses(rest));

      // Step 3: the plain deploy completes and leaves exactly a deployment without metering.
      const three = deploy(rest, withoutMetering);
      expect(three.stopped).toBeUndefined();
      expect(three.deployed).toEqual(withoutMetering);
    });

    test('the section gives the three steps with the commands that were run here', () => {
      expect(DEWIRE_BLOCKS.map((b) => b.split('\n')[0])).toEqual([
        './deploy.sh --metering-detach', 'PROFILE=YOUR_PROFILE', './deploy.sh', 'for mode in block capture served; do',
      ]);
      expect(DEWIRE_BLOCKS[0]).toBe('./deploy.sh --metering-detach');
      expect(DEWIRE_BLOCKS[2]).toBe('./deploy.sh');
      expect(DEWIRE).toContain('`-c metering=detach`');
      expect(DEWIRE).toContain('The stack is deleted only when you type its name.');
      expect(DEWIRE.replace(/\s+/g, ' ')).toContain('does not delete the metering table');
      expect(DEWIRE).toContain('](AWS_DEPLOYMENT_GUIDE.md#cleanup)');
      // The three steps have run on a deployment of the application: the section gives what was
      // measured there, the deletion that failed first among it, and what was not measured.
      const flat = DEWIRE.replace(/\s+/g, ' ');
      expect(DEWIRE).not.toContain('scratch stacks');
      expect(flat).toContain('**Measured.** The three steps were run once, in this order, on a deployment of the application');
      expect(flat).toContain('144 resources were deleted and 16 were refused');
      expect(flat).toContain('The function could not be updated due to a concurrent update operation');
      expect(flat).toContain('whether a plain second ask goes through with 16 refused is not measured');
      expect(flat).toContain('Run the block once more with `--retain-resources` and those logical IDs');
      expect(flat).toContain('put before the `&&` that ends its `delete-stack` command');
      expect(deleteBlock).toMatch(/aws cloudformation delete-stack \\\n.*--stack-name "\$stack" &&\n/);
      expect(flat).toContain('is not measured by a chat');
      expect(flat).toContain('at each of its 12 hourly runs');
      expect(flat).toContain('Not read after the steps: the canaries\' three users, the filter `Usage Metering`');
      // The Cleanup bullet on the same refusal points here.
      expect(SECTION).toContain('[De-wire the module](METERING.md#de-wire-the-module)');
      // The read it sends the deployer to is a block of the Cleanup section.
      expect(blockWith('describe-stack-events')).toContain('DELETE_FAILED');
      // The warning this section had while no order removed the stack is gone.
      expect(DEWIRE).not.toContain('[!WARNING]');
      expect(DEWIRE).not.toContain('that deploy does not complete');
      // The block makes no CloudFormation call the Cleanup section does not make: the section's
      // permissions (held to its calls by the test above) are this block's too.
      for (const call of [...deleteBlock.matchAll(/aws cloudformation (wait )?([a-z-]+)/g)].map((m) => m[2])) {
        expect(SECTION).toContain(call);
      }
    });
  });
});
