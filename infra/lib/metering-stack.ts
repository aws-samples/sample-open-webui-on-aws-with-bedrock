// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cwactions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as cognito from 'aws-cdk-lib/aws-cognito';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { DynamoEventSource } from 'aws-cdk-lib/aws-lambda-event-sources';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as apigwv2 from 'aws-cdk-lib/aws-apigatewayv2';
import * as apigwv2Authorizers from 'aws-cdk-lib/aws-apigatewayv2-authorizers';
import * as apigwv2Integrations from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as ssm from 'aws-cdk-lib/aws-ssm';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as fs from 'fs';
import * as path from 'path';
import { Construct } from 'constructs';
import { ADMIN_API_SETTING_DEFAULTS } from './admin-api-settings';
import { CANARY_PASSWORD_LENGTH } from './auth-settings';
import { MeteringConsole } from './metering-console';
import { METERING_CANARY_GROUP } from './gateway-settings';
import { ServedCanaryLanes } from './served-canary-settings';
import { TemporaryDirectoryCode } from './temporary-asset';

/**
 * The `Reason` values with which the interceptor, in ENFORCE, answers 503 or
 * 500: metering's own fault, not the caller's. An alarm names its metrics one
 * by one, so this list is written out; test/metering-observability.test.ts
 * holds it equal to the reasons of that status in the interceptor's own table
 * (REFUSALS in gateway/metering-interceptor/index.py).
 */
export const METERING_FAULT_REASONS = ['no_key_url', 'key_fetch', 'no_table', 'store', 'internal'];

export interface MeteringStackProps extends cdk.StackProps {
  userPool: cognito.UserPool;
  userPoolClient: cognito.UserPoolClient;
  /**
   * The gateway stack's canary app client (ADMIN_USER_PASSWORD_AUTH only,
   * allow-listed on the gateway). The main app client is SRP+secret and
   * cannot authenticate headlessly — the canaries MUST use this one, through
   * AdminInitiateAuth with their own role.
   */
  canaryClient: cognito.UserPoolClient;
  /** Gateway id (dashboard links + canary target). */
  gatewayId: string;
  /** Gateway inference base URL (…/inference), for the canaries. */
  gatewayInferenceUrl: string;
  /** Managed Login domain host (…amazoncognito.com), for the console's OIDC flow. */
  userPoolDomainName: string;
  /** Resource-name prefix (e.g. "dev", "prod"). Empty for the default single-env deploy. */
  environmentPrefix?: string;
  /** The served canary's lanes, each with the model it asks (lib/served-canary-settings.ts). */
  servedCanaryLanes: ServedCanaryLanes;
  /**
   * Requests a second the admin API's two stages take, as the default of
   * their routes: the setting `adminApiRateLimit`
   * (lib/admin-api-settings.ts). Not given: 50.
   */
  adminApiRateLimit?: number;
  /**
   * The burst of requests the admin API's two stages take above the rate,
   * the setting `adminApiBurstLimit` (lib/admin-api-settings.ts). Not
   * given: 100.
   */
  adminApiBurstLimit?: number;
}

type CanaryMode = 'block' | 'capture' | 'served';

/**
 * Opt-in metering / consumption-tracking / quota-enforcement module.
 *
 * OFF BY DEFAULT — synthesized only when the `metering` CDK context flag is
 * "on" (deploy.sh --metering). When off, the base three-lane sample is
 * untouched (lean-core gate: docs/METERING.md).
 *
 * Data model (single table, docs/plans/metering-enforcement/02-DESIGN.md §4.3):
 *   POLICY#<scope> / POLICY        quota policies (DEFAULT, GROUP#g, USER#sub)
 *   USE#<sub>#<yyyy-mm> / COUNTER  per-user window counters (used + estimates)
 *   GROUP#<g>#<yyyy-mm> / COUNTER  async group rollups (ceilings, not chargeback)
 *   RPM#<sub>#<minute> / RPM       per-minute rate buckets (TTL)
 *   EST#<key> / EST                open admission estimates (sweeper-resolved)
 *   LEDGER#<yyyy-mm-dd> / ts#key   append-only usage ledger (TTL ~15 months)
 *   IDEM#<key>[#in#out] / IDEM     one per settled usage event that is not a message sum (its ledger row's TTL)
 *   DEBITED#<digest> / DEBITED     tokens charged so far for one message's summed usage (its last ledger row's TTL)
 *   AUDIT#<yyyy-mm-dd> / ts#actor  admin-action audit records
 */
export class MeteringStack extends cdk.Stack {
  public readonly table: dynamodb.Table;
  public readonly bus: events.EventBus;
  public readonly alertsTopic: sns.Topic;
  /** Interceptor alias consumed by the gateway stack when metering is on (Phase 2). */
  public meteringInterceptorAlias?: lambda.Alias;

