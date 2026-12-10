// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
/**
 * The network's settings, read from CDK context or deploy.config.json
 * (bin/app.ts) and checked here, before any stack is made: a value that is
 * not what the setting takes stops the synthesis and names the setting.
 */
import { absent } from './data-settings';

/** The Availability Zones the VPC spans: a public and a private subnet in each. */
export const NETWORK_AVAILABILITY_ZONES = 2;

export interface NetworkSettings {
  /**
   * NAT gateways, from one to one for each Availability Zone. With fewer
   * than one a zone, a private subnet whose zone has none routes to another
   * zone's.
   */
  natGateways: number;
}

export const NETWORK_SETTING_DEFAULTS: NetworkSettings = {
  // One a zone: a zone's loss takes no other zone's way out with it.
  natGateways: NETWORK_AVAILABILITY_ZONES,
};

export function checkedNetworkSettings(raw: { natGateways?: unknown }): NetworkSettings {
  return { natGateways: natGatewayCount(raw.natGateways) };
}

function natGatewayCount(value: unknown): number {
  if (absent(value)) return NETWORK_SETTING_DEFAULTS.natGateways;
  // Context gives a string, the config file a number or a string.
  const text = typeof value === 'number' ? String(value) : value;
  const count = typeof text === 'string' && /^[1-9][0-9]*$/.test(text) ? Number(text) : NaN;
  // None is refused: the tasks pull their image and reach the gateway, the
  // sign-in endpoints and the model catalog through a NAT gateway.
  if (!(count >= 1 && count <= NETWORK_AVAILABILITY_ZONES)) {
    throw new Error(
      `natGateways must be a whole number from 1 to ${NETWORK_AVAILABILITY_ZONES}, got ${JSON.stringify(value)}.`,
    );
  }
  return count;
}
