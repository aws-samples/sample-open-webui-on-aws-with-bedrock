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
};
