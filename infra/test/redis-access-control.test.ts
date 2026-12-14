// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Redis access control as a setting (`redisAccessControl`,
// lib/data-settings.ts), read from the templates of the REAL composition
// root (bin/app.ts). The setting has four values so that a deployment that
// serves can be taken from no access control to a required password, and
// back, with no moment at which the tasks hold a credential Redis does not
// take or lack one it asks for: each step between neighbours changes one
// stack. These tests hold exactly that, by comparing whole templates:
//
//   off       both stacks as they were before the setting existed
//   attached  Data gains the user group; Compute is off's
//   optional  Data is attached's; Compute signs in
//   required  Data closes the `default` user; Compute is optional's
//
// They also hold where the password is: generated in a secret, on the user
// as a dynamic reference, in the task as the secret REDIS_PASSWORD. No
// template holds it and no Redis URL is task environment once it is used.

import { isDeepStrictEqual } from 'util';

import { REDIS_ACCESS_CONTROL, REDIS_APPLICATION_USER, checkedDataSettings } from '../lib/data-settings';
import { OFFLINE_ARGS, Resource, Template, resourcesOfType, synthesize } from './offline';

const ARGS = [...OFFLINE_ARGS, '-c', 'metering=off'];
const TIMEOUT = 240_000;
const DATA = 'OpenWebUI-Data';
const COMPUTE = 'OpenWebUI-Compute';

type Templates = Record<string, Template>;

function synthesized(...settings: string[]): Templates {
  const s = synthesize([...ARGS, ...settings.flatMap((setting) => ['-c', setting])]);
  if (s.status !== 0) throw new Error(s.output);
  return s.templates;
}

function only(template: Template, type: string): { id: string; resource: Resource } {
  const found = resourcesOfType(template, type);
  if (found.length !== 1) throw new Error(`expected one ${type} in the stack, found ${found.length}`);
  return found[0];
}
const replicationGroup = (data: Template) => only(data, 'AWS::ElastiCache::ReplicationGroup');
const users = (data: Template) => resourcesOfType(data, 'AWS::ElastiCache::User');
const userNamed = (data: Template, name: string) => {
  const found = users(data).filter((u) => u.resource.Properties.UserName === name);
  if (found.length !== 1) throw new Error(`expected one Redis user named ${name}, found ${found.length}`);
  return found[0];
};
const userGroup = (data: Template) => only(data, 'AWS::ElastiCache::UserGroup');
const redisSecrets = (data: Template) => resourcesOfType(data, 'AWS::SecretsManager::Secret')
  .filter((s) => /redis-password/.test(String(s.resource.Properties.Name)));

function container(compute: Template): Record<string, any> {
  const containers = only(compute, 'AWS::ECS::TaskDefinition').resource.Properties.ContainerDefinitions as any[];
  if (containers.length !== 1) throw new Error(`expected one container, found ${containers.length}`);
  return containers[0];
}
const environmentNames = (compute: Template) => (container(compute).Environment as any[]).map((e) => e.Name);
const taskSecret = (compute: Template, name: string) =>
  (container(compute).Secrets as any[]).find((s) => s.Name === name);
/** The command's text, with every CloudFormation function in it written as its JSON. */
function commandText(compute: Template): string {
  const [shell, flag, script] = container(compute).Command as any[];
  expect([shell, flag]).toEqual(['/bin/sh', '-lc']);
  if (typeof script === 'string') return script;
  return (script['Fn::Join'][1] as any[]).map((part) => (typeof part === 'string' ? part : JSON.stringify(part))).join('');
}

/** The types of the stores, the pool, the distribution and the network: what a step must not replace. */
const KEPT = /^AWS::(RDS|S3|Cognito|CloudFront|EC2|ElasticLoadBalancingV2|DynamoDB)::/;

/**
 * Every resource of `after` that `before` has under the same id and that
 * differs, by id. Not the CDK's own metadata resource: it lists the kinds of
 * construct in the stack and is no resource of the account.
 */
function changed(before: Template, after: Template): string[] {
  return Object.keys(after.Resources)
    .filter((id) => id in before.Resources && after.Resources[id].Type !== 'AWS::CDK::Metadata')
    .filter((id) => !isDeepStrictEqual(before.Resources[id], after.Resources[id]));
}
const added = (before: Template, after: Template) =>
  Object.keys(after.Resources).filter((id) => !(id in before.Resources));

