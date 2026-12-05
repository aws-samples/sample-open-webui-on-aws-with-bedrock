// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Who can sign in, held on the synthesized templates of the REAL composition
// root (bin/app.ts), with metering off and on:
//
//  1. Self-registration in the Cognito pool is a setting, off by default.
//  2. The inference gateway authorizes by app client alone (AllowedClients of
//     this deployment's one pool), and every such client is one that only the
//     deployment itself signs in through: holding a pool account is not
//     enough to get a token the gateway accepts. A client qualifies when
//       - it has a client secret (every flow then needs the secret, which the
//         deployment keeps) and no implicit grant, or
//       - it has no secret but offers nothing public: Managed Login off and no
//         flow other than ADMIN_USER_PASSWORD_AUTH (served only through the
//         IAM-authorized AdminInitiateAuth) and the refresh of its own tokens.
//
// The synth needs no AWS credentials: the one context lookup (the CloudFront
// prefix list) gets an explicit placeholder. Each setting under test is passed
// on the command line, which wins over a developer's deploy.config.json.

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

const INFRA_DIR = path.join(__dirname, '..');
const CONSOLE_DIST = path.join(INFRA_DIR, '..', 'console', 'dist');
const CONSOLE_INDEX = path.join(CONSOLE_DIST, 'index.html');
const PLACEHOLDER = '<!doctype html><title>placeholder written by sign-in-surface.test.ts</title>\n';

type Resource = { Type: string; Properties: Record<string, any> };
type Template = {
  Resources: Record<string, Resource>;
  Outputs?: Record<string, { Value: any; Export?: { Name: string } }>;
};
type Templates = Record<string, Template>;

function synthAll(settings: { metering: 'on' | 'off'; selfSignUp?: 'on' | 'off' }): Templates {
  const extraArgs = ['-c', `metering=${settings.metering}`];
  if (settings.selfSignUp) extraArgs.push('-c', `selfSignUp=${settings.selfSignUp}`);
  const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-sign-in-test-'));
  const env = { ...process.env };
  delete env.CDK_DEFAULT_ACCOUNT;
  delete env.CDK_DEFAULT_REGION;
  try {
    execFileSync(
      'npx',
      ['cdk', 'synth', '--quiet', '--output', outDir, '-c', 'cloudfrontPrefixListId=pl-00000000', ...extraArgs],
      { cwd: INFRA_DIR, env, stdio: ['ignore', 'pipe', 'pipe'], timeout: 180_000 },
    );
    const templates: Templates = {};
    for (const file of fs.readdirSync(outDir).filter((f) => f.endsWith('.template.json'))) {
      templates[file.replace('.template.json', '')] = JSON.parse(
        fs.readFileSync(path.join(outDir, file), 'utf-8'),
      );
    }
    return templates;
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }
}

function resourcesOfType(templates: Templates, type: string): Array<{ stack: string; id: string; resource: Resource }> {
  return Object.entries(templates).flatMap(([stack, t]) =>
    Object.entries(t.Resources)
      .filter(([, r]) => r.Type === type)
      .map(([id, resource]) => ({ stack, id, resource })),
  );
}

