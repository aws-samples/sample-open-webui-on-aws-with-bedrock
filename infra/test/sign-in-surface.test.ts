// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Who can sign in, held on the synthesized templates of the REAL composition
// root (bin/app.ts), with metering off and on:
//
//  1. Self-registration in the Cognito pool is a setting, off by default.
//  2. The inference gateway authorizes by app client (AllowedClients of
//     this deployment's one pool), and every such client is one that only the
//     deployment itself signs in through: holding a pool account is not
//     enough to get a token the gateway accepts. A client qualifies when
//       - it has a client secret (every flow then needs the secret, which the
//         deployment keeps) and no implicit grant, or
//       - it has no secret but offers nothing public: Managed Login off and no
//         flow other than ADMIN_USER_PASSWORD_AUTH (served only through the
//         IAM-authorized AdminInitiateAuth) and the refresh of its own tokens.
//  3. The gateway's group check (lib/gateway-settings.ts), on by default: one
//     claim rule beside the clients, in the shape the service was measured to
//     enforce, whose list is the application's OAUTH_ALLOWED_ROLES and, with
//     metering, the canaries' group. Off, the authorizer is the clients alone.
//     The rule narrows who gets a model; it opens nothing, so point 2 holds
//     in both states.
//
// The synth needs no AWS credentials: the one context lookup (the CloudFront
// prefix list) gets an explicit placeholder. Each setting under test is passed
// on the command line, and a developer's deploy.config.json is not read
// (test/offline.ts).

import { execFileSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { useConsolePlaceholder } from './console-placeholder';
import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, NO_CONFIG_ARGS, OFFLINE_ARGS, synthesize } from './offline';
import { loadAppSettings } from '../lib/app-settings';

const INFRA_DIR = path.join(__dirname, '..');

type Resource = { Type: string; Properties: Record<string, any> };
type Template = {
  Resources: Record<string, Resource>;
  Outputs?: Record<string, { Value: any; Export?: { Name: string } }>;
};
type Templates = Record<string, Template>;

