// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
module.exports = {
  preset: 'ts-jest',
  testEnvironment: 'node',
  roots: ['<rootDir>/test'],
  testMatch: ['**/*.test.ts'],
  // Every test file synthesizes the real app as a child process, and those
  // that turn metering on share one placeholder for the console build
  // (test/console-placeholder.ts): one file at a time.
  maxWorkers: 1,
  // The Gateway stack refuses to package the function that carries its own
  // Python packages (the model refresher) until the command has installed
  // them; a test run stands in for the command where it has not run
  // (test/gateway-packages-placeholder.ts).
  globalSetup: '<rootDir>/test/global-setup.ts',
  globalTeardown: '<rootDir>/test/global-teardown.ts',
};