/** Follow a `Ref` or a cross-stack `Fn::ImportValue` to the resource it names. */
function resolve(templates: Templates, stack: string, value: any): { stack: string; id: string; resource: Resource } {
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

/** The resource whose ARN this value is (`Fn::GetAtt [id, Arn]`, in this stack or exported by another). */
function resolveArn(templates: Templates, stack: string, value: any): string {
  if (value && Array.isArray(value['Fn::GetAtt']) && value['Fn::GetAtt'][1] === 'Arn') return value['Fn::GetAtt'][0];
  if (value && typeof value['Fn::ImportValue'] === 'string') {
    for (const [exporter, t] of Object.entries(templates)) {
      for (const output of Object.values(t.Outputs ?? {})) {
        if (output.Export?.Name === value['Fn::ImportValue']) return resolveArn(templates, exporter, output.Value);
      }
    }
  }
  throw new Error(`${stack}: cannot resolve ${JSON.stringify(value)} to the ARN of a resource of this app`);
}

/** The ways a person holding only a pool account could sign in through this client. Empty = none. */
function publicWays(client: Resource): string[] {
  const p = client.Properties;
  const ways: string[] = [];
  const managedLogin = p.AllowedOAuthFlowsUserPoolClient === true;
  if (managedLogin && (p.AllowedOAuthFlows ?? []).includes('implicit')) {
    ways.push('implicit grant on Managed Login');
  }
  if (p.GenerateSecret === true) return ways;
  if (managedLogin) ways.push('Managed Login on a client without a secret');
  if (!Array.isArray(p.ExplicitAuthFlows) || p.ExplicitAuthFlows.length === 0) {
    ways.push('ExplicitAuthFlows unset on a client without a secret: Cognito then enables its default flows');
  } else {
    const closed = ['ALLOW_ADMIN_USER_PASSWORD_AUTH', 'ALLOW_REFRESH_TOKEN_AUTH'];
    for (const flow of p.ExplicitAuthFlows.filter((f: string) => !closed.includes(f))) {
      ways.push(`${flow} on a client without a secret`);
    }
  }
  return ways;
}

function gatewayClients(templates: Templates) {
  const gateways = resourcesOfType(templates, 'AWS::BedrockAgentCore::Gateway');
  expect(gateways).toHaveLength(1);
  const { stack, resource } = gateways[0];
  expect(resource.Properties.AuthorizerType).toBe('CUSTOM_JWT');
  // Clients of one pool and nothing else: an audience, scope or claim rule
  // beside them would be a second way in that this test does not judge.
  const authorizer = resource.Properties.AuthorizerConfiguration.CustomJWTAuthorizer;
  expect(Object.keys(authorizer).sort()).toEqual(['AllowedClients', 'DiscoveryUrl']);
  const pool = thePool(templates);
  const issuerPools = (authorizer.DiscoveryUrl['Fn::Join'][1] as any[])
    .filter((part) => typeof part === 'object')
    .filter((part) => !('Ref' in part && String(part.Ref).startsWith('AWS::')))
    .map((part) => resolve(templates, stack, part).id);
  expect(issuerPools).toEqual([pool.id]);
  const allowed = authorizer.AllowedClients;
  expect(Array.isArray(allowed) && allowed.length > 0).toBe(true);
  const clients = (allowed as any[]).map((entry) => resolve(templates, stack, entry));
  for (const client of clients) {
    expect(client.resource.Type).toBe('AWS::Cognito::UserPoolClient');
    expect(resolve(templates, client.stack, client.resource.Properties.UserPoolId).id).toBe(pool.id);
  }
  return clients;
}

function thePool(templates: Templates) {
  const pools = resourcesOfType(templates, 'AWS::Cognito::UserPool');
  expect(pools).toHaveLength(1);
  return pools[0];
}

function selfSignUpClosed(templates: Templates): boolean {
  return thePool(templates).resource.Properties.AdminCreateUserConfig?.AllowAdminCreateUserOnly === true;
}

describe('who can sign in', () => {
  // The metering stack needs the console build to exist (lib/metering-console.ts).
  // Its content is irrelevant here, so stand in a placeholder when it is absent,
  // and take away only what this run put there.
  let madeIndex = false;
  beforeAll(() => {
    if (fs.existsSync(CONSOLE_INDEX)) {
      // A placeholder an interrupted run left behind is ours to remove.
      madeIndex = fs.readFileSync(CONSOLE_INDEX, 'utf-8') === PLACEHOLDER;
      return;
    }
    if (fs.existsSync(CONSOLE_DIST)) throw new Error(`${CONSOLE_DIST} exists without index.html`);
    fs.mkdirSync(CONSOLE_DIST);
    fs.writeFileSync(CONSOLE_INDEX, PLACEHOLDER);
    madeIndex = true;
  });
  afterAll(() => {
    if (madeIndex && fs.existsSync(CONSOLE_INDEX) && fs.readFileSync(CONSOLE_INDEX, 'utf-8') === PLACEHOLDER) {
      fs.rmSync(CONSOLE_INDEX);
      if (fs.readdirSync(CONSOLE_DIST).length === 0) fs.rmdirSync(CONSOLE_DIST);
    }
  });

  // The clients are judged with self-registration on as well as off: with it
  // on, accounts nobody approved exist, and the rule must hold for them.
  describe.each([
    ['metering off, self-registration off (the defaults)', 'off' as const, undefined, 1],
    ['metering on, self-registration off', 'on' as const, undefined, 2],
    ['metering off, self-registration on', 'off' as const, 'on' as const, 1],
    ['metering on, self-registration on', 'on' as const, 'on' as const, 2],
  ])('%s', (_name, metering, selfSignUp, expectedClients) => {
    let templates: Templates;
    beforeAll(() => {
      templates = synthAll({ metering, selfSignUp });
    }, 240_000);

    test(selfSignUp === 'on' ? '-c selfSignUp=on opens self-registration' : 'self-registration is off unless asked for', () => {
      expect(selfSignUpClosed(templates)).toBe(selfSignUp !== 'on');
    });

    test('every client the gateway trusts is one only the deployment signs in through', () => {
      const clients = gatewayClients(templates);
      expect(clients).toHaveLength(expectedClients);
      for (const { stack, id, resource } of clients) {
        expect({ client: `${stack}/${id}`, publicWays: publicWays(resource) }).toEqual({
          client: `${stack}/${id}`,
          publicWays: [],
        });
      }
    });

    if (metering === 'on') {
      test('the canaries sign in through their own client with the admin flow, on this pool', () => {
        const pool = thePool(templates);
        const withoutSecret = gatewayClients(templates).filter((c) => c.resource.Properties.GenerateSecret !== true);
        expect(withoutSecret).toHaveLength(1);
        const canaryClient = withoutSecret[0];
        expect([...canaryClient.resource.Properties.ExplicitAuthFlows].sort()).toEqual([
          'ALLOW_ADMIN_USER_PASSWORD_AUTH',
          'ALLOW_REFRESH_TOKEN_AUTH',
        ]);

        const canaries = resourcesOfType(templates, 'AWS::Lambda::Function').filter((f) =>
          /-(block|capture)-canary$/.test(String(f.resource.Properties.FunctionName)),
        );
        expect(canaries).toHaveLength(2);
        const policies = resourcesOfType(templates, 'AWS::IAM::Policy');
        for (const fn of canaries) {
          const env = fn.resource.Properties.Environment.Variables;
          expect(resolve(templates, fn.stack, env.CLIENT_ID).id).toBe(canaryClient.id);
          expect(resolve(templates, fn.stack, env.USER_POOL_ID).id).toBe(pool.id);

          const role = fn.resource.Properties.Role['Fn::GetAtt'][0] as string;
          const signIn = policies
            .filter((p) => p.stack === fn.stack && (p.resource.Properties.Roles ?? []).some((r: any) => r.Ref === role))
            .flatMap((p) => p.resource.Properties.PolicyDocument.Statement as any[])
            .filter((s) => s.Effect === 'Allow' && [s.Action].flat().some((a: string) => a.startsWith('cognito-idp:')));
          expect(signIn).toHaveLength(1);
          expect([signIn[0].Action].flat()).toContain('cognito-idp:AdminInitiateAuth');
          expect([signIn[0].Action].flat()).not.toContain('cognito-idp:InitiateAuth');
          expect(resolveArn(templates, fn.stack, signIn[0].Resource)).toBe(pool.id);
        }
      });
    }
  });

  test('publicWays names each open way', () => {
    const client = (Properties: Record<string, any>): Resource => ({ Type: 'AWS::Cognito::UserPoolClient', Properties });
    expect(publicWays(client({ GenerateSecret: true, AllowedOAuthFlowsUserPoolClient: true, AllowedOAuthFlows: ['code'] }))).toEqual([]);
    expect(publicWays(client({ GenerateSecret: true, AllowedOAuthFlowsUserPoolClient: true, AllowedOAuthFlows: ['implicit', 'code'] }))).toHaveLength(1);
    expect(publicWays(client({ GenerateSecret: false, AllowedOAuthFlowsUserPoolClient: false, ExplicitAuthFlows: ['ALLOW_ADMIN_USER_PASSWORD_AUTH', 'ALLOW_REFRESH_TOKEN_AUTH'] }))).toEqual([]);
    expect(publicWays(client({ GenerateSecret: false, AllowedOAuthFlowsUserPoolClient: false, ExplicitAuthFlows: ['ALLOW_USER_PASSWORD_AUTH', 'ALLOW_REFRESH_TOKEN_AUTH'] }))).toEqual(['ALLOW_USER_PASSWORD_AUTH on a client without a secret']);
    expect(publicWays(client({ GenerateSecret: false, AllowedOAuthFlowsUserPoolClient: true, AllowedOAuthFlows: ['code'], ExplicitAuthFlows: ['ALLOW_REFRESH_TOKEN_AUTH'] }))).toEqual(['Managed Login on a client without a secret']);
    expect(publicWays(client({ AllowedOAuthFlowsUserPoolClient: false }))).toHaveLength(1);
    expect(publicWays(client({ AllowedOAuthFlowsUserPoolClient: false, ExplicitAuthFlows: [] }))).toHaveLength(1);
  });
});