function synthAll(settings: { metering: 'on' | 'off'; selfSignUp?: 'on' | 'off'; gatewayGroupCheck?: 'on' | 'off' }): Templates {
  const extraArgs = ['-c', `metering=${settings.metering}`];
  if (settings.selfSignUp) extraArgs.push('-c', `selfSignUp=${settings.selfSignUp}`);
  if (settings.gatewayGroupCheck) extraArgs.push('-c', `gatewayGroupCheck=${settings.gatewayGroupCheck}`);
  const outDir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-sign-in-test-'));
  const env = { ...process.env };
  delete env.CDK_DEFAULT_ACCOUNT;
  delete env.CDK_DEFAULT_REGION;
  try {
    execFileSync(
      'npx',
      ['cdk', 'synth', '--quiet', '--output', outDir, '-c', 'cloudfrontPrefixListId=pl-00000000', ...IMAGE_ARGS, ...ADDRESS_ARGS, ...NO_CONFIG_ARGS, ...extraArgs],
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

function theAuthorizer(templates: Templates) {
  const gateways = resourcesOfType(templates, 'AWS::BedrockAgentCore::Gateway');
  expect(gateways).toHaveLength(1);
  const { stack, resource } = gateways[0];
  expect(resource.Properties.AuthorizerType).toBe('CUSTOM_JWT');
  return { stack, authorizer: resource.Properties.AuthorizerConfiguration.CustomJWTAuthorizer as Record<string, any> };
}

/** OAUTH_ALLOWED_ROLES as the synthesized task definition carries it, split as Open WebUI splits it. */
function applicationRoles(templates: Templates): string[] {
  const values = resourcesOfType(templates, 'AWS::ECS::TaskDefinition')
    .flatMap((t) => t.resource.Properties.ContainerDefinitions as any[])
    .flatMap((c) => (c.Environment ?? []) as { Name: string; Value: any }[])
    .filter((e) => e.Name === 'OAUTH_ALLOWED_ROLES')
    .map((e) => e.Value);
  expect(values).toHaveLength(1);
  expect(typeof values[0]).toBe('string');
  return (values[0] as string).split(',').map((role) => role.trim()).filter((role) => role !== '');
}

function gatewayClients(templates: Templates, groupCheck = true) {
  const { stack, authorizer } = theAuthorizer(templates);
  // Clients of one pool and, with the group check, its one claim rule (held
  // to its exact shape below): an audience, a scope or another claim rule
  // beside them would be a second way in that this test does not judge.
  expect(Object.keys(authorizer).sort()).toEqual(
    groupCheck ? ['AllowedClients', 'CustomClaims', 'DiscoveryUrl'] : ['AllowedClients', 'DiscoveryUrl'],
  );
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
  useConsolePlaceholder();

  // The clients are judged with self-registration on as well as off: with it
  // on, accounts nobody approved exist, and the rule must hold for them.
  // And with the gateway's group check off as well as on (the default): the
  // rule is beside the clients, never in place of what is asked of them.
  describe.each([
    ['metering off, self-registration off (the defaults)', 'off' as const, undefined, undefined, 1],
    ['metering on, self-registration off', 'on' as const, undefined, undefined, 2],
    ['metering off, self-registration on', 'off' as const, 'on' as const, undefined, 1],
    // This one names the check `on`; the three above leave it out: the default.
    ['metering on, self-registration on', 'on' as const, 'on' as const, 'on' as const, 2],
    ['metering off, the gateway\'s group check off', 'off' as const, undefined, 'off' as const, 1],
    ['metering on, the gateway\'s group check off', 'on' as const, undefined, 'off' as const, 2],
  ])('%s', (_name, metering, selfSignUp, gatewayGroupCheck, expectedClients) => {
    const groupCheck = gatewayGroupCheck !== 'off';
    let templates: Templates;
    beforeAll(() => {
      templates = synthAll({ metering, selfSignUp, gatewayGroupCheck });
    }, 240_000);

    test(selfSignUp === 'on' ? '-c selfSignUp=on opens self-registration' : 'self-registration is off unless asked for', () => {
      expect(selfSignUpClosed(templates)).toBe(selfSignUp !== 'on');
    });

    test('every client the gateway trusts is one only the deployment signs in through', () => {
      const clients = gatewayClients(templates, groupCheck);
      expect(clients).toHaveLength(expectedClients);
      for (const { stack, id, resource } of clients) {
        expect({ client: `${stack}/${id}`, publicWays: publicWays(resource) }).toEqual({
          client: `${stack}/${id}`,
          publicWays: [],
        });
      }
    });

    if (groupCheck) {
      test('the gateway refuses a token in none of the application\'s groups: one claim rule, in the measured shape', () => {
        const { authorizer } = theAuthorizer(templates);
        const roles = applicationRoles(templates);
        // One source: the list the application takes a role from, as the task
        // definition carries it and as config/app-settings.json writes it.
        expect(roles.join(',')).toBe(loadAppSettings().setByStack.OAUTH_ALLOWED_ROLES);
        expect(roles.length).toBeGreaterThan(0);
        expect(roles).not.toContain('metering-canary');
        expect(authorizer.CustomClaims).toEqual([{
          InboundTokenClaimName: 'cognito:groups',
          InboundTokenClaimValueType: 'STRING_ARRAY',
          AuthorizingClaimMatchValue: {
            ClaimMatchOperator: 'CONTAINS_ANY',
            ClaimMatchValue: {
              // The canaries' group only with metering: without it nothing makes that group.
              MatchValueStringList: metering === 'on' ? [...roles, 'metering-canary'] : roles,
            },
          },
        }]);
      });
    } else {
      test('with the group check off the authorizer is the issuer and the clients, as before', () => {
        const { authorizer } = theAuthorizer(templates);
        expect(Object.keys(authorizer).sort()).toEqual(['AllowedClients', 'DiscoveryUrl']);
      });
    }

    test(metering === 'on'
      ? 'the canaries\' group is made with the canary client, on this pool, whether the check is on or not'
      : 'without metering there is no canaries\' group', () => {
      // The pool's other groups are the Auth stack's: the application's roles.
      const groups = resourcesOfType(templates, 'AWS::Cognito::UserPoolGroup')
        .filter((g) => !applicationRoles(templates).includes(g.resource.Properties.GroupName));
      if (metering !== 'on') {
        expect(groups).toEqual([]);
        return;
      }
      expect(groups).toHaveLength(1);
      const { stack, resource } = groups[0];
      expect(resource.Properties.GroupName).toBe('metering-canary');
      expect(resolve(templates, stack, resource.Properties.UserPoolId).id).toBe(thePool(templates).id);
      // In the stack of the canary client, so the group is there before a canary's code asks for it.
      expect(gatewayClients(templates, groupCheck)
        .filter((c) => c.resource.Properties.GenerateSecret !== true).map((c) => c.stack)).toEqual([stack]);
      // A group of the check alone: no role in the application (the filter above), no cost center.
      const costCenters = JSON.parse(
        fs.readFileSync(path.join(INFRA_DIR, '..', 'config', 'metering-groups.json'), 'utf-8'),
      ).groups as string[];
      expect(costCenters).not.toContain('metering-canary');
    });

    if (metering === 'on') {
      test('the canaries sign in through their own client with the admin flow, on this pool', () => {
        const pool = thePool(templates);
        const withoutSecret = gatewayClients(templates, groupCheck).filter((c) => c.resource.Properties.GenerateSecret !== true);
        expect(withoutSecret).toHaveLength(1);
        const canaryClient = withoutSecret[0];
        expect([...canaryClient.resource.Properties.ExplicitAuthFlows].sort()).toEqual([
          'ALLOW_ADMIN_USER_PASSWORD_AUTH',
          'ALLOW_REFRESH_TOKEN_AUTH',
        ]);

        const canaries = resourcesOfType(templates, 'AWS::Lambda::Function').filter((f) =>
          /-(block|capture|served)-canary$/.test(String(f.resource.Properties.FunctionName)),
        );
        expect(canaries).toHaveLength(3);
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
          // All the canary may do in the pool: find or make its user, set its
          // password, sign in, and put its user in the canaries' group. The
          // last is granted on the pool (Cognito has no narrower resource), in
          // both states of the check: the step does not depend on it.
          expect([signIn[0].Action].flat().sort()).toEqual([
            'cognito-idp:AdminAddUserToGroup',
            'cognito-idp:AdminCreateUser',
            'cognito-idp:AdminGetUser',
            'cognito-idp:AdminInitiateAuth',
            'cognito-idp:AdminSetUserPassword',
          ]);
          expect(resolveArn(templates, fn.stack, signIn[0].Resource)).toBe(pool.id);
          expect(env.CANARY_GROUP).toBe('metering-canary');
        }
      });
    }
  });

  describe('what stops the synthesis', () => {
    const appEnv = (value: Record<string, string>) => ['-c', `appEnv=${JSON.stringify(value)}`];

    test.each(['user', 'admin'])('DEFAULT_USER_ROLE=%s with the group check on, and the message names both ways out', (role) => {
      const s = synthesize([...OFFLINE_ARGS, ...appEnv({ DEFAULT_USER_ROLE: role })]);
      expect(s.status).not.toBe(0);
      expect(s.output).toContain(`appEnv.DEFAULT_USER_ROLE is "${role}" and the gateway's group check is on`);
      expect(s.output).toContain('Drop DEFAULT_USER_ROLE from appEnv');
      expect(s.output).toContain('gatewayGroupCheck=off');
    });

    test('the same role passes with the check off, and pending passes with it on', () => {
      const off = synthesize([...OFFLINE_ARGS, ...appEnv({ DEFAULT_USER_ROLE: 'user' }), '-c', 'gatewayGroupCheck=off']);
      expect(off.output).not.toContain('DEFAULT_USER_ROLE is');
      expect(off.status).toBe(0);
      const pending = synthesize([...OFFLINE_ARGS, ...appEnv({ DEFAULT_USER_ROLE: 'pending' })]);
      expect(pending.output).not.toContain('DEFAULT_USER_ROLE is');
      expect(pending.status).toBe(0);
    }, 240_000);

    test('a value of the switch that is neither on nor off', () => {
      const s = synthesize([...OFFLINE_ARGS, '-c', 'gatewayGroupCheck=true']);
      expect(s.status).not.toBe(0);
      expect(s.output).toContain("gatewayGroupCheck must be 'on' or 'off', got \"true\"");
    });

    test('a named environment reads its own key of the config file, and not the plain one', () => {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-group-check-'));
      try {
        const file = path.join(dir, 'deploy.config.json');
        const synth = (config: Record<string, unknown>, extra: string[] = []) => {
          fs.writeFileSync(file, JSON.stringify(config));
          return synthesize([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS, '-c', `deployConfig=${file}`, ...extra]);
        };
        const keys = (s: ReturnType<typeof synthesize>) =>
          Object.keys(theAuthorizer(s.templates as Templates).authorizer).sort();
        expect(keys(synth({ gatewayGroupCheck: 'off' }))).toEqual(['AllowedClients', 'DiscoveryUrl']);
        // dev takes devGatewayGroupCheck: the default deployment's key says nothing to it.
        expect(keys(synth({ gatewayGroupCheck: 'off' }, ['-c', 'environment=dev']))).toEqual(['AllowedClients', 'CustomClaims', 'DiscoveryUrl']);
        expect(keys(synth({ devGatewayGroupCheck: 'off' }, ['-c', 'environment=dev']))).toEqual(['AllowedClients', 'DiscoveryUrl']);
        // Context wins over the file.
        expect(keys(synth({ gatewayGroupCheck: 'off' }, ['-c', 'gatewayGroupCheck=on']))).toEqual(['AllowedClients', 'CustomClaims', 'DiscoveryUrl']);
        // What deploy.sh --environment dev --no-gateway-group-check sends: the plain context key.
        expect(keys(synth({}, ['-c', 'environment=dev', '-c', 'gatewayGroupCheck=off']))).toEqual(['AllowedClients', 'DiscoveryUrl']);
        // The role is read where the Compute stack reads it: dev's own appEnv of the file.
        const stopped = synth({ devAppEnv: { DEFAULT_USER_ROLE: 'user' } }, ['-c', 'environment=dev']);
        expect(stopped.status).not.toBe(0);
        expect(stopped.output).toContain('appEnv.DEFAULT_USER_ROLE is "user"');
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    }, 720_000);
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
