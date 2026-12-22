// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The Cognito app client's secret reaches the task with no step after
// `cdk deploy` and with its value in no template, held on the synthesized
// templates of the REAL composition root (bin/app.ts), for the default
// environment and for a named one:
//
//  1. No resource property and no output of any stack takes a `ClientSecret`
//     attribute. CloudFormation keeps a resource's resolved properties in the
//     stack's events, so a secret handed to a property can be read there for
//     as long as the stack lives. Until 2026-12 the Auth stack's secret took
//     the client's attribute; a change that brings that back fails here (and
//     in scripts/check_template_secrets.py, which the build runs).
//  2. The Auth stack holds one Secrets Manager secret with a name and a
//     description and no value: no SecretString and no GenerateSecretString.
//     Its logical id and name are pinned: the Compute stack imports its ARN.
//  3. The value comes from one function of the Auth stack
//     (auth/app-client-secret), called by one custom resource whose
//     properties name the client and the secret and whose attributes nothing
//     reads. Which client, secret and token address the function works on is
//     its environment's, not a request's. What its role may do is pinned, statement by
//     statement: three actions on the pool, two on the secret, and no read of
//     a secret's value. A change there is a decision, not a refactor.
//  4. The task definition's OAUTH_CLIENT_SECRET is that secret, and the task
//     definition carries the serial the Auth stack's resource has, so that a
//     new value starts new tasks. A resource of the Compute stack that comes
//     after the service has the same function delete the client's earlier
//     secret.
//  5. The value is in no output and no export.
//  6. The Compute stack holds no client secret of its own (its earlier
//     `cognito-client-secret` is gone). The execution role reads the Auth
//     secret and no other client secret; the task role reads neither.
//
// The synth needs no AWS credentials (see compute-stack-image.test.ts).

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { APP_CLIENT_SECRET_SERIAL_DEFAULT, checkedAppClientSecretSerial } from '../lib/app-client-secret-settings';
import { ADDRESS_ARGS, IMAGE_ARGS, NO_CONFIG_ARGS } from './offline';

const INFRA_DIR = path.join(__dirname, '..');

const OFFLINE_ARGS = [
  '--no-lookups',
  '-c', 'account=111111111111',
  '-c', 'region=us-east-1',
  '-c', 'cloudfrontPrefixListId=pl-3b927c52',
  // The app has no default image or address (test/offline.ts).
  ...IMAGE_ARGS,
  ...ADDRESS_ARGS,
  ...NO_CONFIG_ARGS,
  '-c', 'metering=off',
];

type Resource = { Type: string; Properties: Record<string, any>; [key: string]: any };
type Template = {
  Resources: Record<string, Resource>;
  Outputs?: Record<string, { Value: any; Export?: { Name: any } }>;
};
/** Templates by stack role: Network, Data, Auth, Gateway, Compute. */
type Templates = Record<string, Template>;
type Located = { stack: string; id: string; resource: Resource };

function synthAll(stackPrefix: string, extraArgs: string[]): Templates {
  const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-client-secret-test-'));
  try {
    execFileSync('npx', ['cdk', 'synth', '--quiet', '--output', outDir, ...OFFLINE_ARGS, ...extraArgs], {
      cwd: INFRA_DIR,
      stdio: ['ignore', 'pipe', 'pipe'],
      timeout: 180_000,
    });
    const templates: Templates = {};
    for (const file of fs.readdirSync(outDir).filter((f) => f.endsWith('.template.json'))) {
      const name = file.replace('.template.json', '');
      if (!name.startsWith(stackPrefix)) throw new Error(`unexpected stack ${name}`);
      templates[name.slice(stackPrefix.length)] = JSON.parse(fs.readFileSync(path.join(outDir, file), 'utf-8'));
    }
    return templates;
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }
}

/** Follow a `Ref` or a cross-stack `Fn::ImportValue` of a `Ref` to the resource it names. */
function resolve(templates: Templates, stack: string, value: any): Located {
  if (value && typeof value.Ref === 'string') {
    const resource = templates[stack].Resources[value.Ref];
    if (!resource) throw new Error(`${stack}: Ref ${value.Ref} names no resource`);
    return { stack, id: value.Ref, resource };
  }
  if (value && typeof value['Fn::ImportValue'] === 'string') {
    for (const [exporter, t] of Object.entries(templates)) {
      for (const output of Object.values(t.Outputs ?? {})) {
        if (output.Export?.Name === value['Fn::ImportValue']) return resolve(templates, exporter, output.Value);
      }
    }
  }
  throw new Error(`${stack}: cannot resolve ${JSON.stringify(value)} to a resource of this app`);
}

