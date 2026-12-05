// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as wafv2 from 'aws-cdk-lib/aws-wafv2';

/** Requests one address may make in five minutes before the web ACL blocks it. */
export const WAF_RATE_LIMIT = 3000;

/** A web ACL CloudFront can use: scope CLOUDFRONT, which exists only in us-east-1 (`global`). */
const CLOUDFRONT_WEB_ACL_ARN = /^arn:aws[a-z-]*:wafv2:us-east-1:\d{12}:global\/webacl\/[^/]+\/[0-9a-f-]+$/;

/**
 * A function CloudFront can run at the edge: a numbered version, in
 * us-east-1. `$LATEST` and an alias have no number and are refused here, as
 * CloudFront refuses them at deploy.
 */
const EDGE_FUNCTION_VERSION_ARN = /^arn:aws:lambda:us-east-1:\d{12}:function:[A-Za-z0-9_-]{1,64}:[1-9]\d*$/;

export interface AppEdgeOptions {
  /**
   * Context `waf`: `on` creates a web ACL in this stack and puts it on the
   * distribution. Off by default; anything but `on`, `off` or nothing is
   * refused, so that a misspelt setting is not a distribution without one.
   */
  waf?: string;
  /** Context `webAclArn`: an existing CloudFront web ACL, instead of `waf=on`. */
  webAclArn?: string;
  /**
   * Context `edgeViewerRequestArn`: a Lambda@Edge function version of the
   * operator's own, run on every viewer request of the default behavior.
   * Nothing is created for it here: no function, no role, no statement.
   */
  edgeViewerRequestArn?: unknown;
}

export interface AppEdge {
  /** For the distribution's default behavior. */
  responseHeadersPolicy: cloudfront.IResponseHeadersPolicy;
  /**
   * For the distribution's default behavior: the operator's viewer-request
   * function when one is named, otherwise undefined (no association).
   */
  edgeLambdas?: cloudfront.EdgeLambda[];
  /** For the distribution itself. */
  distribution: Pick<cloudfront.DistributionProps, 'enableLogging' | 'logBucket' | 'logFilePrefix' | 'webAclId'>;
  /**
   * For the distribution when it has a certificate of its own (a custom
   * domain). On its cloudfront.net name CloudFront fixes the policy at TLSv1
   * and takes no other: CDK then writes no ViewerCertificate and warns about
   * a floor it was given.
   */
  minimumProtocolVersion: cloudfront.SecurityPolicyProtocol;
}

/**
 * What the application's distribution carries at the edge: response headers,
 * an access log, a TLS floor and, when asked for, a web ACL and a
 * viewer-request function of the operator's.
 */
export function appEdge(stack: cdk.Stack, options: AppEdgeOptions): AppEdge {
  // Standard logging writes through the bucket's ACL (the log-delivery
  // grant CloudFront adds), so the bucket keeps ACLs on. It holds viewer
  // addresses and request paths with their query strings: private, TLS only,
  // each object gone after 90 days. The bucket stays when the stack is
  // deleted, like the uploads bucket: a log is not removed with what it
  // recorded, and emptying it would take a function with its own role.
  const accessLogs = new s3.Bucket(stack, 'EdgeAccessLogs', {
    blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    encryption: s3.BucketEncryption.S3_MANAGED,
    enforceSSL: true,
    objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_PREFERRED,
    removalPolicy: cdk.RemovalPolicy.RETAIN,
    lifecycleRules: [{ expiration: cdk.Duration.days(90) }],
  });
  new cdk.CfnOutput(stack, 'EdgeAccessLogBucket', {
    value: accessLogs.bucketName,
    description: 'Access log of the application\'s distribution (prefix cloudfront/, 90 days)',
  });

  return {
    // The AWS managed policy: Strict-Transport-Security (one year),
    // X-Content-Type-Options nosniff, X-Frame-Options SAMEORIGIN,
    // Referrer-Policy strict-origin-when-cross-origin and
    // X-XSS-Protection 1; mode=block. Only nosniff replaces
    // what the application sends; for the others the application's own header
    // wins, so its security-header settings still work. No
    // Content-Security-Policy here: Open WebUI needs inline scripts and
    // renders model output in frames of its own, and a policy strict enough
    // to mean something is the application's to state (its
    // CONTENT_SECURITY_POLICY setting).
    responseHeadersPolicy: cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
    edgeLambdas: edgeViewerRequest(stack, options.edgeViewerRequestArn),
    // TLS 1.2 and 1.3 with forward-secret AEAD ciphers only. Stated, so that
    // the floor is this file's and not a default of the CDK version in use.
    minimumProtocolVersion: cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
    distribution: {
      enableLogging: true,
      logBucket: accessLogs,
      logFilePrefix: 'cloudfront/',
      webAclId: webAclArn(stack, options),
    },
  };
}