describe('redisAccessControl, step by step', () => {
  const at = {} as Record<typeof REDIS_ACCESS_CONTROL[number], Templates>;
  let unset: Templates;
  beforeAll(() => {
    unset = synthesized();
    for (const value of REDIS_ACCESS_CONTROL) at[value] = synthesized(`redisAccessControl=${value}`);
  }, 5 * TIMEOUT);

  test('off is the default: every stack is what it is with the setting left out', () => {
    expect(at.off).toEqual(unset);
  });

  test('off: no user, no user group, no password, and the replication group names no group', () => {
    const data = at.off[DATA];
    expect(users(data)).toEqual([]);
    expect(resourcesOfType(data, 'AWS::ElastiCache::UserGroup')).toEqual([]);
    expect(redisSecrets(data)).toEqual([]);
    expect(replicationGroup(data).resource.Properties).not.toHaveProperty('UserGroupIds');
    const compute = at.off[COMPUTE];
    expect(environmentNames(compute)).toEqual(expect.arrayContaining(['REDIS_URL', 'WEBSOCKET_REDIS_URL']));
    expect(taskSecret(compute, 'REDIS_PASSWORD')).toBeUndefined();
    expect(commandText(compute)).not.toContain('REDIS');
  });

  test('each step changes one stack: Data, then Compute, then Data', () => {
    const differing = (a: Templates, b: Templates) =>
      Object.keys(a).filter((stack) => !isDeepStrictEqual(a[stack], b[stack]));
    expect(differing(at.off, at.attached)).toEqual([DATA]);
    expect(differing(at.attached, at.optional)).toEqual([COMPUTE]);
    expect(differing(at.optional, at.required)).toEqual([DATA]);
  });

  test('attached: Compute is off\'s, so the tasks are not replaced and send no password', () => {
    expect(at.attached[COMPUTE]).toEqual(at.off[COMPUTE]);
  });

  test('attached: the group is ElastiCache\'s own open `default` and the application\'s user', () => {
    const data = at.attached[DATA];
    expect(users(data).map((u) => u.resource.Properties.UserName)).toEqual([REDIS_APPLICATION_USER]);
    const app = userNamed(data, REDIS_APPLICATION_USER);
    expect(app.resource.Properties).toMatchObject({
      Engine: 'redis', UserId: 'open-webui-app', AccessString: 'on ~* &* +@all',
    });
    expect(app.resource.Properties).not.toHaveProperty('NoPasswordRequired');
    expect(userGroup(data).resource.Properties).toEqual({
      Engine: 'redis', UserGroupId: 'open-webui-redis', UserIds: ['default', { Ref: app.id }],
    });
    expect(replicationGroup(data).resource.Properties.UserGroupIds).toEqual([{ Ref: userGroup(data).id }]);
  });

  test('optional: Data is attached\'s, so no user or group changes while the tasks roll', () => {
    expect(at.optional[DATA]).toEqual(at.attached[DATA]);
  });

  test('optional: neither Redis URL is task environment; REDIS_PASSWORD is a task secret and the command composes both', () => {
    const compute = at.optional[COMPUTE];
    expect(environmentNames(compute)).not.toContain('REDIS_URL');
    expect(environmentNames(compute)).not.toContain('WEBSOCKET_REDIS_URL');
    for (const name of environmentNames(compute)) expect(name).not.toMatch(/PASSWORD|SECRET/);

    const [secret] = redisSecrets(at.optional[DATA]);
    const exported = Object.values(at.optional[DATA].Outputs ?? {})
      .filter((o) => JSON.stringify(o.Value) === JSON.stringify({ Ref: secret.id }));
    expect(exported).toHaveLength(1);
    expect(taskSecret(compute, 'REDIS_PASSWORD')).toEqual({
      Name: 'REDIS_PASSWORD', ValueFrom: { 'Fn::ImportValue': exported[0].Export!.Name },
    });

    const command = commandText(compute);
    const endpoint = Object.values(at.optional[DATA].Outputs ?? {}).find((o) =>
      o.Export && JSON.stringify(o.Value) === JSON.stringify({
        'Fn::GetAtt': [replicationGroup(at.optional[DATA]).id, 'PrimaryEndPoint.Address'],
      }))!;
    expect(command).toContain(
      `export REDIS_URL="rediss://${REDIS_APPLICATION_USER}:\${REDIS_PASSWORD}@`
      + `${JSON.stringify({ 'Fn::ImportValue': endpoint.Export!.Name })}:6379" && `
      + 'export WEBSOCKET_REDIS_URL="${REDIS_URL}/0" && ',
    );
    // Composed before the application starts, and after nothing that could fail without stopping it.
    expect(command.indexOf('export REDIS_URL=')).toBeLessThan(command.indexOf('exec bash start.sh'));
    expect(command.startsWith('export DATABASE_URL=')).toBe(true);
  });

  test('optional: the only change to the task is the URLs, the secret and the command; its execution role may read that one secret', () => {
    const before = at.attached[COMPUTE];
    const after = at.optional[COMPUTE];
    expect(added(before, after)).toEqual([]);
    expect(added(after, before)).toEqual([]);
    const ids = changed(before, after);
    const types = ids.map((id) => after.Resources[id].Type).sort();
    expect(types).toEqual(['AWS::ECS::TaskDefinition', 'AWS::IAM::Policy']);

    const policyId = ids.find((id) => after.Resources[id].Type === 'AWS::IAM::Policy')!;
    const statements = (t: Template) => t.Resources[policyId].Properties.PolicyDocument.Statement as any[];
    const text = (statement: any) => JSON.stringify(statement);
    const gained = statements(after).filter((s) => !statements(before).map(text).includes(text(s)));
    const lost = statements(before).filter((s) => !statements(after).map(text).includes(text(s)));
    expect(lost).toEqual([]);
    expect(gained).toEqual([{
      Action: ['secretsmanager:GetSecretValue', 'secretsmanager:DescribeSecret'],
      Effect: 'Allow',
      Resource: taskSecret(after, 'REDIS_PASSWORD').ValueFrom,
    }]);
    const executionRole = only(after, 'AWS::ECS::TaskDefinition').resource.Properties.ExecutionRoleArn;
    expect(after.Resources[policyId].Properties.Roles).toEqual([{ Ref: executionRole['Fn::GetAtt'][0] }]);
  });

  test('required: Compute is optional\'s, so the tasks that are signed in stay', () => {
    expect(at.required[COMPUTE]).toEqual(at.optional[COMPUTE]);
  });

  test('required: the group holds a closed `default` in place of the open one, and the same application user', () => {
    const data = at.required[DATA];
    const closed = userNamed(data, 'default');
    expect(closed.resource.Properties).toEqual({
      Engine: 'redis', UserId: 'open-webui-default', UserName: 'default',
      AccessString: 'off -@all', NoPasswordRequired: true,
    });
    const app = userNamed(data, REDIS_APPLICATION_USER);
    expect(app).toEqual(userNamed(at.optional[DATA], REDIS_APPLICATION_USER));
    expect(userGroup(data).resource.Properties.UserIds).toEqual([{ Ref: closed.id }, { Ref: app.id }]);
    expect(userGroup(data).resource.Properties.UserGroupId)
      .toBe(userGroup(at.optional[DATA]).resource.Properties.UserGroupId);
    // The step is the group's list of users and the user it gains: nothing else.
    expect(added(at.optional[DATA], data)).toEqual([closed.id]);
    expect(changed(at.optional[DATA], data)).toEqual([userGroup(data).id]);
    expect(at.required[DATA].Outputs).toEqual(at.optional[DATA].Outputs);
  });

  test('at every value the replication group is the same resource, different in one property, and no store, pool, distribution or network resource differs', () => {
    const off = at.off[DATA];
    for (const value of ['attached', 'required'] as const) {
      const data = at[value][DATA];
      // The same resource under the same id, different in one property that
      // ElastiCache changes without interruption and CloudFormation without
      // replacement.
      const group = replicationGroup(data);
      expect(group.id).toBe(replicationGroup(off).id);
      const { UserGroupIds, ...rest } = group.resource.Properties;
      expect(UserGroupIds).toHaveLength(1);
      expect({ ...group.resource, Properties: rest }).toEqual(replicationGroup(off).resource);

      expect(changed(off, data)).toEqual([group.id]);
      expect(added(data, off)).toEqual([]);
      for (const id of added(off, data)) {
        expect(data.Resources[id].Type).toMatch(/^AWS::(ElastiCache::User|ElastiCache::UserGroup|SecretsManager::Secret)$/);
      }
      // What Compute imports from Data at off is still exported, under the same name.
      for (const [id, output] of Object.entries(off.Outputs ?? {})) expect(data.Outputs![id]).toEqual(output);
    }
    for (const value of REDIS_ACCESS_CONTROL) {
      for (const stack of Object.keys(at.off)) {
        const kept = (t: Template) => Object.fromEntries(
          Object.entries(t.Resources).filter(([, r]) => KEPT.test(r.Type)),
        );
        expect(kept(at[value][stack])).toEqual(kept(at.off[stack]));
      }
    }
  });

  test('the password is generated, 32 letters and digits, and on the user as a dynamic reference: no template holds it', () => {
    const data = at.required[DATA];
    const [secret, ...others] = redisSecrets(data);
    expect(others).toEqual([]);
    expect(secret.resource.Properties).toEqual({
      Name: 'open-webui/redis-password-1',
      Description: expect.any(String),
      GenerateSecretString: { PasswordLength: 32, ExcludePunctuation: true, IncludeSpace: false },
    });
    expect(userNamed(data, REDIS_APPLICATION_USER).resource.Properties.Passwords).toEqual([
      { 'Fn::Join': ['', ['{{resolve:secretsmanager:', { Ref: secret.id }, ':SecretString:::}}']] },
    ]);
    // Nowhere else in any template of any value is there a password, a
    // reference that resolves to one, or a Redis URL with a user in it.
    for (const value of REDIS_ACCESS_CONTROL) {
      for (const [stack, template] of Object.entries(at[value])) {
        const text = JSON.stringify(template);
        // One reference more than at off (the database's own master
        // password is one there already), and only in Data.
        const references = (t: string) => t.split('{{resolve:').length - 1;
        expect({ value, stack, references: references(text) }).toEqual({
          value, stack,
          references: references(JSON.stringify(at.off[stack])) + (stack === DATA && value !== 'off' ? 1 : 0),
        });
        expect(text).not.toMatch(/rediss?:\/\/[^"$]*:[^"$]*@/);
        expect(text).not.toContain('"AuthToken"');
      }
    }
  });
});