  constructor(scope: Construct, id: string, props: MeteringStackProps) {
    super(scope, id, props);

    const envPrefix = props.environmentPrefix ? `${props.environmentPrefix}-` : '';

    // ── Shared pricing package (metering/pricing/*.py) ─────────────────────
    // Staged into every pricing consumer at synth (single-source design D6):
    // one resolver for the settle path, the admission estimate, and the admin
    // surface, so they can never disagree. Rates live ONLY in the DynamoDB
    // catalog — no price snapshot ships inside any deployment artifact
    // (Requirement 8.2). Unpriced models debit tokens at $0 and raise the
    // UnpricedModel alarm — never a silent guess (design M3/D4).
    const pricingSrcDir = path.join(__dirname, '..', '..', 'metering', 'pricing');
    // Each package is put together in a directory that is gone once CDK has
    // copied it into the output directory (lib/temporary-asset.ts): a
    // synthesis leaves no copy of it in the system's temporary directory.
    // `add` writes what one function needs beside its handler and the
    // pricing package.
    const stageWithPricing = (
      prefix: string, handlerDir: string, add?: (dir: string) => void,
    ): lambda.Code => new TemporaryDirectoryCode(prefix, (dir) => {
      fs.copyFileSync(path.join(handlerDir, 'index.py'), path.join(dir, 'index.py'));
      fs.mkdirSync(path.join(dir, 'pricing'));
      for (const f of fs.readdirSync(pricingSrcDir).filter((n) => n.endsWith('.py'))) {
        fs.copyFileSync(path.join(pricingSrcDir, f), path.join(dir, 'pricing', f));
      }
      add?.(dir);
    });

    // ── The single metering table ──────────────────────────────────────────
    this.table = new dynamodb.Table(this, 'MeteringTable', {
      tableName: `${envPrefix}open-webui-metering`,
      partitionKey: { name: 'pk', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'ttl',
      stream: dynamodb.StreamViewType.NEW_IMAGE,
      // The table is the ledger, the quota policies, the audit trail and the
      // price overrides: it outlives the stack. Deleting the stack, or an
      // update that would replace the table, leaves it in the account with
      // its data and its point-in-time recovery, and the table refuses a
      // delete call until its deletion protection is turned off. That holds
      // for the rollback of a failed first creation too: the empty table
      // stays, and is deleted by hand before the retry. A stack created
      // later under the same table name does not adopt the table: see
      // docs/METERING.md, "The table outlives the stack".
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      deletionProtection: true,
      // A restore can reach back 35 days, the longest window the service
      // keeps.
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 35 },
    });
    // Sweeper lookup: OPEN estimates older than the max stream duration.
    // (Also serves the console's policy list via state=POLICY rows — D4.)
    this.table.addGlobalSecondaryIndex({
      indexName: 'estimates',
      partitionKey: { name: 'state', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'created_at', type: dynamodb.AttributeType.NUMBER },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    // Console read paths (docs/plans/metering-admin-console/01-DECISIONS.md D4):
    // by-window = spend-ordered USER/GROUP counters for one window (top
    // spenders, near-limit) — writers stamp `w` at settle/sweep/rollup/reset.
    this.table.addGlobalSecondaryIndex({
      indexName: 'by-window',
      partitionKey: { name: 'w', type: dynamodb.AttributeType.STRING },
      sortKey: { name: 'used_usd', type: dynamodb.AttributeType.NUMBER },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    // by-sub = one user's ledger history, newest first (ledger sk = <epoch>#<key>).
    // NOTE (upgrades): DynamoDB permits ONE GSI add per stack update. Fresh
    // deploys create both console GSIs at once; upgrading a pre-console
    // metering deployment needs two passes — deploy once with
    // -c meteringGsiPhase=1 (adds by-window), then once without (adds by-sub).
    if (this.node.tryGetContext('meteringGsiPhase') !== '1') {
      this.table.addGlobalSecondaryIndex({
        indexName: 'by-sub',
        partitionKey: { name: 'sub', type: dynamodb.AttributeType.STRING },
        sortKey: { name: 'sk', type: dynamodb.AttributeType.STRING },
        projectionType: dynamodb.ProjectionType.ALL,
      });
    }

    // ── Metering bus + alerts topic ────────────────────────────────────────
    this.bus = new events.EventBus(this, 'MeteringBus', {
      eventBusName: `${envPrefix}open-webui-metering`,
    });
    this.alertsTopic = new sns.Topic(this, 'MeteringAlerts', {
      topicName: `${envPrefix}open-webui-metering-alerts`,
    });

    const metricsPolicy = new iam.PolicyStatement({
      actions: ['cloudwatch:PutMetricData'],
      resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': 'Metering' } },
    });

    // ── Debit Lambda: settle usage events (transactional, idempotent) ─────
    const debitDlq = new sqs.Queue(this, 'DebitDlq', {
      queueName: `${envPrefix}open-webui-metering-debit-dlq`,
      retentionPeriod: cdk.Duration.days(14),
      // Written out, so that the template says the queue's messages are
      // encrypted at rest with the key Amazon SQS manages.
      encryption: sqs.QueueEncryption.SQS_MANAGED,
    });
    const debitFn = new lambda.Function(this, 'DebitFn', {
      functionName: `${envPrefix}open-webui-metering-debit`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      code: stageWithPricing(
        'metering-debit-', path.join(__dirname, '..', '..', 'metering', 'debit')),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      environment: {
        TABLE: this.table.tableName,
        SNS_TOPIC: this.alertsTopic.topicArn,
        GROUP_ORDER: JSON.stringify(
          JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', 'config', 'metering-groups.json'), 'utf-8')).groups ?? [],
        ),
        HARD_DEFAULT_USD: '5',
        SOFT_DEFAULT_USD: '4',
      },
      logRetention: logs.RetentionDays.ONE_MONTH,
      deadLetterQueue: debitDlq,
    });
    // Debit writes ledger/IDEM/EST/counters + reads estimates — table-scoped only.
    this.table.grantReadWriteData(debitFn);
    this.alertsTopic.grantPublish(debitFn);
    debitFn.addToRolePolicy(metricsPolicy);

    new events.Rule(this, 'UsageRule', {
      eventBus: this.bus,
      description: 'Usage events from the seeded metering filter (the interceptor writes estimates to DynamoDB directly)',
      eventPattern: { source: ['openwebui.metering'], detailType: ['usage'] },
      targets: [
        new targets.LambdaFunction(debitFn, {
          deadLetterQueue: debitDlq,
          retryAttempts: 2,
        }),
      ],
    });

    // ── Sweeper: resolve orphaned admission estimates (refund by default) ──
    const sweeperFn = new lambda.Function(this, 'SweeperFn', {
      functionName: `${envPrefix}open-webui-metering-sweeper`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'metering', 'sweeper')),
      timeout: cdk.Duration.minutes(2),
      memorySize: 256,
      environment: {
        TABLE: this.table.tableName,
        MAX_STREAM_SECONDS: '900',
        SWEEPER_MODE: 'refund', // strict deployments: 'settle' (docs/METERING.md)
      },
      logRetention: logs.RetentionDays.ONE_MONTH,
    });
    this.table.grantReadWriteData(sweeperFn);
    sweeperFn.addToRolePolicy(metricsPolicy);
    // The schedule invokes asynchronously, and Lambda would run a failed
    // asynchronous invocation twice more (about 1 and 3 minutes later): one
    // failed scheduled run would be three runs and up to three Errors. The
    // schedule is the retry: the next run is 5 minutes later and reads the
    // same estimates. With 0, a failed scheduled run is one run and one Error,
    // which is what the alarm below counts.
    sweeperFn.configureAsyncInvoke({ retryAttempts: 0 });
    new events.Rule(this, 'SweeperSchedule', {
      schedule: events.Schedule.rate(cdk.Duration.minutes(5)),
      targets: [new targets.LambdaFunction(sweeperFn)],
    });
    // A run fails when it met an estimate it could not close (it has closed
    // the others first), when the table or the role refused it, or when it
    // ran out of time. One failed run is not news: the next one starts over.
    // Three 5-minute periods in a row with an error are 15 minutes in which
    // estimates the sweeper should have closed may still be on users' counters.
    // A period with no run at all has no datapoint and does not breach.
    const sweeperErrorsAlarm = new cloudwatch.Alarm(this, 'SweeperErrorsAlarm', {
      alarmName: `${envPrefix}open-webui-metering-sweeper-errors`,
      alarmDescription:
        'The metering sweeper failed in each of 3 consecutive 5-minute periods: an estimate it cannot close '
        + '(its key and the reasons are in the function\'s log), the table or the role refusing its reads or '
        + 'writes, or runs cut off by the timeout. '
        + 'docs/METERING.md, "Orphaned estimates and direct callers".',
      metric: sweeperFn.metricErrors({ statistic: 'Sum', period: cdk.Duration.minutes(5) }),
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      threshold: 1,
      evaluationPeriods: 3,
      datapointsToAlarm: 3,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    sweeperErrorsAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // ── Rollup: group counters from the table stream (outside the settle tx) ─
    const rollupFn = new lambda.Function(this, 'RollupFn', {
      functionName: `${envPrefix}open-webui-metering-rollup`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'metering', 'rollup')),
      timeout: cdk.Duration.minutes(1),
      memorySize: 256,
      environment: { TABLE: this.table.tableName },
      logRetention: logs.RetentionDays.ONE_MONTH,
    });
    this.table.grantWriteData(rollupFn);
    rollupFn.addEventSource(
      new DynamoEventSource(this.table, {
        startingPosition: lambda.StartingPosition.LATEST,
        batchSize: 100,
        maxBatchingWindow: cdk.Duration.seconds(10),
        retryAttempts: 3,
        bisectBatchOnError: true,
        // The handler returns the first record whose write failed; Lambda
        // retries from that record, so the ones before it are not added again.
        reportBatchItemFailures: true,
        filters: [
          lambda.FilterCriteria.filter({
            eventName: lambda.FilterRule.isEqual('INSERT'),
            dynamodb: { NewImage: { pk: { S: lambda.FilterRule.beginsWith('LEDGER#') } } },
          }),
        ],
      }),
    );

    // ── Ops alarms (Phase 1 set; more land with the interceptor in Phase 2) ─
    const dlqAlarm = new cloudwatch.Alarm(this, 'DebitDlqAlarm', {
      alarmName: `${envPrefix}open-webui-metering-debit-dlq`,
      metric: debitDlq.metricApproximateNumberOfMessagesVisible({ period: cdk.Duration.minutes(5) }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    dlqAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    const unpricedAlarm = new cloudwatch.Alarm(this, 'UnpricedModelAlarm', {
      alarmName: `${envPrefix}open-webui-metering-unpriced-model`,
      metric: new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'UnpricedModel',
        statistic: 'Sum', period: cdk.Duration.minutes(15),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    unpricedAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // In ENFORCE the interceptor answers 503 or 500, and sends nothing to a
    // model, when metering itself is at fault (METERING_FAULT_REASONS). The
    // caller did nothing wrong and cannot fix it, so the operator is told.
    // An alarm cannot read a search expression, so each reason is a metric of
    // its own, summed. FILL makes a reason with no datapoint count as 0, a
    // reason that never reported included (measured: the expression then
    // reads 0, not "no data"), so the sum is 0 where nothing was refused and
    // in OBSERVE, which refuses nothing and publishes under Mode=OBSERVE.
    // Threshold, a default: 3 in one 15-minute period. One stray answer (a
    // key read that failed once, one request that met a defect) does not
    // notify. A missing setting or signing keys out of reach refuse every
    // inference request, so one person using chat reaches 3 in a period.
    // `store` is refused only after a user has spent a container's grace
    // (GRACE_REQUESTS in 5 minutes): below that the requests are forwarded
    // unmetered, DegradedChecks counts them and this alarm stays quiet.
    const faultRefusals = Object.fromEntries(METERING_FAULT_REASONS.map((reason, i) => [
      `r${i}`,
      new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'DenyDecisions',
        dimensionsMap: { Mode: 'ENFORCE', Reason: reason },
        statistic: 'Sum', period: cdk.Duration.minutes(15),
      }),
    ]));
    const faultRefusalAlarm = new cloudwatch.Alarm(this, 'FaultRefusalAlarm', {
      alarmName: `${envPrefix}open-webui-metering-fault-refusals`,
      alarmDescription:
        'ENFORCE refused inference requests with 503 or 500 because metering itself is at fault '
        + `(Reason ${METERING_FAULT_REASONS.join(', ')}). The reason is on the Metering/DenyDecisions `
        + 'metric and in the interceptor\'s log; docs/METERING.md, "A request that cannot be metered".',
      metric: new cloudwatch.MathExpression({
        expression: Object.keys(faultRefusals).map((id) => `FILL(${id}, 0)`).join(' + '),
        label: 'ENFORCE refusals for metering\'s own fault',
        period: cdk.Duration.minutes(15),
        usingMetrics: faultRefusals,
      }),
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      threshold: 3,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    faultRefusalAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // ── Canaries: prove BOTH failure directions hourly (design §4.2/§4.8) ──
    // Block canary: over-quota synthetic user must get 429. Capture canary:
    // a usage event must settle. Served canary: a request the gateway admits
    // must be answered by a model, on each lane it is given. They
    // authenticate as real Cognito users so the whole JWT→interceptor→DDB
    // path is exercised; only the served canary's request goes on to Bedrock.
    const canaryPassword = new secretsmanager.Secret(this, 'CanaryPassword', {
      secretName: `open-webui/${envPrefix}metering-canary-password`,
      generateSecretString: { excludePunctuation: false, passwordLength: CANARY_PASSWORD_LENGTH },
    });
    const gatewayUrlParam = new ssm.StringParameter(this, 'GatewayUrlParam', {
      parameterName: `/${envPrefix || 'default-'}open-webui/metering/gateway-inference-url`,
      stringValue: props.gatewayInferenceUrl,
    });
    const canaryEnvCommon = {
      TABLE: this.table.tableName,
      BUS: this.bus.eventBusName,
      USER_POOL_ID: props.userPool.userPoolId,
      CLIENT_ID: props.canaryClient.userPoolClientId,
      PASSWORD_SECRET_ARN: canaryPassword.secretArn,
      GATEWAY_URL_PARAM: gatewayUrlParam.parameterName,
      CANARY_GROUP: METERING_CANARY_GROUP,
    };
    const canaryMetric = (mode: CanaryMode, verdict: 'OK' | 'Failure') =>
      `${mode[0].toUpperCase()}${mode.slice(1)}Canary${verdict}`;
    const mkCanary = (mode: CanaryMode, environment: Record<string, string> = {}) => {
      const fn = new lambda.Function(this, `${mode}Canary`, {
        functionName: `${envPrefix}open-webui-metering-${mode}-canary`,
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: 'index.handler',
        code: lambda.Code.fromAsset(path.join(__dirname, '..', '..', 'metering', 'canary')),
        timeout: cdk.Duration.minutes(2),
        memorySize: 256,
        environment: {
          ...canaryEnvCommon, ...environment, MODE: mode, USERNAME: `metering-${mode}-canary@example.invalid`,
        },
        logRetention: logs.RetentionDays.ONE_MONTH,
      });
      this.table.grantReadWriteData(fn);
      this.bus.grantPutEventsTo(fn);
      canaryPassword.grantRead(fn);
      gatewayUrlParam.grantRead(fn);
      fn.addToRolePolicy(new iam.PolicyStatement({
        // AdminAddUserToGroup: the canary puts its own user in the canaries'
        // group, which the gateway's group check lets through
        // (lib/gateway-settings.ts). Cognito authorizes the action on the
        // pool, not on a group, so the statement names no group: this role
        // could put any user of the pool in any of its groups. It can already
        // set any user's password (AdminSetUserPassword).
        actions: ['cognito-idp:AdminGetUser', 'cognito-idp:AdminCreateUser',
                  'cognito-idp:AdminSetUserPassword', 'cognito-idp:AdminInitiateAuth',
                  'cognito-idp:AdminAddUserToGroup'],
        resources: [props.userPool.userPoolArn],
      }));
      fn.addToRolePolicy(metricsPolicy);
      if (mode === 'served') {
        // A run that fails is not tried again: each try is a model call on
        // every lane, and the next hour's run is the next reading.
        fn.configureAsyncInvoke({ retryAttempts: 0 });
      }
      new events.Rule(this, `${mode}CanarySchedule`, {
        schedule: events.Schedule.rate(cdk.Duration.hours(1)),
        targets: [new targets.LambdaFunction(fn)],
      });
      const alarm = new cloudwatch.Alarm(this, `${mode}CanaryAlarm`, {
        alarmName: `${envPrefix}open-webui-metering-${mode}-canary`,
        metric: new cloudwatch.Metric({
          namespace: 'Metering',
          metricName: canaryMetric(mode, 'Failure'),
          statistic: 'Sum',
          period: cdk.Duration.hours(1),
        }),
        threshold: 1,
        evaluationPeriods: 1,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      });
      alarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));
      // The alarm above reads only the failure metric and treats missing data
      // as healthy, so a canary that stops running (schedule gone, function
      // unable to start or to write its metric) would read healthy forever.
      // Every completed run reports exactly one of OK or Failure: no report
      // of either kind in two consecutive hours is the canary gone silent.
      // Two periods, not one, because a run that starts at the end of an hour
      // reports in the next one. FILL turns "one of the two metrics has no
      // datapoint" into 0; when neither has ever reported the expression has
      // no data at all, which also counts as breaching. A new deployment is
      // therefore in ALARM here until its first canary runs have reported.
      const reportCount = (metricName: string) => new cloudwatch.Metric({
        namespace: 'Metering', metricName,
        statistic: 'SampleCount', period: cdk.Duration.hours(1),
      });
      const silentAlarm = new cloudwatch.Alarm(this, `${mode}CanarySilentAlarm`, {
        alarmName: `${envPrefix}open-webui-metering-${mode}-canary-silent`,
        alarmDescription: `The ${mode} canary reported neither OK nor Failure in 2 hourly periods — it is not running, or fails before it can write its metric.`,
        metric: new cloudwatch.MathExpression({
          expression: 'FILL(ok, 0) + FILL(failure, 0)',
          label: `${mode} canary reports`,
          period: cdk.Duration.hours(1),
          usingMetrics: {
            ok: reportCount(canaryMetric(mode, 'OK')),
            failure: reportCount(canaryMetric(mode, 'Failure')),
          },
        }),
        comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
        threshold: 1,
        evaluationPeriods: 2,
        datapointsToAlarm: 2,
        treatMissingData: cloudwatch.TreatMissingData.BREACHING,
      });
      silentAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));
      return fn;
    };
    mkCanary('block');
    mkCanary('capture');
    // The served canary is the same function with a third mode, its own
    // user, role, schedule and pair of alarms. Its lanes are a setting: a
    // lane whose model the account cannot call reports Failure every hour.
    mkCanary('served', { SERVED_LANES: JSON.stringify(props.servedCanaryLanes) });

    // ── Reconciler: nightly ledger-vs-invoice drift (design M3) ────────────
    const reconcilerFn = new lambda.Function(this, 'ReconcilerFn', {
      functionName: `${envPrefix}open-webui-metering-reconciler`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      // With the pricing package: the reconciler joins a ledger model id to
      // the bill's model name through pricing/identity.py.
      code: stageWithPricing(
        'metering-reconciler-', path.join(__dirname, '..', '..', 'metering', 'reconciler')),
      timeout: cdk.Duration.minutes(5),
      memorySize: 512,
      environment: {
        TABLE: this.table.tableName,
        FLOOR_TOKENS: '100000',
        // The Region whose usage the comparison reads: the one the gateway calls.
        MANTLE_REGION: cdk.Aws.REGION,
      },
      logRetention: logs.RetentionDays.ONE_MONTH,
    });
    this.table.grantReadData(reconcilerFn);
    reconcilerFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['ce:GetCostAndUsage'],
      resources: ['*'],
    }));
    reconcilerFn.addToRolePolicy(metricsPolicy);
    new events.Rule(this, 'ReconcilerSchedule', {
      schedule: events.Schedule.cron({ minute: '0', hour: '6' }),
      targets: [new targets.LambdaFunction(reconcilerFn)],
    });
    const driftAlarm = new cloudwatch.Alarm(this, 'DriftAlarm', {
      alarmName: `${envPrefix}open-webui-metering-reconciliation-drift`,
      metric: new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'ReconciliationDriftPct',
        dimensionsMap: { Model: 'ALL' }, statistic: 'Maximum', period: cdk.Duration.days(1),
      }),
      threshold: 5,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    driftAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // ── Pricing refresher: the single automated price source ───────────────
    //    (.kiro/specs/metering-pricing-single-source/design.md). Reads the
    //    three Bedrock offer files for this region (public HTTPS, no auth) and
    //    bedrock:ListFoundationModels, writes model-id-keyed PRICING# rows and
    //    the _UNMATCHED review queue. Operator overrides (PRICING#/OVERRIDE)
    //    are written by the admin API, win at settle time, and are never
    //    touched by a refresh.
    // The coverage join reads the capability list the gateway serves by the
    // rule the interceptor itself follows (gateway/served_caps.py, contract
    // §8): the model refresher's row of this table where that refresher is
    // deployed and the row holds a valid list, otherwise the packaged
    // capability matrix. Stage the rule and the matrix beside the handler so
    // both resolve in the Lambda task root.
    const pricingRefresherCode = stageWithPricing(
      'metering-pricing-refresher-', path.join(__dirname, '..', '..', 'metering', 'pricing-refresher'),
      (dir) => {
        fs.copyFileSync(
          path.join(__dirname, '..', '..', 'config', 'model-capabilities.json'),
          path.join(dir, 'model-capabilities.json'),
        );
        fs.copyFileSync(
          path.join(__dirname, '..', '..', 'gateway', 'served_caps.py'),
          path.join(dir, 'served_caps.py'),
        );
      },
    );
    // The same context flag, and so the same value, as the interceptor's
    // MODEL_CAPS_ROW in the gateway stack (infra/test/model-caps-row.test.ts).
    const modelRefreshEnabled =
      this.node.tryGetContext('enableModelRefresh') === true ||
      this.node.tryGetContext('enableModelRefresh') === 'true';
    const pricingRefresherFn = new lambda.Function(this, 'PricingRefresherFn', {
      functionName: `${envPrefix}open-webui-metering-pricing-refresher`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      code: pricingRefresherCode,
      timeout: cdk.Duration.minutes(5),
      memorySize: 512,
      environment: {
        TABLE: this.table.tableName,
        REGION: cdk.Aws.REGION,
        // Coverage join (D1/D2): the mantle catalog region, and whether the
        // served capability list is the model refresher's row of this table
        // ('on') or the packaged matrix alone ('off', no read of the row).
        // The row is read under the table grant below; the join needs nothing
        // of the interceptor function.
        MANTLE_REGION: cdk.Aws.REGION,
        MODEL_CAPS_ROW: modelRefreshEnabled ? 'on' : 'off',
      },
      logRetention: logs.RetentionDays.ONE_MONTH,
    });
    this.table.grantReadWriteData(pricingRefresherFn);
    pricingRefresherFn.addToRolePolicy(metricsPolicy);
    // Model-id join needs the control-plane listing — read-only, no inference
    // or mutation actions, no resource-level scoping exists for List* (Req 11.1).
    pricingRefresherFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock:ListFoundationModels'],
      resources: ['*'],
    }));
    // Coverage join (D1/D2): read the gateway's live bedrock-mantle catalog
    // (SigV4 GET). bedrock-mantle is its own IAM service prefix; the model
    // list is its ListModels action, authorized on the project the request
    // runs in (Service Authorization Reference, read 2026-12-11). The role
    // lists and does nothing else there: no inference, no project call.
    pricingRefresherFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['bedrock-mantle:ListModels'],
      resources: [`arn:${cdk.Aws.PARTITION}:bedrock-mantle:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:project/*`],
    }));
    // The admin API starts a refresh asynchronously (POST /pricing/refresh
    // answers 202), and the schedule below invokes the same way. Lambda would
    // run a failed asynchronous invocation twice more; a refresh is one run
    // per request, and a failed one is seen (PricingRefreshFailure, the alarm
    // below) and asked for again, or made by the next day's schedule.
    pricingRefresherFn.configureAsyncInvoke({ retryAttempts: 0 });
    // Daily refresh (published rates change infrequently; overrides are instant).
    new events.Rule(this, 'PricingRefreshSchedule', {
      schedule: events.Schedule.rate(cdk.Duration.hours(24)),
      targets: [new targets.LambdaFunction(pricingRefresherFn)],
    });
    const pricingRefreshAlarm = new cloudwatch.Alarm(this, 'PricingRefreshAlarm', {
      alarmName: `${envPrefix}open-webui-metering-pricing-refresh`,
      metric: new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'PricingRefreshFailure',
        statistic: 'Sum', period: cdk.Duration.hours(24),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    pricingRefreshAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));
    // Unresolved published rates are a work queue, not a page. D8 rewires this
    // alarm from the raw unmatched count to PricingUnmatchedActionable — only
    // AMBIGUOUS entries (the refresher found >1 candidate and refused to guess)
    // are actionable; historical no-match entries are counted but not alarmed.
    const pricingUnmatchedAlarm = new cloudwatch.Alarm(this, 'PricingUnmatchedAlarm', {
      alarmName: `${envPrefix}open-webui-metering-pricing-unmatched`,
      alarmDescription: 'Ambiguous Price List entries (>1 candidate model id, unresolved) — bind them on the console pricing page.',
      metric: new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'PricingUnmatchedActionable',
        statistic: 'Maximum', period: cdk.Duration.hours(24),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    pricingUnmatchedAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // Invokable-but-unpriced gateway models (D3): a model the gateway serves
    // (catalog-available) that the resolver cannot price. Proactive, named
    // condition — the refresher emits it every run so it clears when empty.
    const unpricedGatewayAlarm = new cloudwatch.Alarm(this, 'UnpricedGatewayModelsAlarm', {
      alarmName: `${envPrefix}open-webui-metering-unpriced-gateway-models`,
      alarmDescription: 'Gateway models that are invokable but have no resolvable price — add operator overrides or a lane-removal decision.',
      metric: new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'UnpricedGatewayModels',
        statistic: 'Maximum', period: cdk.Duration.hours(24),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    unpricedGatewayAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // Unclassified pricing dimensions (D5): a usage type the parser could not
    // classify and did not silently drop — surfaces as a loud unknown bucket.
    const unclassifiedAlarm = new cloudwatch.Alarm(this, 'PricingDimensionUnclassifiedAlarm', {
      alarmName: `${envPrefix}open-webui-metering-pricing-dimension-unclassified`,
      alarmDescription: 'Price List usage types the parser could not classify — review the unclassified bucket on the console.',
      metric: new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'PricingDimensionUnclassified',
        statistic: 'Maximum', period: cdk.Duration.hours(24),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    unclassifiedAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // Staleness guard for the three gauge alarms above (adversarial review
    // MAJOR-1): those use NOT_BREACHING so a refresher that silently STOPS
    // running (schedule removed, function broken before first metric) would
    // read healthy forever. The refresher emits PricingCoverageComputed=1 on
    // every successful coverage write; two consecutive empty daily periods —
    // BREACHING on missing data — means the coverage join is stale. Two
    // periods (not one) so daily-emission jitter at a period boundary cannot
    // flap the alarm.
    const coverageStaleAlarm = new cloudwatch.Alarm(this, 'PricingCoverageStaleAlarm', {
      alarmName: `${envPrefix}open-webui-metering-pricing-coverage-stale`,
      alarmDescription: 'No pricing coverage computation in 2 daily periods — the pricing refresher is not running or fails before the coverage join.',
      metric: new cloudwatch.Metric({
        namespace: 'Metering', metricName: 'PricingCoverageComputed',
        statistic: 'SampleCount', period: cdk.Duration.hours(24),
      }),
      comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
      threshold: 1,
      evaluationPeriods: 2,
      datapointsToAlarm: 2,
      treatMissingData: cloudwatch.TreatMissingData.BREACHING,
    });
    coverageStaleAlarm.addAlarmAction(new cwactions.SnsAction(this.alertsTopic));

    // ── Admin API: the operator control surface, outside Open WebUI ────────
    // Serves the CLI (scripts/set-quota.sh) AND the admin console (console/).
    const enforceMode = this.node.tryGetContext('meteringMode') === 'observe' ? 'OBSERVE' : 'ENFORCE';
    const adminFn = new lambda.Function(this, 'AdminFn', {
      functionName: `${envPrefix}open-webui-metering-admin`,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: 'index.handler',
      code: stageWithPricing(
        'metering-admin-', path.join(__dirname, '..', '..', 'metering', 'admin-api')),
      timeout: cdk.Duration.seconds(15),
      memorySize: 512,
      environment: {
        TABLE: this.table.tableName,
        USER_POOL_ID: props.userPool.userPoolId,
        ALERTS_TOPIC_ARN: this.alertsTopic.topicArn,
        ALARM_PREFIX: `${envPrefix}open-webui-metering`,
        ENFORCE_MODE: enforceMode,
        PRICING_REFRESHER_FN: pricingRefresherFn.functionName,
        HARD_DEFAULT_USD: '5',
        SOFT_DEFAULT_USD: '4',
      },
      logRetention: logs.RetentionDays.ONE_MONTH,
    });
    this.table.grantReadWriteData(adminFn);
    // Admin can start an on-demand pricing refresh from the console.
    pricingRefresherFn.grantInvoke(adminFn);
    // Console read surfaces beyond the table — all read-only, resource-scoped
    // where the service supports it (GetMetricData has no resource ARNs).
    adminFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['cognito-idp:AdminGetUser', 'cognito-idp:AdminListGroupsForUser', 'cognito-idp:ListUsers'],
      resources: [props.userPool.userPoolArn],
    }));
    adminFn.addToRolePolicy(new iam.PolicyStatement({
      // Both are read-only. GetMetricData has no resource-level scoping at
      // all; DescribeAlarms-by-prefix authorizes against alarm:* (the exact
      // names aren't known at authorization time), so alarm:* is the
      // tightest expressible resource — the Lambda still only asks for the
      // module's prefix.
      actions: ['cloudwatch:GetMetricData'],
      resources: ['*'],
    }));
    adminFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['cloudwatch:DescribeAlarms'],
      resources: [`arn:${cdk.Aws.PARTITION}:cloudwatch:${cdk.Aws.REGION}:${cdk.Aws.ACCOUNT_ID}:alarm:*`],
    }));
    adminFn.addToRolePolicy(new iam.PolicyStatement({
      actions: ['sns:ListSubscriptionsByTopic', 'sns:Subscribe', 'sns:Unsubscribe'],
      resources: [this.alertsTopic.topicArn],
    }));

    const httpApi = new apigwv2.HttpApi(this, 'AdminApi', {
      apiName: `${envPrefix}open-webui-metering-admin`,
      description: 'Metering operator API (quotas, usage, overrides) — Cognito-JWT-gated',
    });

    // Both stages of the API (`$default` for scripts, `api`
    // for the console) take the same request limit, as the default of their
    // routes, and write one line for each request to the same log group.
    // The line holds who asked (the token's subject), what and the answer;
    // no header, query string or body. The service that delivers the lines
    // keeps its own permission to write to the group, and for a group whose
    // name starts with /aws/vendedlogs/ that permission does not grow with
    // each group; this stack states none.
    const adminApiThrottle: apigwv2.ThrottleSettings = {
      rateLimit: props.adminApiRateLimit ?? ADMIN_API_SETTING_DEFAULTS.adminApiRateLimit,
      burstLimit: props.adminApiBurstLimit ?? ADMIN_API_SETTING_DEFAULTS.adminApiBurstLimit,
    };
    const adminApiAccessLog = new logs.LogGroup(this, 'AdminApiAccessLog', {
      logGroupName: `/aws/vendedlogs/apigateway/${envPrefix}open-webui-metering-admin`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const adminApiAccessLogSettings: apigwv2.CfnStage.AccessLogSettingsProperty = {
      destinationArn: adminApiAccessLog.logGroupArn,
      format: JSON.stringify({
        requestId: '$context.requestId',
        requestTime: '$context.requestTime',
        stage: '$context.stage',
        routeKey: '$context.routeKey',
        status: '$context.status',
        sourceIp: '$context.identity.sourceIp',
        subject: '$context.authorizer.claims.sub',
        authorizerError: '$context.authorizer.error',
        integrationError: '$context.integrationErrorMessage',
        responseLength: '$context.responseLength',
        responseLatency: '$context.responseLatency',
      }),
    };
    // The $default stage is the one the API makes for itself; its limit and
    // its log are set on that resource, which keeps its logical id.
    const defaultStage = httpApi.defaultStage!.node.defaultChild as apigwv2.CfnStage;
    defaultStage.defaultRouteSettings = {
      throttlingRateLimit: adminApiThrottle.rateLimit,
      throttlingBurstLimit: adminApiThrottle.burstLimit,
    };
    defaultStage.accessLogSettings = adminApiAccessLogSettings;

    // ── Admin console: static SPA + PKCE client + same-origin /api/* (D1/D2) ─
    const console_ = new MeteringConsole(this, 'Console', {
      userPool: props.userPool,
      userPoolDomainName: props.userPoolDomainName,
      httpApi,
      environmentPrefix: props.environmentPrefix,
      apiThrottle: adminApiThrottle,
      apiAccessLogSettings: adminApiAccessLogSettings,
    });

    const authorizer = new apigwv2Authorizers.HttpJwtAuthorizer(
      'CognitoJwt',
      `https://cognito-idp.${cdk.Aws.REGION}.amazonaws.com/${props.userPool.userPoolId}`,
      // Three app clients: OWUI (real admins hold its tokens), canary
      // (headless verification tooling that holds cognito-idp:AdminInitiateAuth
      // on the pool), and the console's PKCE client. Group membership — not
      // client choice — gates admin routes.
      {
        jwtAudience: [
          props.userPoolClient.userPoolClientId,
          props.canaryClient.userPoolClientId,
          console_.client.userPoolClientId,
        ],
      },
    );
    const integration = new apigwv2Integrations.HttpLambdaIntegration('AdminIntegration', adminFn);
    for (const [routePath, methods] of [
      ['/policy/{scope}', [apigwv2.HttpMethod.GET, apigwv2.HttpMethod.PUT, apigwv2.HttpMethod.DELETE]],
      ['/policies', [apigwv2.HttpMethod.GET]],
      ['/usage/{sub}', [apigwv2.HttpMethod.GET]],
      ['/usage/me', [apigwv2.HttpMethod.GET]],
      ['/user/me/ledger', [apigwv2.HttpMethod.GET]],
      ['/users', [apigwv2.HttpMethod.GET]],
      ['/users/search', [apigwv2.HttpMethod.GET]],
      ['/user/{sub}', [apigwv2.HttpMethod.GET]],
      ['/user/{sub}/ledger', [apigwv2.HttpMethod.GET]],
      ['/groups', [apigwv2.HttpMethod.GET]],
      ['/audit', [apigwv2.HttpMethod.GET]],
      ['/activity', [apigwv2.HttpMethod.GET]],
      ['/estimates', [apigwv2.HttpMethod.GET]],
      ['/metrics', [apigwv2.HttpMethod.GET]],
      ['/alarms', [apigwv2.HttpMethod.GET]],
      ['/alert-subscriptions', [apigwv2.HttpMethod.GET, apigwv2.HttpMethod.POST, apigwv2.HttpMethod.DELETE]],
      ['/config', [apigwv2.HttpMethod.GET]],
      ['/pricing', [apigwv2.HttpMethod.GET]],
      // the dedicated coverage read (contract §5). Missing in the first deploy:
      // the handler had the route but API Gateway did not — both live
      // validation rounds saw API-GW's own {"message":"Not Found"}.
      ['/pricing/coverage', [apigwv2.HttpMethod.GET]],
      ['/pricing/{model}', [apigwv2.HttpMethod.PUT, apigwv2.HttpMethod.DELETE]],
      ['/pricing/refresh', [apigwv2.HttpMethod.POST]],
      ['/pricing/alias', [apigwv2.HttpMethod.POST]],
      ['/pricing/alias/{name}', [apigwv2.HttpMethod.DELETE]],
      ['/override', [apigwv2.HttpMethod.POST]],
      ['/counter-reset', [apigwv2.HttpMethod.POST]],
    ] as const) {
      httpApi.addRoutes({ path: routePath, methods: [...methods], integration, authorizer });
    }

    // ── Ops dashboard ───────────────────────────────────────────────────────
    const m = (name: string, stat = 'Sum', dims?: Record<string, string>) =>
      new cloudwatch.Metric({ namespace: 'Metering', metricName: name, statistic: stat, period: cdk.Duration.minutes(15), dimensionsMap: dims });
    // DenyDecisions and DegradedChecks are published only with dimensions,
    // and CloudWatch gives such a metric to no query without them. A search
    // over the dimension names draws one line per combination of values that
    // has reported, so a `Reason` the interceptor gains later appears by
    // itself. Each line is labelled with its values: "ENFORCE quota".
    const byDimension = (name: string, dims: string[]) => new cloudwatch.MathExpression({
      expression: `SEARCH('{Metering,${dims.join(',')}} MetricName="${name}"', 'Sum', 900)`,
      label: dims.map((d) => `\${PROP('Dim.${d}')}`).join(' '),
      period: cdk.Duration.minutes(15),
      usingMetrics: {},
    });
    new cloudwatch.Dashboard(this, 'Dashboard', {
      dashboardName: `${envPrefix}open-webui-metering`,
      widgets: [[
        new cloudwatch.GraphWidget({ title: 'Spend (settled USD / 15 min)', left: [m('SettledUSD')], width: 8 }),
        new cloudwatch.GraphWidget({ title: 'Calls settled', left: [m('SettledCalls')], width: 8 }),
        new cloudwatch.GraphWidget({
          title: 'Refused (ENFORCE) or would have been (OBSERVE), by reason',
          left: [byDimension('DenyDecisions', ['Mode', 'Reason'])],
          width: 8,
        }),
      ], [
        new cloudwatch.GraphWidget({
          title: 'Degraded checks, by reason',
          left: [byDimension('DegradedChecks', ['Reason'])],
          width: 8,
        }),
        new cloudwatch.GraphWidget({ title: 'Sweeper (orphaned estimates)', left: [m('SweptEstimates'), m('SweptEstimateUSD')], width: 8 }),
        new cloudwatch.GraphWidget({ title: 'Canaries (failures)', left: [m('BlockCanaryFailure'), m('CaptureCanaryFailure'), m('ServedCanaryFailure')], width: 8 }),
      ], [
        new cloudwatch.GraphWidget({ title: 'Reconciliation drift % (ALL)', left: [m('ReconciliationDriftPct', 'Maximum', { Model: 'ALL' })], width: 8 }),
      ]],
    });

    // ── Outputs ────────────────────────────────────────────────────────────
    new cdk.CfnOutput(this, 'MeteringTableName', { value: this.table.tableName });
    new cdk.CfnOutput(this, 'MeteringBusName', { value: this.bus.eventBusName });
    new cdk.CfnOutput(this, 'MeteringAlertsTopicArn', { value: this.alertsTopic.topicArn });

    new cdk.CfnOutput(this, 'AdminApiUrl', { value: httpApi.apiEndpoint });
  }
}
