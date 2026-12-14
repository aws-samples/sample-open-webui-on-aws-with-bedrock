// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
import * as cdk from 'aws-cdk-lib';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as rds from 'aws-cdk-lib/aws-rds';
import * as elasticache from 'aws-cdk-lib/aws-elasticache';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subscriptions from 'aws-cdk-lib/aws-sns-subscriptions';
import { Construct } from 'constructs';
import { alarmNamePrefix, alarmTopicName } from './alarm-notification';
import { DATA_SETTING_DEFAULTS, REDIS_APPLICATION_USER, RedisAccessControl } from './data-settings';

export interface DataStackProps extends cdk.StackProps {
  vpc: ec2.Vpc;
  ecsSecurityGroup: ec2.SecurityGroup;
  auroraMinCapacity?: number;
  auroraMaxCapacity?: number;
  auroraDeletionProtection?: boolean;
  /** Context `auroraBackupRetentionDays` (lib/data-settings.ts): 1 to 35. Default 7. */
  auroraBackupRetentionDays?: number;
  /** Context `redisSnapshotRetentionDays`: 0 (no snapshot) to 35. Default 0. */
  redisSnapshotRetentionDays?: number;
  /**
   * Context `redisSnapshotNode`: the node the snapshot is taken from, for an
   * existing group that takes none yet. Default: not named.
   */
  redisSnapshotNode?: string;
  /** Context `redisFailover`: a second node and automatic failover. Default off. */
  redisFailover?: boolean;
  /** Context `redisAccessControl` (lib/data-settings.ts). Default off. */
  redisAccessControl?: RedisAccessControl;
  /** Context `redisPasswordSerial`: which generated password the Redis user has. Default 1. */
  redisPasswordSerial?: number;
  /** Environment name the alarms' and the topic's names start with ("dev", "prod"). */
  environmentPrefix?: string;
  /**
   * Context `alarmNotification`, when it is an e-mail address
   * (lib/alarm-notification.ts): this stack makes the topic every alarm of
   * the deployment notifies, with the address subscribed.
   */
  alarmEmail?: string;
}

export class DataStack extends cdk.Stack {
  public readonly auroraCluster: rds.DatabaseCluster;
  public readonly redisReplicationGroup: elasticache.CfnReplicationGroup;
  public readonly uploadBucket: s3.Bucket;
  public readonly dbSecurityGroup: ec2.SecurityGroup;
  public readonly redisSecurityGroup: ec2.SecurityGroup;
  public readonly redisEndpoint: string;
  /**
   * The password of the application's Redis user, when `redisAccessControl`
   * is not `off`: the task's REDIS_PASSWORD reads it from `optional` on.
   */
  public readonly redisPassword?: secretsmanager.ISecret;

