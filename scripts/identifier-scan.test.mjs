// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Run with: node --test scripts/identifier-scan.test.mjs
//
// Identifiers that must be found are assembled at run time, so this file
// itself stays clean under the scan it tests.

import assert from 'node:assert/strict';
import { test } from 'node:test';
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { identifierFindings, placeholderAccountIds, scanTrackedFiles } from './identifier-scan.mjs';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const account = ['4071', '8829', '3356'].join('');
const arn = ['arn', 'aws', 'iam', '', account, 'role/deploy'].join(':');
const poolId = ['us-east-1', 'a1B2c3D4e'].join('_');
const cloudFrontHost = ['d3k9x7q2m4n8p1', 'cloudfront', 'net'].join('.');
const apiHost = ['a1b2c3d4e5', 'execute-api', 'eu-west-1', 'amazonaws', 'com'].join('.');

// Git settings of whoever runs the tests (a hook, a rebase) must not point the
// temporary repositories at the real one.
const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => !name.startsWith('GIT_')));

function git(cwd, ...args) {
  const result = spawnSync('git', args, { cwd, env, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
  assert.equal(result.status, 0, `git ${args.join(' ')}: ${result.stderr}`);
  return result.stdout;
}

function withTempDir(run) {
  const dir = mkdtempSync(join(tmpdir(), 'identifier-scan-'));
  try {
    return run(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

function labels(text) {
  return identifierFindings('file', text).map((finding) => finding.label);
}

test('an account ID is found in an ARN and in account fields, as code writes them', () => {
  const cases = [
    `const role = '${arn}';`,
    `{"Resource": "arn:aws-cn:s3:cn-north-1:${account}:accesspoint/x"}`,
    `account: '${account}'`,
    `"account": "${account}"`,
    `AWS_ACCOUNT_ID=${account}`,
    `accountId = \`${account}\``,
    `Account ID: ${account}`,
    `CDK_DEFAULT_ACCOUNT: "${account}"`,
    `{"body": "{\\"Account\\":\\"${account}\\"}"}`,
  ];
  for (const text of cases) {
    assert.deepEqual(labels(text), ['AWS account ID in an ARN/account field'], text);
  }
});

test('the placeholder account IDs are exempt in every form', () => {
  assert.deepEqual(placeholderAccountIds, ['000000000000', '111111111111', '123456789012']);
  for (const id of placeholderAccountIds) {
    for (const text of [`arn:aws:iam::${id}:role/x`, `account: '${id}'`, `-c account=${id}`, `"account": "${id}"`]) {
      assert.deepEqual(labels(text), [], text);
    }
  }
});

test('only the exact placeholders are exempt', () => {
  // Twelve digits that differ from a placeholder in the last one are a real ID;
  // thirteen digits are no account ID at all.
  assert.deepEqual(labels(`account=${placeholderAccountIds[1].slice(0, 11)}2`).length, 1);
  assert.deepEqual(labels(`account=${account}7`), []);
});

test('there is no bare 12-digit pattern', () => {
  const run = account;
  for (const text of [
    `<path d="M${run} 12.5L${run},4"/>`,
    `--hash=sha256:62698275682bf${run}c9181e789030a2d516071f5b8f3c23c170cd0fc`,
    `const epochMillis = ${run};`,
    `"version": "${run}"`,
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
});

test('deployment hostnames and a Cognito pool ID are found', () => {
  assert.deepEqual(labels(`origin: 'https://${cloudFrontHost}/'`), ['CloudFront deployment hostname']);
  assert.deepEqual(labels(`fetch("https://${apiHost}/prod")`), ['API Gateway deployment hostname']);
  for (const region of ['us-east-1', 'eu-central-1', 'ap-southeast-2', 'sa-east-1']) {
    assert.deepEqual(labels(`USER_POOL_ID=${[region, 'a1B2c3D4e'].join('_')}`), ['Cognito user-pool ID'], region);
  }
});

test('masked and example values are exempt, a real value beside them is not', () => {
  for (const text of [
    'cognito-idp.us-east-1.amazonaws.com/us-east-1_XXXXXXX/.well-known',
    '"USER_POOL_ID": "us-east-1_XXXXXXXXX"',
    '"USER_POOL_ID": "us-east-1_XXXXa1B2c"',
    '"USER_POOL_ID": "us-east-1_EXAMPLE"',
    '"USER_POOL_ID": "us-east-1_test"',
    '"USER_POOL_ID": "us-east-1_REDACTED"',
    'https://REDACTED.execute-api.us-east-1.amazonaws.com/prod',
    'https://dXXXXXXXXXXXXX.cloudfront.net/',
    'https://your-domain.auth.us-east-1.amazoncognito.com/login',
    'https://example.auth.us-east-1.amazoncognito.com/login',
    'http://example-alb-1234567890.us-east-1.elb.amazonaws.com',
    'https://research-abcdefghij.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp',
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
  assert.deepEqual(labels(`us-east-1_EXAMPLE ${poolId}`), ['Cognito user-pool ID']);
  // Three X are no mask, and a marker inside a name is no marker at its start.
  assert.deepEqual(labels(['us-east-1', 'XXXa1B2c3'].join('_')), ['Cognito user-pool ID']);
  assert.deepEqual(
    labels(`https://${['my-example', 'auth', 'us-east-1', 'amazoncognito', 'com'].join('.')}`),
    ['Cognito hosted domain'],
  );
});

test('an account ID has no masked form: a marker beside it does not hide it', () => {
  for (const text of [
    `"AWS": ["arn:aws:iam::${placeholderAccountIds[2]}:role/REDACTED", "${account}"]`,
    `accounts: [XXXXXXXXXXXX, ${account}]`,
    `accounts: [ "xxxx-team", "${account}" ]`,
    `AWS: ["abcdefghij", "${account}"]`,
    `arn:aws:s3:REDACTED:${account}:x`,
    `arn:\${XXXX}:iam::${account}:root`,
    `example-${account}-us-east-1`,
  ]) {
    assert.equal(labels(text).length, 1, text);
  }
});

test('a pool ID has the form Cognito generates; a word after a Region and an underscore is prose', () => {
  for (const text of [
    'the bucket us-east-1_bucket and the table eu-west-1_sessions',
    'us-east-1_something',
    'us-west-2_my_stack_name',
    'us-east-1_Bucket',
    // Nine letters: a word, also with a capital first.
    'us-east-1_Resources',
    'eu-west-1_snapshots',
    // Nine letters and digits followed by more of them are a longer name.
    `${poolId}more`,
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
  for (const suffix of ['a1B2c3D4e', 'AbCdEfGhI', '123456789', 'abcdefgh1', 'zyxwvutsR']) {
    for (const text of [
      `USER_POOL_ID=${['us-east-1', suffix].join('_')}`,
      `https://cognito-idp.eu-west-2.amazonaws.com/${['eu-west-2', suffix].join('_')}/.well-known/jwks.json`,
      `userpool/${['us-gov-west-1', suffix].join('_')}`,
      `POOL_${['us-east-1', suffix].join('_')}_CLIENT`,
    ]) {
      assert.deepEqual(labels(text), ['Cognito user-pool ID'], text);
    }
  }
});

// Each context below is red with an ID that is no placeholder and green with
// each of the three placeholders.
function redAndGreen(label, texts) {
  for (const text of texts) {
    assert.deepEqual(labels(text(account)), [label], text(account));
    for (const id of placeholderAccountIds) {
      assert.deepEqual(labels(text(id)), [], text(id));
    }
  }
}

const accountLabel = 'AWS account ID in an ARN/account field';

test('1. a bare account ID as an IAM principal, alone and in a list', () => {
  redAndGreen(accountLabel, [
    (id) => `"Principal": {"AWS": "${id}"}`,
    (id) => `{"Principal":{"AWS":["${id}"]}}`,
    (id) => `"AWS": [\n  "${placeholderAccountIds[2]}",\n  "${id}"\n]`,
    (id) => `"AWS": ["arn:aws:iam::${placeholderAccountIds[2]}:root", "${id}"]`,
    (id) => `Principal:\n  AWS: '${id}'`,
    (id) => `Principal:\n  AWS:\n    - "${placeholderAccountIds[0]}"\n    - "${id}"`,
    (id) => `{"body": "{\\"AWS\\":\\"${id}\\"}"}`,
    (id) => `principals: [new iam.AccountPrincipal('${id}')]`,
    (id) => `Principal:\n  AWS:\n    - ${placeholderAccountIds[2]} # dev\n    # prod\n    - ${id} # prod`,
    (id) => `Principal:\n  AWS:\n    - !Sub "arn:aws:iam::${placeholderAccountIds[2]}:root"\n    - "${id}"`,
    (id) => `Principal:\n  AWS: # trusted\n    - "${id}"`,
    (id) => `statement.Principal.AWS = "${id}";`,
    (id) => `"AWS": [${`"arn:aws:iam::${placeholderAccountIds[2]}:role/reader", `.repeat(30)}"${id}"]`,
  ]);
  // The ID ends where its digits end: a sentence, a suffix.
  for (const tail of ['.', '-prod', '.json', ',']) {
    assert.deepEqual(labels(`"AWS": "${account}${tail}`), [accountLabel], tail);
  }
  // AWS as part of another name is no principal key.
  assert.deepEqual(labels(`MY_AWS=${account}`), []);
  assert.deepEqual(labels(`"AWS::Lambda::Function": ${account}`), []);
});

test('2. an account ID in an ECR registry host and in a sign-in host', () => {
  const [ecr, signin] = [['dkr', 'ecr'].join('.'), ['signin', 'aws'].join('.')];
  redAndGreen('AWS account ID in a service hostname', [
    (id) => `FROM ${id}.${ecr}.us-east-1.amazonaws.com/open-webui:latest`,
    (id) => `image: "${id}.${ecr}.eu-central-1.amazonaws.com/app@sha256:0f"`,
    (id) => `docker login ${id}.${ecr}.\${AWS_REGION}.amazonaws.com`,
    (id) => `https://${id}.${signin}.amazon.com/console`,
    (id) => `${id}.${['dkr', 'ecr-fips'].join('.')}.us-east-1.amazonaws.com/app`,
    (id) => `${id}.${['dkr', 'ecr'].join('-')}.us-east-1.on.aws/app`,
    (id) => `https://${id}.${['s3', 'control'].join('-')}.us-east-1.amazonaws.com/v20180820/jobs`,
  ]);
  // Twelve digits at the end of a longer run are not an account ID.
  assert.deepEqual(labels(`9${account}.${ecr}.us-east-1.amazonaws.com`), []);
});

test('3. an account ID in an ARN whose fields are variables', () => {
  redAndGreen(accountLabel, [
    (id) => `!Sub "arn:\${AWS::Partition}:iam::${id}:role/deploy"`,
    (id) => `\`arn:\${Aws.PARTITION}:iam::${id}:root\``,
    (id) => `\`arn:\${cdk.Aws.PARTITION}:logs:\${cdk.Aws.REGION}:${id}:log-group:*\``,
    (id) => `"arn:\${partition}:sts::${id}:assumed-role/x"`,
    (id) => `f"arn:{partition}:lambda:{region}:${id}:function:f"`,
    (id) => `"arn:$PARTITION:sqs:$AWS_REGION:${id}:queue"`,
    (id) => `!Sub "arn:aws:kms:\${AWS::Region}:${id}:key/*"`,
    (id) => `"Resource": "arn:*:iam::${id}:role/*"`,
    (id) => `"arn:{{partition}}:iam::${id}:root"`,
    (id) => `"arn:%s:iam::${id}:root" % partition`,
    (id) => `arn:<partition>:iam::${id}:root`,
    (id) => `"arn:#{partition}:s3:#{region}:${id}:accesspoint/x"`,
    (id) => `npx cdk bootstrap aws://${id}/us-east-1`,
  ]);
});

test('4. account IDs in fields with another name, alone and in lists', () => {
  redAndGreen(accountLabel, [
    (id) => `"OwnerId": "${id}"`,
    (id) => `owner_id = "${id}"`,
    (id) => `OWNER_ID=${id}`,
    (id) => `"Owners": ["${id}"]`,
    (id) => `owners: [${id}]`,
    (id) => `aws ec2 describe-images --owners ${placeholderAccountIds[1]} ${id}`,
    (id) => `OWNERS="${id}"`,
    (id) => `accounts: ['${placeholderAccountIds[2]}', '${id}']`,
    (id) => `"Accounts": [\n  "${placeholderAccountIds[0]}",\n  "${placeholderAccountIds[2]}",\n  "${id}"\n]`,
    (id) => `accounts:\n  - ${placeholderAccountIds[2]}\n  - ${id}\n`,
    (id) => `ACCOUNTS=(${placeholderAccountIds[2]} ${id})`,
    (id) => `account_ids = ["${id}"]`,
    (id) => `accountIds: ["${id}"]`,
    (id) => `ACCOUNT_IDS=${placeholderAccountIds[2]},${id}`,
    (id) => `"ExpectedBucketOwner": "${id}"`,
    (id) => `aws ec2 describe-images --owners self ${id}`,
    (id) => `owners:\n  - "${placeholderAccountIds[2]}"  # sandbox\n  - "${id}"`,
    (id) => `<OwnerId>${id}</OwnerId>`,
    (id) => `if (stack.account === '${id}') {`,
    (id) => `ACCOUNT="\${AWS_ACCOUNT_ID:-${id}}"`,
    (id) => `accounts: [\n  ${placeholderAccountIds[2]}, // dev\n  ${id}, // prod\n]`,
  ]);
  // The ID ends where its digits end, as it did before lists were read.
  for (const text of [`Account ID: ${account}.`, `account ${account}-prod`, `ACCOUNT_ID=${account}.json`, `owners: ${account}-x`]) {
    assert.deepEqual(labels(text), [accountLabel], text);
  }
  // A YAML list ends at the first line that is no member of it.
  assert.deepEqual(labels(`accounts:\n  - ${placeholderAccountIds[2]}\nretries:\n  - ${account}`), []);
  // A list ends at its bracket: what follows is not a member.
  assert.deepEqual(labels(`accounts: ['${placeholderAccountIds[2]}']\nconst epochMillis = [${account}];`), []);
});

test('3. an ARN that Fn::Join puts together: the tail holds the account ID', () => {
  redAndGreen(accountLabel, [
    (id) => `{"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, ":iam::${id}:root"]]}`,
    (id) => `!Join ['', ['arn:', !Ref AWS::Partition, ':iam::${id}:root']]`,
    (id) => `'arn:', { Ref: 'AWS::Partition' }, ':bedrock-agentcore:us-east-1:${id}:gateway/*',`,
    (id) => `- :sns:*:${id}:alerts`,
    (id) => `["arn:aws", ":logs:eu-central-1:${id}:log-group:*"]`,
  ]);
  // Not an ARN's tail: a resource type, a time, a ratio, a path.
  for (const text of [
    `AWS::IAM::${account}`,
    `at 12:30:${account}`,
    `x:y:${account}`,
    `host:iam:other:${account}`,
    `':iam:other:${account}'`,
    `/a:iam::${account}`,
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
});

test('4. account IDs in a map under an account field', () => {
  redAndGreen(accountLabel, [
    (id) => `accounts: { dev: '${id}' }`,
    (id) => `"accounts": {"dev": "000000000000", "prod": "${id}"}`,
    (id) => `const accounts = {\n  dev: '${id}',\n};`,
    (id) => `ACCOUNTS=(${id})`,
    (id) => `owners = ("self", "${id}")`,
  ]);
  // Prose has no separator before the bracket; a closed map ends the field.
  for (const text of [
    `the account (created ${account})`,
    `an owner {see ${account}}`,
    `accounts: {} and ${account}`,
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
});

test('5. an account ID that ends a bucket name, in an S3 URI and an S3 ARN', () => {
  redAndGreen('AWS account ID in a resource name', [
    (id) => `s3://my-logs-${id}/prefix/`,
    (id) => `aws s3 ls s3://${id}`,
    (id) => `s3://logs.${id}-archive/key`,
    (id) => `arn:aws:s3:::my-logs-${id}/*`,
    (id) => `"arn:\${AWS::Partition}:s3:::assets-${id}"`,
  ]);
  for (const text of [
    `s3://my-logs/2026/${account}/file`,
    `s3://my-logs-${account}0/`,
    `s3://my-logs-a${account}/`,
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
});

test('the account fields found before are still found', () => {
  redAndGreen(accountLabel, [
    (id) => `account: '${id}'`,
    (id) => `CDK_DEFAULT_ACCOUNT=${id}`,
    (id) => `AWS_ACCOUNT_ID=${id}`,
    (id) => `"Condition": {"StringEquals": {"aws:SourceAccount": "${id}"}}`,
  ]);
});

test('5. an account ID as a suffix in a name, before a Region', () => {
  redAndGreen('AWS account ID in a resource name', [
    (id) => `arn:aws:s3:::open-webui-assets-${id}-us-east-1`,
    (id) => `bucketName: 'cdk-hnb659fds-assets-${id}-eu-central-1'`,
    (id) => `s3://logs-${id}-us-gov-west-1/prefix/`,
    (id) => `BUCKET=artifacts-${id}-\${AWS_REGION}`,
    (id) => `!Sub "data-${id}-\${AWS::Region}"`,
  ]);
  for (const name of [
    'af-south-1', 'ap-northeast-3', 'ca-central-1', 'cn-north-1', 'eu-north-1', 'eusc-de-east-1', 'il-central-1',
    'me-south-1', 'mx-central-1', 'sa-east-1', 'us-gov-east-1', 'us-iso-east-1', 'us-isob-east-1', 'us-east-1a',
    '$AWS_REGION', '$region', '{region}',
  ]) {
    assert.deepEqual(labels(`assets-${account}-${name}`), ['AWS account ID in a resource name'], name);
    assert.deepEqual(labels(`assets-${placeholderAccountIds[2]}-${name}`), [], name);
  }
  // Not a whole 12-digit token, or no Region after it.
  assert.deepEqual(labels(`build-7${account}-us-east-1`), []);
  assert.deepEqual(labels(`assets-${account}-user-data`), []);
  assert.deepEqual(labels(`assets-${account}-\${suffix}`), []);
});

test('6. a load balancer, a Cognito hosted domain, and an AgentCore gateway host', () => {
  const elb = (...labelsOfHost) => [...labelsOfHost, 'amazonaws', 'com'].join('.');
  for (const host of [
    elb('open-webui-alb-1234567890', 'us-east-1', 'elb'),
    elb('internal-open-webui-alb-987654321', 'eu-west-1', 'elb'),
    elb('open-webui-nlb-0a1b2c3d4e5f6a7b', 'elb', 'us-east-2'),
    elb('dualstack.open-webui-alb-1234567890', 'us-east-1', 'elb'),
    elb('a-123456', 'us-east-1', 'elb'),
    elb('Open-WebUI-ALB-1234567890', 'US-EAST-1', 'ELB'),
  ]) {
    const found = identifierFindings('file', `ORIGIN=http://${host}/`);
    assert.deepEqual(found.map((finding) => finding.label), ['Load balancer deployment hostname'], host);
  }
  for (const host of [
    ['open-webui-prod', 'auth', 'us-east-1', 'amazoncognito', 'com'].join('.'),
    ['acme', 'auth-fips', 'us-gov-west-1', 'amazoncognito', 'com'].join('.'),
  ]) {
    assert.deepEqual(labels(`https://${host}/oauth2/token`), ['Cognito hosted domain'], host);
  }
  for (const host of [
    ['open-webui-gateway-k3m9x2p7q1', 'gateway', 'bedrock-agentcore', 'us-east-1', 'amazonaws', 'com'].join('.'),
    ['search-0a1b2c3d4e', 'gateway', 'bedrock-agentcore', 'ap-southeast-2', 'amazonaws', 'com'].join('.'),
    ['search-0a1b2c3d4e', 'gateway', 'bedrock-agentcore-fips', 'us-east-1', 'amazonaws', 'com'].join('.'),
  ]) {
    assert.deepEqual(labels(`URL = "https://${host}/mcp"`), ['AgentCore gateway hostname'], host);
  }
});

test('hosts written with variables, service names, and marked examples are not deployments', () => {
  for (const text of [
    // What the sample's own code and comments hold.
    '`${cognitoDomainPrefix}.auth.${env.region}.amazoncognito.com`',
    'e.g. open-webui-<acct>.auth.<region>.amazoncognito.com',
    'https://{gateway-id}.gateway.bedrock-agentcore.{region}.amazonaws.com',
    'https://research-abcdefghij.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp',
    // Service principals and endpoints.
    'elasticloadbalancing.amazonaws.com',
    'bedrock-agentcore.amazonaws.com',
    'bedrock-agentcore-control.us-east-1.amazonaws.com',
    'cognito-idp.us-east-1.amazonaws.com',
    // A load balancer whose name is a variable, or that has no generated ID.
    '${LoadBalancer.DNSName}',
    'http://<alb-name>.us-east-1.elb.amazonaws.com',
    'http://open-webui-alb.us-east-1.elb.amazonaws.com',
    'http://open-webui-12345.us-east-1.elb.amazonaws.com',
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
});

test('a Cognito app client ID is found on its field name only', () => {
  const clientId = ['4f7k2m9q1r8s', '3t6v5w0x1y2z', 'ab'].join('');
  assert.equal(clientId.length, 26);
  for (const text of [
    `clientId: '${clientId}'`,
    `"client_id": "${clientId}"`,
    `OAUTH_CLIENT_ID=${clientId}`,
    `COGNITO_CLIENT_ID="${clientId}"`,
    `--client-id ${clientId}`,
    `/logout?client_id=${clientId}&logout_uri=https://example.com`,
    `"ClientId": "${clientId}"`,
    `client_id: ${clientId.slice(0, 25)}`,
    // A marker in the field's name is not one in the ID.
    `xxxx_client_id=${clientId}`,
  ]) {
    assert.deepEqual(labels(text), ['Cognito app client ID'], text);
  }
  for (const text of [
    // The same characters with no field name.
    `etag: ${clientId}`,
    // What the sample holds on these fields.
    'OAUTH_CLIENT_ID=your-cognito-client-id',
    '"CLIENT_ID": "example-client-id"',
    'client_id: cfg.clientId,',
    'CLIENT_ID=$(stack_output "OpenWebUI-Auth" "UserPoolClientId")',
    // Letters only, digits only, or a longer or shorter value are not the
    // generated form.
    'clientId: bcdefghijklmnopqrstuvwxyza',
    `client_id=${'1234567890'.repeat(3).slice(0, 26)}`,
    `client_id=${clientId}0`,
    `client_id=${clientId.slice(0, 24)}`,
    `client_id=${clientId}_x`,
    // Masked.
    `clientId: xxxx${clientId.slice(4)}`,
  ]) {
    assert.deepEqual(labels(text), [], text);
  }
});

test('long runs of spaces, hyphens, and list members do not slow the scan', () => {
  // Each of these takes seconds or more with a pattern that can match the same
  // run in many ways, or that reads on without a bound; together they take
  // well under a second.
  const started = Date.now();
  for (const text of [
    `account${' '.repeat(100000)}x`,
    `client id${' '.repeat(100000)}x`,
    `${'a-'.repeat(100000)}.elb`,
    `${'a-'.repeat(100000)}.auth`,
    `${'a-'.repeat(100000)}.gateway`,
    'account('.repeat(100000),
    `arn:{${'x'.repeat(100)}`.repeat(2000),
    `arn:${'x'.repeat(100000)}`,
    `arn:aws:${'{{a}}'.repeat(20000)}`,
    `${`${placeholderAccountIds[2].slice(0, 11)}3-{`.repeat(20000)}`,
    `accounts:\n  - x${' '.repeat(100000)}\n  y`,
    `accounts:\n${`  - ${placeholderAccountIds[2]}\n`.repeat(20000)}x`,
    `arn:aws:${'${a}$b'.repeat(20000)}`,
    // Many list lines that each end in a field name: each list is read at
    // most 50 lines deep, not to its end.
    '- Each change is reviewed by the owner\n'.repeat(20000),
    '- AWS:\n'.repeat(50000),
    `${`owner\n${`- ${'x'.repeat(2000)}\n`.repeat(50)}`.repeat(20)}`,
    `owner = {${' x'.repeat(50000)}`,
    'owner: {'.repeat(50000),
    `${':a'.repeat(50000)}`,
    `s3://${'a-'.repeat(50000)}`,
    's3://a-'.repeat(30000),
  ]) {
    assert.deepEqual(labels(text), []);
  }
  assert.ok(Date.now() - started < 5000, `${Date.now() - started} ms`);
});

test('a finding names its file, line, and match', () => {
  assert.deepEqual(identifierFindings('infra/lib/a.ts', `// one\n// two\nconst a = '${arn}';\n`), [
    {
      path: 'infra/lib/a.ts',
      line: 3,
      label: 'AWS account ID in an ARN/account field',
      match: `arn:aws:iam::${account}`,
    },
  ]);
});

test('every tracked file is read, whatever its type; untracked files are not', () => {
  withTempDir((dir) => {
    git(dir, 'init', '-q');
    const planted = {
      'lib/stack.ts': `export const role = '${arn}';\n`,
      'config/settings.json': `${JSON.stringify({ roleArn: arn })}\n`,
      '.github/workflows/ci.yml': `env:\n  CDK_DEFAULT_ACCOUNT: '${account}'\n`,
      'deploy.sh': `#!/bin/sh\nexport POOL=${poolId}\n`,
      'handler.py': `HOST = "${apiHost}"\n`,
      'Dockerfile': `ENV ORIGIN=${cloudFrontHost}\n`,
      'docs/guide.md': `Role: ${arn}\n`,
    };
    for (const [path, text] of Object.entries(planted)) {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), text);
    }
    // A file with bytes that are not text is read like any other.
    writeFileSync(join(dir, 'blob.bin'), Buffer.concat([Buffer.from([0, 255, 0, 137]), Buffer.from(arn), Buffer.from([0])]));
    writeFileSync(join(dir, 'clean.ts'), `export const role = 'arn:aws:iam::${placeholderAccountIds[2]}:role/x';\n`);
    // A tracked symlink is not a second copy of what it points to.
    symlinkSync('lib/stack.ts', join(dir, 'link.ts'));
    // UTF-16 text, in either byte order, is read as text.
    const utf16 = Buffer.from(`\ufeffrole = ${arn}\n`, 'utf16le');
    writeFileSync(join(dir, 'utf16le.txt'), utf16);
    writeFileSync(join(dir, 'utf16be.txt'), Buffer.from(utf16).swap16());
    git(dir, 'add', '-A');
    writeFileSync(join(dir, 'untracked.ts'), `export const role = '${arn}';\n`);
    // Tracked, then deleted from the working tree: nothing to read, no crash.
    writeFileSync(join(dir, 'gone.ts'), 'export {};\n');
    git(dir, 'add', 'gone.ts');
    rmSync(join(dir, 'gone.ts'));

    const { findings, files } = scanTrackedFiles(dir);
    assert.deepEqual(
      findings.map((finding) => finding.path).sort(),
      [...Object.keys(planted), 'blob.bin', 'utf16le.txt', 'utf16be.txt'].sort(),
    );
    assert.equal(files, Object.keys(planted).length + 4);
  });
});

// Outside any repository, even when the temporary directory is inside one.
function withoutRepository(run) {
  return withTempDir((dir) => {
    const before = process.env.GIT_CEILING_DIRECTORIES;
    process.env.GIT_CEILING_DIRECTORIES = dirname(dir);
    try {
      return run(dir);
    } finally {
      if (before === undefined) delete process.env.GIT_CEILING_DIRECTORIES;
      else process.env.GIT_CEILING_DIRECTORIES = before;
    }
  });
}

test('a directory git cannot list is an error, not a clean scan', () => {
  withoutRepository((dir) => {
    assert.throws(() => scanTrackedFiles(dir), /unable to enumerate tracked files/);
  });
});

// The documented command itself, on a copy of this repository's tracked files.
function copyRepository(dir) {
  const paths = git(repo, 'ls-files', '-z').split('\0').filter(Boolean);
  // This test may run before its own files are tracked.
  for (const path of new Set([...paths, 'scripts/identifier-scan.mjs', 'scripts/source-headers.mjs', 'scripts/docs-integrity.mjs'])) {
    if (!existsSync(join(repo, path))) continue;
    mkdirSync(dirname(join(dir, path)), { recursive: true });
    copyFileSync(join(repo, path), join(dir, path));
  }
}

function integrityOnCopy(plant) {
  return withTempDir((dir) => {
    copyRepository(dir);
    for (const [path, text] of Object.entries(plant)) {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), text);
    }
    git(dir, 'init', '-q');
    git(dir, 'add', '-A');
    return spawnSync(process.execPath, ['scripts/docs-integrity.mjs'], { cwd: dir, env, encoding: 'utf8' });
  });
}

test('docs-integrity fails when the tracked files cannot be listed', () => {
  const result = withoutRepository((dir) => {
    copyRepository(dir);
    return spawnSync(process.execPath, ['scripts/docs-integrity.mjs'], {
      cwd: dir,
      env: { ...env, GIT_CEILING_DIRECTORIES: dirname(dir) },
      encoding: 'utf8',
    });
  });
  assert.equal(result.status, 1, result.stdout);
  assert.match(result.stderr, /public-identifier scan did not run: unable to enumerate tracked files/);
  assert.match(result.stderr, /source-header check did not run: unable to enumerate tracked files/);
});

test('docs-integrity passes on the repository as it is', () => {
  const result = integrityOnCopy({});
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /docs-integrity: OK .*\d+ tracked files scanned for identifiers/);
});

test('docs-integrity fails on a real-looking ARN planted in a .ts and in a .json file', () => {
  for (const [path, text] of [
    [
      'infra/lib/planted-stack.ts',
      `// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.\n// SPDX-License-Identifier: MIT-0\nexport const deployRole = '${arn}';\n`,
    ],
    ['infra/planted.json', `{\n  "roleArn": "${arn}"\n}\n`],
  ]) {
    const result = integrityOnCopy({ [path]: text });
    assert.equal(result.status, 1, `${path}: ${result.stdout}${result.stderr}`);
    const line = text.split('\n').findIndex((value) => value.includes(arn)) + 1;
    assert.ok(
      result.stderr.includes(`${path}:${line}: tracked file contains AWS account ID in an ARN/account field: arn:aws:iam::${account}`),
      result.stderr,
    );
    assert.match(result.stderr, /docs-integrity: FAILED \(1 issue\)/);
  }
});
