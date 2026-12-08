// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as cxapi from 'aws-cdk-lib/cx-api';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { Construct } from 'constructs';

/**
 * The code of a function whose package is put together from several places
 * of the repository, in a directory that lives only while CDK reads it.
 *
 * `fill` is given a new, empty directory under the system's temporary
 * directory and writes the package into it. CDK fingerprints that directory
 * and copies it into the output directory (`asset.<hash>`) when the function
 * binds its code, inside the function's constructor; the directory is removed
 * as soon as that has returned or thrown, so a synthesis leaves no copy of
 * the package outside its output directory, also when `fill` or the staging
 * stops it. The asset's hash is of the directory's content, not of its name:
 * it is the hash `lambda.Code.fromAsset` gives the same files.
 *
 * Two cases keep the directory. A synthesis with asset staging off
 * (`cdk synth --no-staging`, for running a function locally) makes no copy,
 * and its output names the directory itself. And a process that is killed
 * while the package is being written or copied removes nothing: no signal
 * handler is installed here, since that would change how the whole app
 * answers a signal.
 */
export class TemporaryDirectoryCode extends lambda.Code {
  public readonly isInline = false;
  private asset?: lambda.AssetCode;

  /**
   * @param prefix the directory's name before the characters that make it unique
   * @param fill writes the package into the directory it is given
   */
  constructor(private readonly prefix: string, private readonly fill: (dir: string) => void) {
    super();
  }

  public bind(scope: Construct): lambda.CodeConfig {
    if (this.asset) return this.asset.bind(scope);
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), this.prefix));
    let named = false;
    try {
      this.fill(dir);
      const asset = new lambda.AssetCode(dir);
      const config = asset.bind(scope);
      this.asset = asset;
      named = Boolean(scope.node.tryGetContext(cxapi.DISABLE_ASSET_STAGING_CONTEXT));
      return config;
    } finally {
      if (!named) fs.rmSync(dir, { recursive: true, force: true });
    }
  }

  public bindToResource(resource: cdk.CfnResource, options?: lambda.ResourceBindOptions): void {
    if (!this.asset) throw new Error('bindToResource() must be called after bind()');
    this.asset.bindToResource(resource, options);
  }
}
