// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import { placePlaceholders, removePlaceholders } from './gateway-packages-placeholder';

let hooked = false;

export default function globalSetup(): void {
  placePlaceholders();
  if (hooked) return; // watch mode sets up again for each run
  hooked = true;
  // A run that is interrupted never reaches the teardown.
  process.once('exit', () => removePlaceholders());
  for (const [signal, status] of [['SIGINT', 130], ['SIGTERM', 143]] as const) {
    process.once(signal, () => {
      removePlaceholders();
      process.exit(status);
    });
  }
}