  constructor(scope: Construct, id: string, props: DataStackProps) {
    super(scope, id, props);

    const { vpc, ecsSecurityGroup } = props;
    const auroraBackupRetentionDays = props.auroraBackupRetentionDays
      ?? DATA_SETTING_DEFAULTS.auroraBackupRetentionDays;
    const redisSnapshotRetentionDays = props.redisSnapshotRetentionDays
      ?? DATA_SETTING_DEFAULTS.redisSnapshotRetentionDays;
    const redisFailover = props.redisFailover ?? DATA_SETTING_DEFAULTS.redisFailover;
    const auroraMaxCapacity = props.auroraMaxCapacity ?? 8;
    const auroraMinCapacity = props.auroraMinCapacity ?? 0.5;
    const alarmPrefix = alarmNamePrefix(props.environmentPrefix);
    const redisAccessControl = props.redisAccessControl ?? DATA_SETTING_DEFAULTS.redisAccessControl;
    const redisPasswordSerial = props.redisPasswordSerial ?? DATA_SETTING_DEFAULTS.redisPasswordSerial;
    const envPrefix = props.environmentPrefix ? `${props.environmentPrefix}-` : '';

    // =====================
    // Aurora PostgreSQL Serverless v2
    // =====================

    this.dbSecurityGroup = new ec2.SecurityGroup(this, 'AuroraSecurityGroup', {
      vpc,
      description: 'Security group for Aurora PostgreSQL',
      allowAllOutbound: false,
    });

    // Allow ECS tasks to access Aurora
    this.dbSecurityGroup.addIngressRule(
      ecsSecurityGroup,
      ec2.Port.tcp(5432),
      'Allow ECS tasks to access Aurora PostgreSQL'
    );

    this.auroraCluster = new rds.DatabaseCluster(this, 'AuroraCluster', {
      // Pinned to an Aurora PostgreSQL **LTS** minor version on purpose. LTS
      // minors get a multi-year standard-support window (17.7: through
      // 2030-02-28), so a cloned sample will not be force-upgraded off an
      // unsupported minor mid-demo. Non-LTS minors age out in ~12-18 months —
      // this pin was previously 16.4, which had already passed end of standard
      // support. When bumping, prefer the current LTS minor and re-check the
      // release calendar rather than picking the newest available number:
      // https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/aurorapostgresql-release-calendar.html
      engine: rds.DatabaseClusterEngine.auroraPostgres({
        version: rds.AuroraPostgresEngineVersion.VER_17_7,
      }),
      vpc,
      vpcSubnets: {
        subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
      },
      securityGroups: [this.dbSecurityGroup],
      serverlessV2MinCapacity: auroraMinCapacity,
      serverlessV2MaxCapacity: auroraMaxCapacity,
      writer: rds.ClusterInstance.serverlessV2('Writer', {
        publiclyAccessible: false,
      }),
      readers: [
        rds.ClusterInstance.serverlessV2('Reader', {
          scaleWithWriter: true,
          publiclyAccessible: false,
        }),
      ],
      defaultDatabaseName: 'openwebui',
      storageEncrypted: true,
      // Automated backups: the window a point-in-time restore can reach.
      backup: { retention: cdk.Duration.days(auroraBackupRetentionDays) },
      deletionProtection: props.auroraDeletionProtection ?? true,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      // The generated admin password must be URL-safe: the compute stack
      // composes DATABASE_URL from these credentials as a plain connection
      // string, so exclude every character that would need URL-encoding.
      credentials: rds.Credentials.fromGeneratedSecret('postgres', {
        excludeCharacters: ' /:@?#"\\\'`%&=+<>[]{}|^~',
      }),
    });

    // =====================
    // ElastiCache Redis
    // =====================

    this.redisSecurityGroup = new ec2.SecurityGroup(this, 'RedisSecurityGroup', {
      vpc,
      description: 'Security group for ElastiCache Redis',
      allowAllOutbound: false,
    });

    // Allow ECS tasks to access Redis
    this.redisSecurityGroup.addIngressRule(
      ecsSecurityGroup,
      ec2.Port.tcp(6379),
      'Allow ECS tasks to access ElastiCache Redis'
    );

    const redisSubnetGroup = new elasticache.CfnSubnetGroup(
      this,
      'RedisSubnetGroup',
      {
        description: 'Subnet group for ElastiCache Redis',
        subnetIds: vpc.selectSubnets({
          subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
        }).subnetIds,
      }
    );

    this.redisReplicationGroup = new elasticache.CfnReplicationGroup(this, 'RedisReplicationGroup', {
      replicationGroupDescription: 'Open WebUI Redis',
      engine: 'redis',
      cacheNodeType: 'cache.t3.micro',
      // One node unless the deployment asks for failover: the second node,
      // in another Availability Zone, doubles what the cache costs.
      numCacheClusters: redisFailover ? 2 : 1,
      cacheSubnetGroupName: redisSubnetGroup.ref,
      securityGroupIds: [this.redisSecurityGroup.securityGroupId],
      transitEncryptionEnabled: true,
      atRestEncryptionEnabled: true,
      automaticFailoverEnabled: redisFailover,
      // Written out when off too: going back to one node says so.
      multiAzEnabled: redisFailover,
      // A daily snapshot, kept this many days; 0 takes none. Written out
      // even when 0, so that an update turns snapshots off.
      snapshotRetentionLimit: redisSnapshotRetentionDays,
      // The node the snapshot is taken from, only when the deployment names
      // it. A new group takes the days alone. A group that exists and takes
      // no snapshot is refused the days alone, and this stack cannot name
      // the node for it (lib/data-settings.ts).
      ...(props.redisSnapshotNode ? { snapshottingClusterId: props.redisSnapshotNode } : {}),
    });

    this.redisEndpoint = this.redisReplicationGroup.attrPrimaryEndPointAddress;

    // Access control (`redisAccessControl`, lib/data-settings.ts): a user
    // group on the replication group. Off, none of this exists and the
    // group is what it was.
    if (redisAccessControl !== 'off') {
      // User and user group ids are names of the account and Region, not of
      // this stack: they start with the environment, as the sample's other
      // names do. ElastiCache takes 40 characters.
      const redisId = (name: string): string => `${envPrefix}open-webui-${name}`;

      // One generated password for each serial: this one and, from 2 on,
      // the one before it. ElastiCache keeps two passwords on a user, so the
      // tasks that still hold the earlier one stay signed in until the
      // Compute stack has replaced them. Letters and digits only: ElastiCache
      // refuses , " / @ in a password, and the task writes it into a URL.
      const passwordOf = (serial: number): secretsmanager.Secret => {
        const secret = new secretsmanager.Secret(this, `RedisPassword${serial}`, {
          secretName: `open-webui/${envPrefix}redis-password-${serial}`,
          description: `Password ${serial} of the Redis user of Open WebUI (generated)`,
          generateSecretString: { passwordLength: 32, excludePunctuation: true, includeSpace: false },
        });
        // Exported whether or not the Compute stack reads it yet: Data is
        // the same template at `attached` and at `optional`, and the earlier
        // serial's export stays while tasks that import it may still run.
        this.exportValue(secret.secretArn);
        return secret;
      };
      const earlier = redisPasswordSerial > 1 ? [passwordOf(redisPasswordSerial - 1)] : [];
      const current = passwordOf(redisPasswordSerial);
      this.redisPassword = current;

      // The application's user: every key, every channel (Socket.IO shares
      // its rooms over pub/sub), every command. Its passwords reach the
      // user as dynamic references, which CloudFormation resolves when it
      // makes the call: no value is in the template.
      const applicationUser = new elasticache.CfnUser(this, 'RedisApplicationUser', {
        engine: 'redis',
        userId: redisId('app'),
        userName: REDIS_APPLICATION_USER,
        accessString: 'on ~* &* +@all',
        passwords: [...earlier, current].map((secret) => secret.secretValue.unsafeUnwrap()),
      });

      // A user group for Redis OSS must hold a user named `default`, the
      // one a client is when it sends no user name. Until `required` that
      // is ElastiCache's own: no password, every command, so the tasks
      // that send none still work. At `required` a user of the same name
      // that is switched off takes its place, and a client with no password
      // is refused.
      const defaultUserId = redisAccessControl === 'required'
        ? new elasticache.CfnUser(this, 'RedisClosedDefaultUser', {
          engine: 'redis',
          userId: redisId('default'),
          userName: 'default',
          accessString: 'off -@all',
          noPasswordRequired: true,
        }).ref
        : 'default';

      const userGroup = new elasticache.CfnUserGroup(this, 'RedisUserGroup', {
        engine: 'redis',
        userGroupId: redisId('redis'),
        userIds: [defaultUserId, applicationUser.ref],
      });
      this.redisReplicationGroup.userGroupIds = [userGroup.ref];
    }

    // =====================
    // Alarms: the database and the cache
    // =====================
    //
    // What an operator of the default deployment needs to be told, and no
    // more: the database cannot grow further, the database is running out of
    // connections, the cache is running out of memory, the cache is out of
    // CPU. Each threshold is a default; the reasoning is beside it.
    //
    // Missing data does not breach, in all of them: a database that is
    // paused or a stack that is still being created publishes nothing, and
    // that is not a fault. No alarm here has an action of its own: the
    // deployment's notification target, when there is one, is added to every
    // alarm at once (lib/alarm-notification.ts).
    const fiveMinutes = cdk.Duration.minutes(5);

    // Aurora Serverless v2 publishes ACUUtilization: current capacity as a
    // percentage of the cluster's maximum. At 90 % for 15 minutes the
    // cluster has nowhere left to scale to, for whatever reason (CPU,
    // memory, connections), and the next step is the operator's: a higher
    // maximum or less load. A burst that scales up and back within the
    // window does not notify. Idle, a cluster of 0.5 to 8 ACU reads about
    // 6 %. If the minimum is ever set equal to the maximum this reads 100 %
    // always: watch CPUUtilization instead.
    new cloudwatch.Alarm(this, 'DatabaseCapacityAlarm', {
      alarmName: `${alarmPrefix}-database-capacity`,
      alarmDescription:
        `The Aurora cluster has run at 90 percent or more of its maximum capacity (${auroraMaxCapacity} ACU) `
        + 'for 15 minutes: it cannot scale further. Raise the maximum capacity or reduce the load.',
      metric: this.auroraCluster.metricACUUtilization({ statistic: 'Average', period: fiveMinutes }),
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      threshold: 90,
      evaluationPeriods: 3,
      datapointsToAlarm: 3,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // Connections fail in a way capacity does not show: the application
    // holds a pool for each task, and when the pools together reach
    // max_connections every new session is refused while CPU and memory look
    // fine. Aurora derives max_connections from the memory of the MAXIMUM
    // capacity (LEAST(DBInstanceClassMemory/9531392, 5000)), about 200 for
    // each ACU, and holds it at 2,000 when the minimum is under 1 ACU. The
    // threshold is 80 % of that estimate, which is about three quarters of
    // the real limit (8 ACU: 1,280 of about 1,670). Read on the writer, the
    // instance the application connects to; the highest value in each of
    // three 5-minute periods, so a moment's peak does not notify.
    const maxConnectionsEstimate = Math.min(auroraMaxCapacity * 200, auroraMinCapacity < 1 ? 2000 : 5000);
    const connectionsThreshold = Math.floor(maxConnectionsEstimate * 0.8);
    new cloudwatch.Alarm(this, 'DatabaseConnectionsAlarm', {
      alarmName: `${alarmPrefix}-database-connections`,
      alarmDescription:
        `The Aurora writer has had ${connectionsThreshold} or more connections for 15 minutes, about three quarters of `
        + 'what it accepts at this maximum capacity. Past the limit new sessions are refused. '
        + 'Look for tasks that hold connections, or raise the maximum capacity (and restart the writer).',
      metric: new cloudwatch.Metric({
        namespace: 'AWS/RDS',
        metricName: 'DatabaseConnections',
        dimensionsMap: { DBClusterIdentifier: this.auroraCluster.clusterIdentifier, Role: 'WRITER' },
        statistic: 'Maximum',
        period: fiveMinutes,
      }),
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      threshold: connectionsThreshold,
      evaluationPeriods: 3,
      datapointsToAlarm: 3,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // The cache: one pair of alarms for each node (one node, or two with
    // redisFailover). A replication group with cluster mode off names its
    // nodes <group>-001, <group>-002.
    for (let node = 1; node <= (redisFailover ? 2 : 1); node += 1) {
      const suffix = redisFailover ? `-node-${node}` : '';
      const cacheClusterId = `${this.redisReplicationGroup.ref}-00${node}`;
      const cacheMetric = (metricName: string) => new cloudwatch.Metric({
        namespace: 'AWS/ElastiCache',
        metricName,
        dimensionsMap: { CacheClusterId: cacheClusterId },
        statistic: 'Average',
        period: fiveMinutes,
      });

      // Memory, not evictions: Redis here holds what the tasks share
      // (sessions, WebSocket state), and with the default policy only keys
      // that expire can be evicted. A full node whose keys do not expire
      // refuses writes and evicts nothing, so an evictions alarm would stay
      // silent. DatabaseMemoryUsagePercentage is used memory over the
      // node's limit; 80 % for 15 minutes leaves room to act (a larger
      // node type) before writes fail.
      new cloudwatch.Alarm(this, `CacheMemoryAlarm${node}`, {
        alarmName: `${alarmPrefix}-cache-memory${suffix}`,
        alarmDescription:
          'The Redis node has used 80 percent or more of its memory for 15 minutes. '
          + 'A full node evicts keys or refuses writes: move to a larger node type.',
        metric: cacheMetric('DatabaseMemoryUsagePercentage'),
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        threshold: 80,
        evaluationPeriods: 3,
        datapointsToAlarm: 3,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      });

      // CPU of the host, not EngineCPUUtilization: for a node of two vCPUs
      // or fewer, as cache.t3.micro is, the ElastiCache guide says to watch
      // CPUUtilization, and to set the threshold at 90 % of ONE core because
      // Redis runs its commands on one thread: 90 / 2 = 45 %. Fifteen
      // minutes, so that a daily snapshot's copy, where one is taken, does
      // not notify. A node
      // type with more vCPUs wants EngineCPUUtilization at 90 instead.
      new cloudwatch.Alarm(this, `CacheCpuAlarm${node}`, {
        alarmName: `${alarmPrefix}-cache-cpu${suffix}`,
        alarmDescription:
          'The Redis node has used 45 percent or more of its CPU for 15 minutes: 90 percent of the one core '
          + 'Redis runs commands on, of the two a cache.t3.micro has. Move to a larger node type.',
        metric: cacheMetric('CPUUtilization'),
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        threshold: 45,
        evaluationPeriods: 3,
        datapointsToAlarm: 3,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      });
    }

    // The topic for `alarmNotification=<e-mail address>`. No topic policy
    // and no key: an alarm of the same account publishes to a topic under
    // the policy Amazon SNS gives it by default. The address gets a
    // confirmation message and receives nothing until it is accepted.
    if (props.alarmEmail) {
      const alarmTopic = new sns.Topic(this, 'AlarmNotifications', {
        topicName: alarmTopicName(props.environmentPrefix),
        displayName: `${props.environmentPrefix ? `${props.environmentPrefix}-` : ''}open-webui alarms`,
      });
      alarmTopic.addSubscription(new subscriptions.EmailSubscription(props.alarmEmail));
      new cdk.CfnOutput(this, 'AlarmTopicArn', {
        value: alarmTopic.topicArn,
        description: 'Topic every alarm of the deployment notifies',
      });
    }

    // =====================
    // S3 Bucket for file uploads
    // =====================

    this.uploadBucket = new s3.Bucket(this, 'UploadBucket', {
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      // A bucket policy that refuses every request not made over TLS. A
      // bucket has one policy and this stack creates it: CloudFormation
      // refuses to create it on a bucket that already has one, the update
      // rolls back and that policy stays. The policy is not retained as the
      // bucket is: one left on the bucket by an update that rolled back would
      // refuse every later deploy the same way.
      enforceSSL: true,
      removalPolicy: cdk.RemovalPolicy.RETAIN,
      versioned: true,
      lifecycleRules: [
        {
          id: 'CleanupOldVersions',
          noncurrentVersionExpiration: cdk.Duration.days(35),
        },
        {
          id: 'TransitionToIA',
          transitions: [
            {
              storageClass: s3.StorageClass.INFREQUENT_ACCESS,
              transitionAfter: cdk.Duration.days(90),
            },
          ],
        },
      ],
    });

    // =====================
    // Outputs
    // =====================

    new cdk.CfnOutput(this, 'AuroraClusterEndpoint', {
      value: this.auroraCluster.clusterEndpoint.hostname,
      description: 'Aurora PostgreSQL cluster endpoint',
    });

    new cdk.CfnOutput(this, 'RedisEndpoint', {
      value: this.redisEndpoint,
      description: 'ElastiCache Redis endpoint',
    });

    new cdk.CfnOutput(this, 'S3BucketName', {
      value: this.uploadBucket.bucketName,
      description: 'S3 bucket for file uploads',
    });
  }
}