function ofType(templates: Templates, stack: string, type: string): Located[] {
  return Object.entries(templates[stack].Resources)
    .filter(([, r]) => r.Type === type)
    .map(([id, resource]) => ({ stack, id, resource }));
}

function key(located: Located): string {
  return `${located.stack}/${located.id}`;
}

/** Every place in the templates that takes the `ClientSecret` attribute of any resource. */
function clientSecretReferences(templates: Templates): string[] {
  const found: string[] = [];
  const walk = (node: any, where: string) => {
    if (typeof node === 'string') {
      // The string forms: Fn::GetAtt "Id.ClientSecret" and Fn::Sub "${Id.ClientSecret}".
      if (/\.ClientSecret\b/.test(node)) found.push(where);
      return;
    }
    if (Array.isArray(node)) {
      if (node.length === 2 && node[1] === 'ClientSecret' && /\/Fn::GetAtt$/.test(where)) found.push(where);
      node.forEach((item, i) => walk(item, `${where}/${i}`));
      return;
    }
    if (node && typeof node === 'object') {
      for (const [k, v] of Object.entries(node)) walk(v, `${where}/${k}`);
    }
  };
  for (const [stack, template] of Object.entries(templates)) walk(template, stack);
  return found;
}

/** Every place that reads an attribute of resource `id` (Fn::GetAtt, or `${id.…}` in an Fn::Sub). */
function attributeReads(templates: Templates, id: string): string[] {
  const found: string[] = [];
  const walk = (node: any, where: string) => {
    if (typeof node === 'string') {
      if (node.includes(`\${${id}.`) || (/\/Fn::GetAtt$/.test(where) && node.startsWith(`${id}.`))) found.push(where);
      return;
    }
    if (Array.isArray(node)) {
      if (node[0] === id && /\/Fn::GetAtt$/.test(where)) found.push(where);
      node.forEach((item, i) => walk(item, `${where}/${i}`));
      return;
    }
    if (node && typeof node === 'object') {
      for (const [k, v] of Object.entries(node)) walk(v, `${where}/${k}`);
    }
  };
  for (const [stack, template] of Object.entries(templates)) walk(template, stack);
  return found;
}

/** Whether an IAM action pattern (`*` and `?` wildcards, any case) allows reading a secret's value. */
function allowsSecretRead(pattern: string): boolean {
  const regex = new RegExp(
    '^' + pattern.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.') + '$',
    'i',
  );
  return ['secretsmanager:GetSecretValue', 'secretsmanager:BatchGetSecretValue'].some((a) => regex.test(a));
}

/** The secrets a role may read the value of, by its inline policies; `*` for a statement that names no secret. */
function secretsReadBy(templates: Templates, stack: string, roleArn: any): string[] {
  const roleId = roleArn['Fn::GetAtt'][0] as string;
  expect(templates[stack].Resources[roleId].Type).toBe('AWS::IAM::Role');
  // Everything the role is allowed comes from AWS::IAM::Policy resources in
  // its own stack: no managed policy and no inline `Policies` on the role.
  const role = templates[stack].Resources[roleId].Properties;
  expect(role.ManagedPolicyArns ?? []).toEqual([]);
  expect(role.Policies ?? []).toEqual([]);
  const statements = ofType(templates, stack, 'AWS::IAM::Policy')
    .filter((p) => (p.resource.Properties.Roles ?? []).some((r: any) => r.Ref === roleId))
    .flatMap((p) => p.resource.Properties.PolicyDocument.Statement as any[]);
  // An Allow written with NotAction or NotResource cannot be read as a list of secrets.
  expect(statements.filter((s) => s.Effect === 'Allow' && ('NotAction' in s || 'NotResource' in s))).toEqual([]);
  const reads = statements.filter(
    (s) => s.Effect === 'Allow' && [s.Action].flat().some((a: string) => allowsSecretRead(a)),
  );
  const secrets = new Set<string>();
  for (const statement of reads) {
    for (const resource of [statement.Resource].flat()) {
      secrets.add(resource === '*' ? '*' : key(resolve(templates, stack, resource)));
    }
  }
  return [...secrets].sort();
}

