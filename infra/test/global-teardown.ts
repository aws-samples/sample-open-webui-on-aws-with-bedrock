// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import { removePlaceholders } from './gateway-packages-placeholder';

export default function globalTeardown(): void {
  removePlaceholders();
}
