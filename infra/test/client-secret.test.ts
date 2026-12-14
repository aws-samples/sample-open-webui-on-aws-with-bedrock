// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The Cognito app client's secret reaches the task with no step after
// `cdk deploy`, held on the synthesized templates of the REAL composition root
// (bin/app.ts), for the default environment and for a named one:
//
//  1. The Auth stack holds one Secrets Manager secret whose value is the app
//     client's own `ClientSecret` attribute. Its properties are pinned: an
//     update of the resource makes CloudFormation read the secret's value
//     back, and a deployment role that may not read secret values then rolls
//     the stack back. A change here is a decision, not a refactor.
//     The same holds for the value: it changes when the app client is
//     replaced, so the client's logical id, GenerateSecret and user pool (what
//     replaces it) are pinned too.
//  2. The task definition's OAUTH_CLIENT_SECRET is that secret.
//  3. The Auth stack gets the value from the resource attribute, not from a
//     custom resource: no Custom::* resource and no Lambda function there.
//  4. The value is in no output and no export, and is referenced nowhere but
//     in the secret.
//  5. The Compute stack holds no client secret of its own (its earlier
//     `cognito-client-secret` is gone). The execution role reads the Auth
//     secret and no other client secret; the task role reads neither.
//
// The synth needs no AWS credentials (see compute-stack-image.test.ts).

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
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

  test('the Auth stack holds it, set from the client by CloudFormation, with pinned properties', () => {
    // Exactly these properties and values. See the header before changing one.
    expect(secret.resource.Properties).toEqual({
      Name: secretName,
      Description: 'Cognito app client secret of Open WebUI (set by CloudFormation)',
      SecretString: { 'Fn::GetAtt': [appClient.id, 'ClientSecret'] },
    });
    // The logical id is part of what is fixed: a new one is a replacement.
    expect(secret.id).toBe('AppClientSecret0D509E1D');
  });

  test('the app client is not replaced: its logical id, GenerateSecret and user pool are pinned', () => {
    // The secret's template text stays the same when the client is replaced,
    // but its value does not: Fn::GetAtt then returns the new client's secret.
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
        'This change replaces the Cognito app client. A replaced client has a new secret, so the value of ' +
        `${secretName} changes with its template unchanged, and CloudFormation must write it. A deployment ` +
        'role that may not read secret values cannot make that update: the stack update fails and may not ' +
        'roll back. Replacing the client is planned as a change of its own, not made in passing.\n\n' +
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

  test('the Auth stack has no custom resource and no Lambda function', () => {
    const types = Object.values(templates.Auth.Resources).map((r) => r.Type);
    expect(types.filter((t) => t.startsWith('Custom::') || t === 'AWS::CloudFormation::CustomResource')).toEqual([]);
    expect(types).not.toContain('AWS::Lambda::Function');
    expect(types).not.toContain('AWS::IAM::Role');
    expect(types).not.toContain('AWS::IAM::Policy');
  });

  test('the value is in no output and no export, and nowhere but in the secret', () => {
    expect(clientSecretReferences(templates)).toEqual([
      `Auth/Resources/${secret.id}/Properties/SecretString/Fn::GetAtt`,
    ]);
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
