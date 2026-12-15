// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// The network's NAT gateways and VPC endpoints, read from the templates of
// the REAL composition root (bin/app.ts). The number of NAT gateways is a
// setting (lib/network-settings.ts) whose default is one for each
// Availability Zone; each endpoint is there for a call the tasks make, and
// the deployment guide names that call. These tests hold the default, the
// setting, the list of endpoints and the guide's table of them.

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

import { NETWORK_AVAILABILITY_ZONES, NETWORK_SETTING_DEFAULTS, checkedNetworkSettings } from '../lib/network-settings';
import { ADDRESS_ARGS, CREDENTIAL_FREE_ARGS, IMAGE_ARGS, INFRA_DIR, OFFLINE_ARGS, Template, resourcesOfType, synthesize } from './offline';

const ARGS = [...OFFLINE_ARGS, '-c', 'metering=off'];
const TIMEOUT = 240_000;
const REGION = 'us-east-1'; // the offline synthesis's

function network(args: string[], stack = 'OpenWebUI-Network'): Template {
  const s = synthesize(args);
  if (s.status !== 0) throw new Error(s.output);
  return s.templates[stack];
}

/** Synthesizes with a deploy.config.json of this content. */
function withConfigFile(content: Record<string, unknown>, extra: string[]) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'owui-network-test-'));
  try {
    const file = path.join(dir, 'deploy.config.json');
    fs.writeFileSync(file, JSON.stringify(content));
    return synthesize([...CREDENTIAL_FREE_ARGS, ...IMAGE_ARGS, ...ADDRESS_ARGS,
      '-c', `deployConfig=${file}`, '-c', 'metering=off', ...extra]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

const natGateways = (t: Template) => resourcesOfType(t, 'AWS::EC2::NatGateway');
const logicalIds = (t: Template, type: string) => resourcesOfType(t, type).map((r) => r.id).sort();

/**
 * For each private subnet, in the order of its zone: the logical id of the
 * subnet its default route's NAT gateway is in.
 */
function natSubnetOfEachPrivateSubnet(t: Template): string[] {
  const routes = resourcesOfType(t, 'AWS::EC2::Route')
    .filter((r) => r.resource.Properties.NatGatewayId !== undefined)
    .sort((a, b) => a.id.localeCompare(b.id));
  return routes.map((route) => {
    expect(route.id).toMatch(/PrivateSubnet[12]DefaultRoute/);
    expect(route.resource.Properties.DestinationCidrBlock).toBe('0.0.0.0/0');
    const gateway = t.Resources[route.resource.Properties.NatGatewayId.Ref];
    expect(gateway.Type).toBe('AWS::EC2::NatGateway');
    return gateway.Properties.SubnetId.Ref as string;
  });
}

/** Each endpoint's service, with the Region written as the guide writes it. */
function endpointServices(t: Template): Record<string, string> {
  const services: Record<string, string> = {};
  for (const { resource } of resourcesOfType(t, 'AWS::EC2::VPCEndpoint')) {
    const name = resource.Properties.ServiceName;
    const text: string = typeof name === 'string'
      ? name.replace(`.${REGION}.`, '.<region>.')
      : name['Fn::Join'][1].map((part: any) => (typeof part === 'string' ? part : '<region>')).join('');
    services[text] = resource.Properties.VpcEndpointType;
  }
  return services;
}

describe('the network, as deployed by default', () => {
  let net: Template;
  let compute: Template;
  beforeAll(() => {
    const s = synthesize(ARGS);
    if (s.status !== 0) throw new Error(s.output);
    net = s.templates['OpenWebUI-Network'];
    compute = s.templates['OpenWebUI-Compute'];
  }, TIMEOUT);

  test('the private subnets the stack names, and deploy.sh finds by their tag, are the load balancer\'s', () => {
    // Under VPC Block Public Access these are the subnets to have excluded (the guide, "VPC Block
    // Public Access"): deploy.sh looks for them by the tag, and --network-only prints the output.
    const tagged = resourcesOfType(net, 'AWS::EC2::Subnet')
      .filter((subnet) => (subnet.resource.Properties.Tags as Array<{ Key: string; Value: string }>)
        .some((tag) => tag.Key === 'aws-cdk:subnet-type' && tag.Value === 'Private'))
      .map((subnet) => subnet.id).sort();
    expect(tagged).toHaveLength(NETWORK_AVAILABILITY_ZONES);
    const script = fs.readFileSync(path.join(INFRA_DIR, '..', 'deploy.sh'), 'utf-8');
    expect(script).toContain('"Name=tag:aws-cdk:subnet-type,Values=Private"');

    const output = (net.Outputs as Record<string, any>).PrivateSubnetIds.Value;
    expect(output['Fn::Join'][0]).toBe(',');
    expect(output['Fn::Join'][1].map((part: any) => part.Ref).sort()).toEqual(tagged);

    // The one load balancer, internal, the target of the CloudFront VPC origin: its subnets are
    // read from the network stack's exports.
    const exported: Record<string, string> = {};
    for (const o of Object.values(net.Outputs as Record<string, any>)) {
      if (typeof o.Export?.Name === 'string' && typeof o.Value?.Ref === 'string') exported[o.Export.Name] = o.Value.Ref;
    }
    const balancers = resourcesOfType(compute, 'AWS::ElasticLoadBalancingV2::LoadBalancer');
    expect(balancers).toHaveLength(1);
    expect(balancers[0].resource.Properties.Scheme).toBe('internal');
    const placed = (balancers[0].resource.Properties.Subnets as any[]).map((subnet) => exported[subnet['Fn::ImportValue']]).sort();
    expect(placed).toEqual(tagged);
    const origins = resourcesOfType(compute, 'AWS::CloudFront::VpcOrigin');
    expect(origins).toHaveLength(1);
    expect(origins[0].resource.Properties.VpcOriginEndpointConfig.Arn).toEqual({ Ref: balancers[0].id });

    // And they have no route to the internet gateway: an exclusion of them opens no path the
    // subnets themselves have.
    for (const subnet of tagged) {
      const tables = resourcesOfType(net, 'AWS::EC2::SubnetRouteTableAssociation')
        .filter((a) => a.resource.Properties.SubnetId.Ref === subnet).map((a) => a.resource.Properties.RouteTableId.Ref);
      expect(tables).toHaveLength(1);
      const routes = resourcesOfType(net, 'AWS::EC2::Route').filter((r) => r.resource.Properties.RouteTableId.Ref === tables[0]);
      expect(routes.length).toBeGreaterThan(0);
      for (const route of routes) expect(route.resource.Properties.GatewayId).toBeUndefined();
    }
  });

  test('the default is one NAT gateway for each of the two Availability Zones', () => {
    expect(NETWORK_AVAILABILITY_ZONES).toBe(2);
    expect(NETWORK_SETTING_DEFAULTS.natGateways).toBe(2);
    expect(checkedNetworkSettings({})).toEqual({ natGateways: 2 });
  });

  test('two NAT gateways, each in its own public subnet with its own address', () => {
    const gateways = natGateways(net);
    expect(gateways).toHaveLength(2);
    const subnets = gateways.map((g) => g.resource.Properties.SubnetId.Ref);
    expect(new Set(subnets).size).toBe(2);
    for (const subnet of subnets) expect(subnet).toMatch(/PublicSubnet[12]Subnet/);
    expect(resourcesOfType(net, 'AWS::EC2::EIP')).toHaveLength(2);
  });

  test('each private subnet leaves through the NAT gateway of its own zone', () => {
    const [first, second] = natSubnetOfEachPrivateSubnet(net);
    expect(first).toMatch(/PublicSubnet1Subnet/);
    expect(second).toMatch(/PublicSubnet2Subnet/);
  });

  test('the endpoints are Amazon S3 (gateway) and Amazon ECR twice, CloudWatch Logs and Secrets Manager (interface)', () => {
    expect(endpointServices(net)).toEqual({
      'com.amazonaws.<region>.s3': 'Gateway',
      'com.amazonaws.<region>.ecr.api': 'Interface',
      'com.amazonaws.<region>.ecr.dkr': 'Interface',
      'com.amazonaws.<region>.logs': 'Interface',
      'com.amazonaws.<region>.secretsmanager': 'Interface',
    });
  });

  test('there is no Amazon Bedrock Runtime endpoint, and no security group left from one', () => {
    expect(JSON.stringify(net)).not.toMatch(/bedrock/i);
    // One group for each interface endpoint, the tasks' and the load balancer's.
    expect(resourcesOfType(net, 'AWS::EC2::SecurityGroup')).toHaveLength(4 + 2);
  });

  test('each interface endpoint is in both private subnets and answers the service\'s own name', () => {
    const interfaces = resourcesOfType(net, 'AWS::EC2::VPCEndpoint')
      .filter((e) => e.resource.Properties.VpcEndpointType === 'Interface');
    expect(interfaces).toHaveLength(4);
    for (const { resource } of interfaces) {
      expect(resource.Properties.PrivateDnsEnabled).toBe(true);
      const subnets = resource.Properties.SubnetIds.map((s: any) => s.Ref);
      expect(new Set(subnets).size).toBe(2);
      for (const subnet of subnets) expect(subnet).toMatch(/PrivateSubnet[12]Subnet/);
    }
  });

  test('no endpoint carries a policy of the sample\'s', () => {
    const endpoints = resourcesOfType(net, 'AWS::EC2::VPCEndpoint');
    expect(endpoints).toHaveLength(5);
    for (const { resource } of endpoints) expect(resource.Properties.PolicyDocument).toBeUndefined();
  });

  test('the deployment guide\'s table names exactly these endpoints, each with what uses it', () => {
    const guide = fs.readFileSync(path.join(INFRA_DIR, '..', 'docs', 'AWS_DEPLOYMENT_GUIDE.md'), 'utf-8');
    const rows: Record<string, string> = {};
    for (const line of guide.split('\n')) {
      const row = /^\| `(com\.amazonaws\.<region>\.[a-z0-9.-]+)` \| (Gateway|Interface) \| (.+) \|$/.exec(line);
      if (!row) continue;
      expect(rows[row[1]]).toBeUndefined();
      rows[row[1]] = row[2];
      expect(row[3].trim().length).toBeGreaterThan(20);
    }
    expect(rows).toEqual(endpointServices(net));
  });

  describe('natGateways=1', () => {
    let one: Template;
    beforeAll(() => { one = network([...ARGS, '-c', 'natGateways=1']); }, TIMEOUT);

    test('one NAT gateway, in the first public subnet, with one address', () => {
      const gateways = natGateways(one);
      expect(gateways).toHaveLength(1);
      expect(gateways[0].resource.Properties.SubnetId.Ref).toMatch(/PublicSubnet1Subnet/);
      expect(resourcesOfType(one, 'AWS::EC2::EIP')).toHaveLength(1);
    });

    test('both private subnets leave through it', () => {
      const subnets = natSubnetOfEachPrivateSubnet(one);
      expect(subnets).toHaveLength(2);
      for (const subnet of subnets) expect(subnet).toMatch(/PublicSubnet1Subnet/);
    });

    test('the gateway it keeps is the default\'s first: nothing else in the stack is added, renamed or changed', () => {
      const removed = Object.keys(net.Resources).filter((id) => !(id in one.Resources));
      expect(removed.map((id) => net.Resources[id].Type).sort()).toEqual(['AWS::EC2::EIP', 'AWS::EC2::NatGateway']);
      for (const id of removed) expect(id).toMatch(/PublicSubnet2/);
      expect(Object.keys(one.Resources).filter((id) => !(id in net.Resources))).toEqual([]);
      const changed = Object.keys(one.Resources)
        .filter((id) => JSON.stringify(one.Resources[id]) !== JSON.stringify(net.Resources[id]));
      expect(changed).toHaveLength(1);
      expect(changed[0]).toMatch(/PrivateSubnet2DefaultRoute/);
      expect(logicalIds(one, 'AWS::EC2::Subnet')).toEqual(logicalIds(net, 'AWS::EC2::Subnet'));
      // What the other stacks import from this one.
      expect(one.Outputs).toEqual(net.Outputs);
    });
  });

  test('natGateways=2 is the default\'s template', () => {
    expect(network([...ARGS, '-c', 'natGateways=2'])).toEqual(net);
  }, TIMEOUT);
});

describe('natGateways in deploy.config.json', () => {
  test('the default deployment reads the plain key', () => {
    const s = withConfigFile({ natGateways: 1 }, []);
    if (s.status !== 0) throw new Error(s.output);
    expect(natGateways(s.templates['OpenWebUI-Network'])).toHaveLength(1);
  }, TIMEOUT);

  test('a named environment reads its own key and not the plain one', () => {
    const own = withConfigFile({ devNatGateways: '1', natGateways: 2 }, ['-c', 'environment=dev']);
    if (own.status !== 0) throw new Error(own.output);
    expect(natGateways(own.templates['OpenWebUI-Dev-Network'])).toHaveLength(1);

    const plain = withConfigFile({ natGateways: 1 }, ['-c', 'environment=dev']);
    if (plain.status !== 0) throw new Error(plain.output);
    expect(natGateways(plain.templates['OpenWebUI-Dev-Network'])).toHaveLength(2);
  }, 2 * TIMEOUT);

  test('context is read before the file, and a named environment\'s own key in it too', () => {
    const s = withConfigFile({ devNatGateways: 2 }, ['-c', 'environment=dev', '-c', 'devNatGateways=1']);
    if (s.status !== 0) throw new Error(s.output);
    expect(natGateways(s.templates['OpenWebUI-Dev-Network'])).toHaveLength(1);
  }, TIMEOUT);
});

describe('a value natGateways does not take', () => {
  test.each([0, '0', 3, '3', -1, '1.5', 1.5, 'two', '01', ' 1', true, [1], { count: 1 }])(
    '%j is refused, and the refusal names the setting',
    (value) => {
      expect(() => checkedNetworkSettings({ natGateways: value }))
        .toThrow(`natGateways must be a whole number from 1 to 2, got ${JSON.stringify(value)}.`);
    },
  );

  test.each([[1, 1], ['1', 1], [2, 2], ['2', 2], [undefined, 2], [null, 2], ['', 2]])(
    '%j is %d',
    (value, count) => {
      expect(checkedNetworkSettings({ natGateways: value })).toEqual({ natGateways: count });
    },
  );

  test('the synthesis stops on it', () => {
    const s = synthesize([...ARGS, '-c', 'natGateways=0']);
    expect(s.status).not.toBe(0);
    expect(s.output).toContain('natGateways must be a whole number from 1 to 2, got "0".');
  }, TIMEOUT);
});