function edgeViewerRequest(stack: cdk.Stack, arn: unknown): cloudfront.EdgeLambda[] | undefined {
  if (arn === undefined) return undefined;
  // From deploy.config.json the value can be any JSON: only a string is read.
  if (typeof arn !== 'string' || !EDGE_FUNCTION_VERSION_ARN.test(arn)) {
    throw new Error(
      'edgeViewerRequestArn must be a numbered version of a Lambda function in us-east-1 '
      + '(arn:aws:lambda:us-east-1:<account>:function:<name>:<version number>): CloudFront runs no other region\'s '
      + `function, no $LATEST and no alias. Got ${JSON.stringify(arn)}.`,
    );
  }
  // The request body is not handed to the function (CloudFront's default):
  // a viewer-request function that decides on headers and cookies needs none.
  return [{
    eventType: cloudfront.LambdaEdgeEventType.VIEWER_REQUEST,
    functionVersion: lambda.Version.fromVersionArn(stack, 'EdgeViewerRequest', arn),
  }];
}

function webAclArn(stack: cdk.Stack, options: AppEdgeOptions): string | undefined {
  const waf = options.waf ?? 'off';
  if (waf !== 'on' && waf !== 'off') {
    throw new Error(`waf must be "on" or "off", got "${waf}".`);
  }
  if (options.webAclArn !== undefined) {
    if (waf === 'on') {
      throw new Error('waf=on creates a web ACL and webAclArn names an existing one: give one of them.');
    }
    if (!CLOUDFRONT_WEB_ACL_ARN.test(options.webAclArn)) {
      throw new Error(
        'webAclArn must be a CloudFront web ACL (arn:aws:wafv2:us-east-1:<account>:global/webacl/<name>/<id>), '
        + `got "${options.webAclArn}".`,
      );
    }
    return options.webAclArn;
  }
  if (waf === 'off') return undefined;
  if (stack.region !== 'us-east-1') {
    // Also refuses a region that is not known at synthesis.
    throw new Error(
      `waf=on creates the web ACL in this stack, and a web ACL for CloudFront exists only in us-east-1 (this stack: ${stack.region}). `
      + 'Create one there and pass -c webAclArn=<its ARN>.',
    );
  }

  const visibility = (metricName: string): wafv2.CfnWebACL.VisibilityConfigProperty => ({
    cloudWatchMetricsEnabled: true,
    sampledRequestsEnabled: true,
    metricName,
  });
  const managed = (name: string, priority: number): wafv2.CfnWebACL.RuleProperty => ({
    name,
    priority,
    overrideAction: { none: {} },
    statement: { managedRuleGroupStatement: { vendorName: 'AWS', name } },
    visibilityConfig: visibility(name),
  });
  // Three rules, chosen to leave a chat application working. The common
  // rule set is left out on purpose: it blocks a request body over 8 KB and
  // bodies that look like script, which is what a long prompt, an upload or
  // pasted code are.
  const webAcl = new wafv2.CfnWebACL(stack, 'EdgeWebAcl', {
    scope: 'CLOUDFRONT',
    description: 'Open WebUI: address reputation, known bad inputs, a rate limit by address',
    defaultAction: { allow: {} },
    visibilityConfig: visibility('OpenWebUIEdge'),
    rules: [
      managed('AWSManagedRulesAmazonIpReputationList', 0),
      managed('AWSManagedRulesKnownBadInputsRuleSet', 1),
      {
        name: 'RateLimitByAddress',
        priority: 2,
        action: { block: {} },
        statement: { rateBasedStatement: { limit: WAF_RATE_LIMIT, aggregateKeyType: 'IP' } },
        visibilityConfig: visibility('RateLimitByAddress'),
      },
    ],
  });
  return webAcl.attrArn;
}