describe('redisPasswordSerial: a new password with the one before it still taken', () => {
  const at = {} as Record<1 | 2 | 3, Templates>;
  beforeAll(() => {
    at[1] = synthesized('redisAccessControl=required');
    at[2] = synthesized('redisAccessControl=required', 'redisPasswordSerial=2');
    at[3] = synthesized('redisAccessControl=required', 'redisPasswordSerial=3');
  }, 3 * TIMEOUT);

  const names = (data: Template) => redisSecrets(data).map((s) => s.resource.Properties.Name);
  const byName = (data: Template, name: string) =>
    redisSecrets(data).find((s) => s.resource.Properties.Name === name)!;
  const exportOf = (data: Template, id: string) => {
    const found = Object.values(data.Outputs ?? {}).filter((o) => JSON.stringify(o.Value) === JSON.stringify({ Ref: id }));
    if (found.length !== 1) throw new Error(`expected one export of ${id}, found ${found.length}`);
    return found[0].Export!.Name;
  };
  const passwords = (data: Template) =>
    userNamed(data, REDIS_APPLICATION_USER).resource.Properties.Passwords as any[];
  const reference = (id: string) =>
    ({ 'Fn::Join': ['', ['{{resolve:secretsmanager:', { Ref: id }, ':SecretString:::}}']] });

  test.each([2, 3] as const)('at %d the user takes the password before and the new one, and Data exports both', (serial) => {
    const data = at[serial][DATA];
    const earlierName = `open-webui/redis-password-${serial - 1}`;
    const currentName = `open-webui/redis-password-${serial}`;
    expect(names(data).sort()).toEqual([earlierName, currentName]);
    const earlier = byName(data, earlierName);
    const current = byName(data, currentName);
    expect(passwords(data)).toEqual([reference(earlier.id), reference(current.id)]);
    // Both exported: the tasks that run import the earlier one until the
    // Compute stack has rolled, and CloudFormation refuses to drop an
    // export that is imported.
    expect(exportOf(data, earlier.id)).not.toBe(exportOf(data, current.id));
    expect(taskSecret(at[serial][COMPUTE], 'REDIS_PASSWORD').ValueFrom)
      .toEqual({ 'Fn::ImportValue': exportOf(data, current.id) });
  });

  test.each([2, 3] as const)('raising to %d keeps the secret, the export and the user of the serial before', (serial) => {
    const before = at[(serial - 1) as 1 | 2][DATA];
    const after = at[serial][DATA];
    const name = `open-webui/redis-password-${serial - 1}`;
    // The same logical id, so the same secret and the same value: the
    // password the running tasks hold is still one of the user's two.
    expect(byName(after, name)).toEqual(byName(before, name));
    expect(exportOf(after, byName(after, name).id)).toBe(exportOf(before, byName(before, name).id));
    const user = userNamed(after, REDIS_APPLICATION_USER);
    expect(user.id).toBe(userNamed(before, REDIS_APPLICATION_USER).id);
    const { Passwords: a, ...restAfter } = user.resource.Properties;
    const { Passwords: b, ...restBefore } = userNamed(before, REDIS_APPLICATION_USER).resource.Properties;
    expect(restAfter).toEqual(restBefore);
    expect(a).toContainEqual(b[b.length - 1]);
    // Nothing but the user changes, and the group and the replication group do not.
    expect(changed(before, after)).toEqual([user.id]);
  });

  test('at 3 the password of serial 1 is gone: two raises end it', () => {
    expect(names(at[3][DATA])).not.toContain('open-webui/redis-password-1');
    expect(JSON.stringify(at[3][DATA])).not.toContain(byName(at[1][DATA], 'open-webui/redis-password-1').id);
  });

  test('a serial with access control off stops the synthesis and says why', () => {
    const s = synthesize([...ARGS, '-c', 'redisPasswordSerial=2']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('redisPasswordSerial is "2" and redisAccessControl is \'off\'');
  }, TIMEOUT);
});

describe('a named environment', () => {
  test('ids and the secret\'s name start with the environment; no id is longer than ElastiCache takes', () => {
    const data = synthesized('environment=dev', 'redisAccessControl=required', 'redisPasswordSerial=2')['OpenWebUI-Dev-Data'];
    expect(users(data).map((u) => u.resource.Properties.UserId).sort())
      .toEqual(['dev-open-webui-app', 'dev-open-webui-default']);
    expect(userGroup(data).resource.Properties.UserGroupId).toBe('dev-open-webui-redis');
    expect(redisSecrets(data).map((s) => s.resource.Properties.Name).sort())
      .toEqual(['open-webui/dev-redis-password-1', 'open-webui/dev-redis-password-2']);
    for (const id of [
      ...users(data).map((u) => u.resource.Properties.UserId), userGroup(data).resource.Properties.UserGroupId,
    ]) {
      expect(id.length).toBeLessThanOrEqual(40);
      // No serial in an id: a new password is not a new user.
      expect(id).not.toMatch(/[0-9]/);
    }
  }, TIMEOUT);
});

describe('what the two settings take (lib/data-settings.ts)', () => {
  test.each(REDIS_ACCESS_CONTROL)('redisAccessControl takes %p', (value) => {
    expect(checkedDataSettings({ redisAccessControl: value }).redisAccessControl).toBe(value);
  });

  test('redisAccessControl left out, or empty, is off', () => {
    for (const value of [undefined, null, '']) {
      expect(checkedDataSettings({ redisAccessControl: value }).redisAccessControl).toBe('off');
    }
  });

  test.each(['on', 'true', 'Required', 'required ', 'enabled', true, 1, ['required']])(
    'redisAccessControl refuses %p', (value) => {
      expect(() => checkedDataSettings({ redisAccessControl: value }))
        .toThrow("redisAccessControl must be one of 'off', 'attached', 'optional', 'required'");
    },
  );

  test.each([[1, 1], ['1', 1], [2, 2], ['37', 37], [9999, 9999]])('redisPasswordSerial takes %p', (value, serial) => {
    expect(checkedDataSettings({ redisAccessControl: 'attached', redisPasswordSerial: value }).redisPasswordSerial)
      .toBe(serial);
  });

  test('redisPasswordSerial left out is 1, at every value of redisAccessControl', () => {
    for (const value of REDIS_ACCESS_CONTROL) {
      expect(checkedDataSettings({ redisAccessControl: value }).redisPasswordSerial).toBe(1);
    }
  });

  test.each([0, '0', -1, 1.5, '1.5', '01', ' 2', '2a', 10000, true, [2]])('redisPasswordSerial refuses %p', (value) => {
    expect(() => checkedDataSettings({ redisAccessControl: 'required', redisPasswordSerial: value }))
      .toThrow('redisPasswordSerial must be a whole number from 1 to 9999');
  });

  test.each([1, '1', 2])('redisPasswordSerial %p is refused while redisAccessControl is off: a setting that does nothing', (value) => {
    for (const control of [undefined, 'off']) {
      expect(() => checkedDataSettings({ redisAccessControl: control, redisPasswordSerial: value }))
        .toThrow("redisAccessControl is 'off': there is no Redis user and no password");
    }
  });
});
