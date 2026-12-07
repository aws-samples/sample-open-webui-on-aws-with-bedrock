// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Dependency-free scan for accidental deployment identifiers. It reads every
// file git tracks, whatever its type: documentation, code, JSON, YAML, lock
// files, scripts, and assets.
//
// Every pattern is anchored on its context (an ARN, an account field, a
// service hostname, a Region). There is deliberately no bare "12 digits"
// pattern: hashes, timestamps, and SVG coordinates hold such runs.

import { lstatSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

// Account IDs the sample uses in examples, tests, and offline synthesis.
export const placeholderAccountIds = ['000000000000', '111111111111', '123456789012'];

const notPlaceholderAccount = `(?!${placeholderAccountIds.join('|')})`;
// An optional quote, also as \" inside a JSON string.
const quote = '(?:\\\\?["\'`])?';
// A literal Region, as in us-east-1, eu-central-1, us-gov-west-1, cn-north-1,
// eusc-de-east-1.
const region = '(?:af|ap|ca|cn|eu|eusc|il|me|mx|sa|us)(?:-[a-z]+){1,2}-\\d';
// An interpolation that stands for one ARN field: ${AWS::Partition},
// ${Aws.PARTITION}, ${partition}, {partition}, $PARTITION. Every repeat in
// these patterns is bounded or can match a run in one way only, so that no
// file, minified or binary, makes the scan slow.
const braces = '\\{\\{?[^{}\\n]{0,200}\\}\\}?';
const variable = `(?:[#$]?${braces}|\\$\\w+)`;
// The partition of an ARN: aws, aws-cn, a variable, or what a pattern or a
// template puts there (*, %s, <partition>).
const partition = `(?:[^:\\s{}$]{0,60}|${variable})`;
// One ARN field: literal text and interpolations, in any mix.
const arnField = `(?:${braces}|[^:\\s{}])*`;
// The start of a DNS label. Not \b: a hyphen is a word boundary, and a
// pattern tried again after every hyphen of a long name is quadratic.
const labelStart = '(?<![a-z0-9-])';

// What follows a field that holds account IDs: one ID, or a list of them, in
// which any ID that is not a placeholder is a finding.
const accountValue =
  '(?:'
  // 1234…, "1234…", and IDs on one line: 1234…,1234… or --owners self 1234…
  + `(?:${quote}(?:\\d{12}|self|amazon|aws-marketplace)${quote}(?:[ \\t]*,[ \\t]*|[ \\t]+))*?${quote}`
  // a bracketed list, of IDs or of IDs among other values such as ARNs:
  // [ "arn:…", "1234…" ]; after a separator also a shell array or a tuple,
  // = (1234… 1234…), and a map, : { dev: "1234…" }. Prose such as
  // "the account (created …)" has no separator.
  + '|(?:\\[|[({](?<=[:=>][ \\t]{0,3}.))[^\\])}]{0,2000}?(?<=["\'`\\s,:\\[({])'
  // a YAML list, one "- value" per line, comment lines among them; at most
  // 50 lines, so that a long list is not read to its end once for every
  // line of it
  + `|(?:(?:#|-[ \\t])[^\\n]*\\n\\s*){0,50}?-[ \\t]+${quote}`
  + `)${notPlaceholderAccount}\\d{12}\\b`;

export const identifierPatterns = [
  [
    'AWS account ID in an ARN/account field',
    new RegExp(
      '(?:'
        // arn:partition:service:region:account, each field literal or a variable
        + `arn:${partition}:${arnField}:${arnField}:${notPlaceholderAccount}\\d{12}\\b`
        // account 1234…, account id: 1234…, "account": "1234…", ACCOUNT_ID='1234…',
        // \"Account\":\"1234…\" inside a JSON string, aws:SourceAccount,
        // <AccountId>1234…, and the other names such a field has: accounts,
        // account_ids, OwnerId, owners; also after ===, and as a shell default
        // (\${ACCOUNT_ID:-1234…})
        + `|(?:account|owner)s?(?:[\\s_-]*ids?)?${quote}\\s*(?:(?::-?|={1,3}|>)\\s*)?${accountValue}`
        // an IAM principal: "AWS": "1234…", AWS: [ … ], new AccountPrincipal('1234…')
        + `|(?<!\\w)AWS${quote}\\s*[:=]\\s*${accountValue}`
        + `|AccountPrincipal\\(\\s*${quote}${notPlaceholderAccount}\\d{12}\\b`
        // the tail of an ARN that Fn::Join puts together, as CloudFormation
        // JSON and synthesized templates write it:
        // ["arn:", {"Ref": "AWS::Partition"}, ":iam::1234…:root"]
        + `|(?<![\\w:./-]):[a-z][a-z0-9-]{1,60}:(?:${region}|\\*)?:${notPlaceholderAccount}\\d{12}\\b`
        // a CDK environment: aws://1234…/us-east-1
        + `|aws://${notPlaceholderAccount}\\d{12}\\b`
        + ')',
      'gi',
    ),
  ],
  [
    'AWS account ID in a service hostname',
    // An ECR registry, the account's console sign-in page, S3 Control.
    new RegExp(`(?<![A-Za-z0-9])${notPlaceholderAccount}\\d{12}\\.(?:dkr[.-]ecr|signin\\.aws|s3-control)\\b`, 'gi'),
  ],
  [
    'AWS account ID in a resource name',
    // name-1234…-us-east-1, as CDK and many templates name a bucket; and a
    // bucket whose name ends in an ID, where S3 names it: s3://name-1234…/,
    // arn:aws:s3:::name-1234…
    new RegExp(
      `(?<![A-Za-z0-9])${notPlaceholderAccount}\\d{12}-(?:${region}(?!\\d)|\\$?\\{[^{}\\n]{0,100}region[^{}\\n]{0,100}\\}|\\$\\w*region)`
        + `|(?:s3://|:s3:::)[a-z0-9.-]{0,50}?(?<![a-z0-9])${notPlaceholderAccount}\\d{12}(?![a-z0-9])`,
      'gi',
    ),
  ],
  ['CloudFront deployment hostname', /\b[a-z0-9]{10,}\.cloudfront\.net\b/gi],
  ['API Gateway deployment hostname', /\b[a-z0-9]{8,}\.execute-api\.[a-z0-9-]+\.amazonaws\.com\b/gi],
  [
    'Load balancer deployment hostname',
    // name-id.region.elb.amazonaws.com and name-id.elb.region.amazonaws.com; the
    // ID is 6 to 10 digits or 16 hexadecimal characters.
    new RegExp(
      `${labelStart}[a-z0-9][a-z0-9-]*-(?:\\d{6,10}|[0-9a-f]{16})\\.(?:${region}\\.elb|elb\\.${region})\\.amazonaws\\.com\\b`,
      'gi',
    ),
  ],
  [
    'Cognito hosted domain',
    new RegExp(`${labelStart}[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\\.auth(?:-fips)?\\.${region}\\.amazoncognito\\.com\\b`, 'gi'),
  ],
  [
    'AgentCore gateway hostname',
    // {gateway-id}.gateway.bedrock-agentcore.{region}.amazonaws.com
    new RegExp(
      `${labelStart}[a-z0-9][a-z0-9-]*\\.gateway\\.bedrock-agentcore(?:-fips)?\\.${region}\\.amazonaws\\.com\\b`,
      'gi',
    ),
  ],
  [
    'Cognito user-pool ID',
    // A Region, an underscore, and the nine letters and digits Cognito
    // generates. A generated ID mixes case and digits; a word after a Region
    // and an underscore (us-east-1_something, us-east-1_Resources) is not one.
    new RegExp(`(?<![A-Za-z0-9-])${region}_(?![A-Za-z][a-z]{8})[A-Za-z0-9]{9}(?![A-Za-z0-9])`, 'g'),
  ],
  [
    'Cognito app client ID',
    // On its field name only: clientId, client_id, OAUTH_CLIENT_ID, --client-id.
    // A generated ID is 25 or 26 lower-case letters and digits, with both.
    // The ID is the first group: the field name is context.
    /(?:client|CLIENT|Client)[\s_-]?(?:id|ID|Id)(?:\\?["'`])?(?:\s*[:=]\s*|\s+)(?:\\?["'`])?((?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{25,26})(?![A-Za-z0-9_-])/g,
  ],
];

// Values that are visibly not real: masked, redacted, an alphabet run in place
// of a generated ID (name-abcdefghij), or a host named as an example
// (example…, your-…). An account ID has no such form: only the three
// placeholders are exempt, whatever stands beside the ID.
function isPlaceholder(label, identifier) {
  if (label.startsWith('AWS account ID')) return false;
  return /(?:X{4,}|REDACTED|abcdefghij)/i.test(identifier) || /^(?:example|your-)/i.test(identifier);
}

// Findings in one file's text: [{ path, line, label, match }].
export function identifierFindings(path, text) {
  const findings = [];
  for (const [label, regex] of identifierPatterns) {
    for (const match of text.matchAll(regex)) {
      if (isPlaceholder(label, match[1] ?? match[0])) continue;
      const line = text.slice(0, match.index).split('\n').length;
      findings.push({ path, line, label, match: match[0] });
    }
  }
  return findings;
}

// Binary files are decoded too: the patterns are ASCII, and a file is not
// exempt because it holds a byte that is not text. UTF-16 is recognized by its
// byte-order mark; everything else is read as UTF-8.
function decode(buffer) {
  if (buffer.length >= 2 && buffer[0] === 0xff && buffer[1] === 0xfe) return buffer.toString('utf16le');
  if (buffer.length >= 2 && buffer[0] === 0xfe && buffer[1] === 0xff) {
    return Buffer.from(buffer.subarray(0, buffer.length - (buffer.length % 2))).swap16().toString('utf16le');
  }
  return buffer.toString('utf8');
}

// Every tracked file under `root`. Returns { findings, files }; throws when
// git cannot list the files, so a scan that read nothing never passes.
export function scanTrackedFiles(root) {
  const tracked = spawnSync('git', ['ls-files', '-z'], {
    cwd: root,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  });
  if (tracked.status !== 0) {
    throw new Error(`unable to enumerate tracked files: ${(tracked.stderr || tracked.error?.message || '').trim()}`);
  }
  const findings = [];
  let files = 0;
  for (const path of tracked.stdout.split('\0').filter(Boolean)) {
    const absolute = resolve(root, path);
    // Tracked but deleted in the working tree, a symlink, or a submodule:
    // there is no file content of this repository to read.
    const stat = lstatSync(absolute, { throwIfNoEntry: false });
    if (!stat?.isFile()) continue;
    findings.push(...identifierFindings(path, decode(readFileSync(absolute))));
    files += 1;
  }
  return { findings, files };
}