describe.each([
  ['the default environment', 'OpenWebUI-', [] as string[], 'open-webui/app-client-secret'],
  ['a named environment (-c environment=dev)', 'OpenWebUI-Dev-', ['-c', 'environment=dev'], 'open-webui/dev-app-client-secret'],
])('the app client secret, %s', (_name, stackPrefix, extraArgs, secretName) => {
  let templates: Templates;
  let secret: Located;
  let appClient: Located;
  let taskDefinition: Resource;

  beforeAll(() => {
    templates = synthAll(stackPrefix, extraArgs);
    const secrets = ofType(templates, 'Auth', 'AWS::SecretsManager::Secret');
    expect(secrets).toHaveLength(1);
    secret = secrets[0];
    const clients = ofType(templates, 'Auth', 'AWS::Cognito::UserPoolClient');
    expect(clients).toHaveLength(1);
    appClient = clients[0];
    const taskDefinitions = ofType(templates, 'Compute', 'AWS::ECS::TaskDefinition');
    expect(taskDefinitions).toHaveLength(1);
    taskDefinition = taskDefinitions[0].resource;
  }, 240_000);

  test('the Auth stack holds it, with a name and a description and no value', () => {
    // Exactly these properties: no SecretString, and no GenerateSecretString
    // either. The value is the function's to write (below).
    expect(secret.resource.Properties).toEqual({
      Name: secretName,
      Description: 'Cognito app client secret of Open WebUI (set by the function of the Auth stack)',
    });
    // The logical id is part of what is fixed: a new one is a replacement,
    // and the Compute stack imports this one's ARN.
    expect(secret.id).toBe('AppClientSecret0D509E1D');
  });

  test('the app client is not replaced: its logical id, GenerateSecret and user pool are pinned', () => {
    // A replaced client is a new client id: every session ends, and the
    // function is asked for a value on a client the tasks do not use yet.
    // What replaces an AWS::Cognito::UserPoolClient is a new logical id or a
    // change of one of its create-only properties, GenerateSecret and
    // UserPoolId; and UserPoolId changes when the pool gets a new logical id
    // (AWS::Cognito::UserPool declares no create-only property).
    const pools = ofType(templates, 'Auth', 'AWS::Cognito::UserPool');
    expect(pools).toHaveLength(1);
    const pinned = {
      clientLogicalId: appClient.id,
      GenerateSecret: appClient.resource.Properties.GenerateSecret,
      UserPoolId: appClient.resource.Properties.UserPoolId,
      userPoolLogicalId: pools[0].id,
    };
    try {
      expect(pinned).toEqual({
        clientLogicalId: 'OpenWebUIClient5DCC942E',
        GenerateSecret: true,
        UserPoolId: { Ref: 'OpenWebUIUserPoolFE4CF4A0' },
        userPoolLogicalId: 'OpenWebUIUserPoolFE4CF4A0',
      });
    } catch (error) {
      (error as Error).message =
        'This change replaces the Cognito app client. A replaced client has a new id and a new secret: ' +
        `everyone is signed out, and ${secretName} is written for a client the running tasks do not use. ` +
        'Replacing the client is planned as a change of its own, not made in passing.\n\n' +
        (error as Error).message;
      throw error;
    }
  });

  test("the task definition's OAUTH_CLIENT_SECRET is that secret", () => {
    const containers = taskDefinition.Properties.ContainerDefinitions as any[];
    expect(containers).toHaveLength(1);
    const entries = (containers[0].Secrets as any[]).filter((s) => s.Name === 'OAUTH_CLIENT_SECRET');
    expect(entries).toHaveLength(1);
    expect(key(resolve(templates, 'Compute', entries[0].ValueFrom))).toBe(key(secret));
    // And not also a plain environment value.
    expect((containers[0].Environment as any[]).map((e) => e.Name)).not.toContain('OAUTH_CLIENT_SECRET');
    // Nothing else in the task definition names it, or the Compute stack's earlier secret.
    const others = { ...taskDefinition.Properties, ContainerDefinitions: [{ ...containers[0], Secrets: [] }] };
    const rest = (containers[0].Secrets as any[]).filter((s) => s.Name !== 'OAUTH_CLIENT_SECRET');
    for (const text of [JSON.stringify(others), JSON.stringify(rest)]) {
      expect(text).not.toContain(JSON.stringify(entries[0].ValueFrom));
      expect(text).not.toContain('CognitoClientSecret');
    }
  });

  test('no resource property and no output takes a ClientSecret attribute', () => {
    expect(clientSecretReferences(templates)).toEqual([]);
  });

  test('the check the build runs passes on these templates and stops the attribute in a property', () => {
    // scripts/check_template_secrets.py: exit 0 with no hit, 1 with one.
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-template-secrets-'));
    let message = '';
    const check = (template: Template) => {
      const file = path.join(dir, 'Auth.template.json');
      fs.writeFileSync(file, JSON.stringify(template));
      try {
        execFileSync('python3', [path.join(INFRA_DIR, '..', 'scripts', 'check_template_secrets.py'), file], {
          stdio: ['ignore', 'pipe', 'pipe'],
        });
        return 0;
      } catch (error) {
        message = String((error as { stderr: Buffer }).stderr);
        return (error as { status: number }).status;
      }
    };
    try {
      expect(check(templates.Auth)).toBe(0);
      // Every stack's template, read from a directory as the build reads cdk.out.
      const all = path.join(dir, 'all');
      fs.mkdirSync(all);
      for (const [stack, template] of Object.entries(templates)) {
        fs.writeFileSync(path.join(all, `${stack}.template.json`), JSON.stringify(template));
      }
      const script = path.join(INFRA_DIR, '..', 'scripts', 'check_template_secrets.py');
      const said = execFileSync('python3', [script, all], { encoding: 'utf-8' });
      expect(said.split('\n').filter((line) => line.includes('.template.json'))).toHaveLength(Object.keys(templates).length);
      // What the Auth stack had until 2026-12.
      const before: Template = JSON.parse(JSON.stringify(templates.Auth));
      before.Resources[secret.id].Properties.SecretString = { 'Fn::GetAtt': [appClient.id, 'ClientSecret'] };
      expect(check(before)).toBe(1);
      // What a contributor reads when the check stops a build names a file of
      // this repository and a heading that file has.
      const pointer = message.trim().split('\n').pop()!.match(/\((\S+), "([^"]+)"\)$/);
      expect(pointer).not.toBeNull();
      const [, file, heading] = pointer!;
      expect(file).toBe('docs/AWS_DEPLOYMENT_GUIDE.md');
      // Headings only: a `# ` line inside a code fence is a comment.
      const guide = fs.readFileSync(path.join(INFRA_DIR, '..', file), 'utf-8').replace(/^```[\s\S]*?^```/gm, '');
      expect(guide.split('\n').filter((line) => /^#+ /.test(line)).map((line) => line.replace(/^#+ /, ''))).toContain(heading);
      // The file's own header names the same passage, and no other document.
      const header = fs.readFileSync(script, 'utf-8').split('"""')[1];
      expect(header.match(/docs\/\S+\.md\b/g)).toEqual([file]);
      expect(header).toContain(`${file}, "${heading}"`);
      // Both say the passage's way, a function of the stack: the sample has
      // no pipeline to write a value in.
      expect(message).toContain('have a function of the stack write the value');
      expect(header).toContain('a function of the stack that writes the value');
      expect(`${message}${header}`).not.toMatch(/pipeline/i);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  test('one function of the Auth stack sets the value: what its role may do is pinned', () => {
    const functions = ofType(templates, 'Auth', 'AWS::Lambda::Function');
    expect(functions).toHaveLength(1);
    const fn = functions[0];
    // Which pool, client, secret and token address it works on is its own
    // environment's: a request cannot name others (auth/app-client-secret).
    // The token address is the one of this stack's domain, written out.
    const [domain] = ofType(templates, 'Auth', 'AWS::Cognito::UserPoolDomain');
    const prefix = domain.resource.Properties.Domain;
    expect(prefix).toMatch(/^open-webui-(dev-)?\d{12}$/);
    expect(fn.resource.Properties.Environment).toEqual({
      Variables: {
        USER_POOL_ID: appClient.resource.Properties.UserPoolId,
        CLIENT_ID: { Ref: appClient.id },
        SECRET_ARN: { Ref: secret.id },
        TOKEN_URL: {
          'Fn::Join': ['', [`https://${prefix}.auth.`, { Ref: 'AWS::Region' }, '.amazoncognito.com/oauth2/token']],
        },
        // A callback the client has: its first.
        REDIRECT_URI: appClient.resource.Properties.CallbackURLs[0],
      },
    });
    expect(typeof appClient.resource.Properties.CallbackURLs[0]).toBe('string');
    expect(fn.resource.Properties.Handler).toBe('index.handler');
    // The function ends itself inside its time (RESERVE_SECONDS in index.py).
    expect(fn.resource.Properties.Timeout).toBe(420);

    const roles = ofType(templates, 'Auth', 'AWS::IAM::Role');
    expect(roles).toHaveLength(1);
    expect(fn.resource.Properties.Role).toEqual({ 'Fn::GetAtt': [roles[0].id, 'Arn'] });
    expect(roles[0].resource.Properties.Policies ?? []).toEqual([]);
    // The one managed policy writes the function's own log events.
    expect(JSON.stringify(roles[0].resource.Properties.ManagedPolicyArns)).toBe(JSON.stringify([
      { 'Fn::Join': ['', ['arn:', { Ref: 'AWS::Partition' }, ':iam::aws:policy/service-role/AWSLambdaBasicExecutionRole']] },
    ]));
    const policies = ofType(templates, 'Auth', 'AWS::IAM::Policy');
    expect(policies).toHaveLength(1);
    expect(policies[0].resource.Properties.Roles).toEqual([{ Ref: roles[0].id }]);
    const pools = ofType(templates, 'Auth', 'AWS::Cognito::UserPool');
    // Exactly these statements. See the header before changing one.
    expect(policies[0].resource.Properties.PolicyDocument.Statement).toEqual([
      {
        Effect: 'Allow',
        Action: [
          'cognito-idp:AddUserPoolClientSecret',
          'cognito-idp:ListUserPoolClientSecrets',
          'cognito-idp:DeleteUserPoolClientSecret',
        ],
        Resource: { 'Fn::GetAtt': [pools[0].id, 'Arn'] },
      },
      {
        Effect: 'Allow',
        Action: ['secretsmanager:PutSecretValue', 'secretsmanager:DescribeSecret'],
        Resource: { Ref: secret.id },
      },
    ]);
    // It writes the value and cannot read one, and it cannot describe the
    // client (whose description holds the secret).
    const actions = (policies[0].resource.Properties.PolicyDocument.Statement as any[]).flatMap((st) => st.Action);
    expect(actions.filter((a: string) => allowsSecretRead(a))).toEqual([]);
    expect(actions.filter((a: string) => /Describe|Get|\*/.test(a) && a.startsWith('cognito-idp:'))).toEqual([]);
  });

  test('one custom resource of the Auth stack asks for the value, and names no value', () => {
    const custom = Object.entries(templates.Auth.Resources)
      .filter(([, r]) => r.Type.startsWith('Custom::') || r.Type === 'AWS::CloudFormation::CustomResource');
    expect(custom.map(([, r]) => r.Type)).toEqual(['Custom::AppClientSecretValue']);
    const [id, resource] = custom[0];
    const [fn] = ofType(templates, 'Auth', 'AWS::Lambda::Function');
    const [domain] = ofType(templates, 'Auth', 'AWS::Cognito::UserPoolDomain');
    // CloudFormation calls the function itself: no provider in between.
    // An answer that does not come fails the resource after ten minutes.
    expect(resource.Properties).toEqual({
      ServiceToken: { 'Fn::GetAtt': [fn.id, 'Arn'] },
      ServiceTimeout: '600',
      Action: 'rotate',
      Serial: String(APP_CLIENT_SECRET_SERIAL_DEFAULT),
      UserPoolId: appClient.resource.Properties.UserPoolId,
      ClientId: { Ref: appClient.id },
      SecretArn: { Ref: secret.id },
    });
    // The resource waits for the domain, whose token address the function
    // asks, and for the role's policy.
    const [policy] = ofType(templates, 'Auth', 'AWS::IAM::Policy');
    expect(resource.DependsOn).toEqual(expect.arrayContaining([domain.id, policy.id]));
    // The resource has no value to give: nothing reads an attribute of it.
    expect(attributeReads(templates, id)).toEqual([]);
  });

  test('the task definition carries the serial, and the earlier secret goes after the service', () => {
    const container = (taskDefinition.Properties.ContainerDefinitions as any[])[0];
    expect(container.DockerLabels).toEqual({
      'open-webui.app-client-secret-serial': String(APP_CLIENT_SECRET_SERIAL_DEFAULT),
    });
    const custom = Object.entries(templates.Compute.Resources)
      .filter(([, r]) => r.Type === 'Custom::AppClientEarlierSecretRetired');
    expect(custom).toHaveLength(1);
    const [id, resource] = custom[0];
    const { ServiceToken, UserPoolId, ClientId, SecretArn, ...rest } = resource.Properties;
    expect(rest).toEqual({ Action: 'retire', Serial: String(APP_CLIENT_SECRET_SERIAL_DEFAULT), ServiceTimeout: '600' });
    // The Auth stack's function, client, pool and secret.
    const [fn] = ofType(templates, 'Auth', 'AWS::Lambda::Function');
    const serviceToken = Object.values(templates.Auth.Outputs ?? {})
      .find((o) => o.Export?.Name === ServiceToken['Fn::ImportValue']);
    expect(serviceToken?.Value).toEqual({ 'Fn::GetAtt': [fn.id, 'Arn'] });
    expect(key(resolve(templates, 'Compute', ClientId))).toBe(key(appClient));
    expect(key(resolve(templates, 'Compute', SecretArn))).toBe(key(secret));
    expect(resolve(templates, 'Compute', UserPoolId).resource.Type).toBe('AWS::Cognito::UserPool');
    // After the service: CloudFormation reaches it once the tasks of this
    // task definition are the ones running.
    const services = ofType(templates, 'Compute', 'AWS::ECS::Service');
    expect(services).toHaveLength(1);
    expect(resource.DependsOn).toContain(services[0].id);
    expect(attributeReads(templates, id)).toEqual([]);
  });

  test('the value is in no output and no export', () => {
    for (const [stack, template] of Object.entries(templates)) {
      for (const [name, output] of Object.entries(template.Outputs ?? {})) {
        // No output resolves a Secrets Manager value either (a dynamic reference).
        expect({ output: `${stack}/${name}`, text: JSON.stringify(output) }).toEqual({
          output: `${stack}/${name}`,
          text: expect.not.stringContaining('resolve:secretsmanager'),
        });
      }
    }
    // What crosses from Auth to Compute is the secret's ARN (its Ref).
    const exportsOfSecret = Object.values(templates.Auth.Outputs ?? {}).filter(
      (o) => JSON.stringify(o.Value).includes(secret.id),
    );
    expect(exportsOfSecret.map((o) => o.Value)).toEqual([{ Ref: secret.id }]);
  });

  test('the Compute stack holds no client secret: its only secret is the signing key', () => {
    const names = ofType(templates, 'Compute', 'AWS::SecretsManager::Secret').map((s) =>
      String(s.resource.Properties.Name),
    );
    expect(names).toEqual([secretName.replace('app-client-secret', 'webui-secret-key')]);
    // No resource, policy or output of the stack names the earlier secret.
    const text = JSON.stringify(templates.Compute);
    expect(text).not.toContain('CognitoClientSecret');
    expect(text).not.toContain('cognito-client-secret');
  });

  test('the execution role reads the Auth secret and no other client secret; the task role reads neither', () => {
    // The roles' inline policies are every grant there is: no managed policy,
    // no policy attached from the role's side and no policy on a secret.
    for (const stack of ['Auth', 'Compute']) {
      const types = Object.values(templates[stack].Resources).map((r) => r.Type);
      for (const type of ['AWS::IAM::ManagedPolicy', 'AWS::IAM::RolePolicy', 'AWS::SecretsManager::ResourcePolicy']) {
        expect({ stack, types }).toEqual({ stack, types: expect.not.arrayContaining([type]) });
      }
    }

    const executionReads = secretsReadBy(templates, 'Compute', taskDefinition.Properties.ExecutionRoleArn);
    // Exactly three secrets: the app client's (Auth stack), the signing key
    // and one of the Data stack (the database's). A fourth would be a read
    // of a secret the task definition does not name.
    expect(executionReads).not.toContain('*');
    expect(executionReads).toHaveLength(3);
    expect(executionReads).toContain(key(secret));
    const [signingKey] = ofType(templates, 'Compute', 'AWS::SecretsManager::Secret');
    expect(executionReads).toContain(key(signingKey));
    expect(executionReads.filter((k) => k.startsWith('Data/'))).toHaveLength(1);

    const taskReads = secretsReadBy(templates, 'Compute', taskDefinition.Properties.TaskRoleArn);
    expect(taskReads).not.toContain(key(secret));
    expect(taskReads).not.toContain('*');
    // What it does read: the one secret the application fetches itself.
    expect(taskReads).toHaveLength(1);
    expect(templates.Compute.Resources[taskReads[0].split('/')[1]].Properties.Name).toMatch(/webui-secret-key$/);
  });
});

describe('the setting appClientSecretSerial', () => {
  test('a new serial changes the two resources and the task definition, and nothing else', () => {
    const one = synthAll('OpenWebUI-', []);
    const two = synthAll('OpenWebUI-', ['-c', 'appClientSecretSerial=2']);
    const differing = (stack: string) => Object.keys(two[stack].Resources)
      .filter((id) => JSON.stringify(one[stack].Resources[id]) !== JSON.stringify(two[stack].Resources[id]))
      .map((id) => two[stack].Resources[id].Type);
    expect(differing('Auth')).toEqual(['Custom::AppClientSecretValue']);
    expect(differing('Compute').sort()).toEqual(['AWS::ECS::TaskDefinition', 'Custom::AppClientEarlierSecretRetired']);
    for (const stack of ['Network', 'Data', 'Gateway']) expect(differing(stack)).toEqual([]);
    // The three carry the same number, and no export of the Auth stack does.
    const text = (stack: string, type: string) => JSON.stringify(ofType(two, stack, type)[0].resource.Properties);
    expect(text('Auth', 'Custom::AppClientSecretValue')).toContain('"Serial":"2"');
    expect(text('Compute', 'Custom::AppClientEarlierSecretRetired')).toContain('"Serial":"2"');
    expect(text('Compute', 'AWS::ECS::TaskDefinition')).toContain('"open-webui.app-client-secret-serial":"2"');
    expect(JSON.stringify(two.Auth.Outputs)).toBe(JSON.stringify(one.Auth.Outputs));
  }, 480_000);

  test('is read from deploy.config.json, and under the environment\'s own key in a named environment', () => {
    const serials = (templates: Templates) => [
      ofType(templates, 'Auth', 'Custom::AppClientSecretValue')[0].resource.Properties.Serial,
      ofType(templates, 'Compute', 'Custom::AppClientEarlierSecretRetired')[0].resource.Properties.Serial,
      (ofType(templates, 'Compute', 'AWS::ECS::TaskDefinition')[0].resource.Properties.ContainerDefinitions as any[])[0]
        .DockerLabels['open-webui.app-client-secret-serial'],
    ];
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-client-secret-config-'));
    try {
      const file = path.join(dir, 'deploy.config.json');
      fs.writeFileSync(file, JSON.stringify({ appClientSecretSerial: 4 }));
      expect(serials(synthAll('OpenWebUI-', ['-c', `deployConfig=${file}`]))).toEqual(['4', '4', '4']);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
    // The unscoped key is the fallback there; the environment's own wins.
    expect(serials(synthAll('OpenWebUI-Dev-', [
      '-c', 'environment=dev', '-c', 'appClientSecretSerial=2', '-c', 'devAppClientSecretSerial=3',
    ]))).toEqual(['3', '3', '3']);
  }, 480_000);

  test('is a whole number from 1; anything else stops the synthesis and names the setting', () => {
    expect(checkedAppClientSecretSerial(undefined)).toBe(1);
    expect(checkedAppClientSecretSerial('')).toBe(1);
    expect(checkedAppClientSecretSerial('7')).toBe(7);
    expect(checkedAppClientSecretSerial(12)).toBe(12);
    for (const bad of ['0', '-1', '1.5', 'two', '01', 1.5, 0, true, '1000000000']) {
      expect(() => checkedAppClientSecretSerial(bad)).toThrow(/appClientSecretSerial must be a whole number/);
    }
  });
});
