<!--
Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
SPDX-License-Identifier: MIT-0
-->

# Cost planning

[Documentation home](README.md) · [Deployment guide](AWS_DEPLOYMENT_GUIDE.md) ·
[Metering guide](METERING.md)

This sample has two cost shapes: a baseline AWS application platform and
usage-variable model inference. The optional metering module adds a smaller
control plane. This guide intentionally embeds **no current service prices,
model token rates, monthly totals, or user-count forecasts**; those values vary
by region, model, routing mode, workload, and date. The one exception is
dated and names its Region: what a NAT gateway and an interface endpoint cost
by the hour, beside the setting that changes their number
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#network-nat-gateways-and-vpc-endpoints)).

Use the [AWS Pricing Calculator](https://calculator.aws/) and current official
service pricing pages for a deployment estimate. After deployment, use billing
data and the metering ledger as operational evidence rather than treating a
forecast as an invoice.

## Cost drivers in the base deployment

| Area | Resources created by this sample | Primary drivers to enter in a calculator |
|---|---|---|
| Container compute | ECS service on Fargate; one task by default, autoscaling up to ten outside the dev preset | Average task count, configured vCPU/memory, hours, architecture, data transfer |
| Relational/vector data | Aurora PostgreSQL Serverless v2 writer and reader with pgvector | Minimum/average/peak ACUs, storage, I/O mode, backups, data transfer |
| Shared application state | One ElastiCache Redis node (two with `redisFailover=on`); a daily snapshot only where `redisSnapshotRetentionDays` is set (none by default) | Node class, node count, hours, backup and transfer requirements |
| Network | Two-AZ VPC; two NAT gateways, or one with `natGateways=1`; internal ALB; four interface endpoints in both zones (Amazon ECR API and registry, CloudWatch Logs, Secrets Manager) and the Amazon S3 gateway endpoint, which has no charge ([deployment guide](AWS_DEPLOYMENT_GUIDE.md#network-nat-gateways-and-vpc-endpoints)) | NAT gateway hours for each gateway and processed GB, endpoint-hours for each endpoint and zone and processed GB, ALB hours/LCUs, internet and regional transfer |
| Edge delivery | CloudFront distribution with caching disabled for the application behavior; its access log in S3, kept 90 days | Requests and data transfer; this sample does not claim static-cache savings. Log storage grows with requests |
| Web ACL (optional, off by default) | With `--waf`: one AWS WAF web ACL with three rules on the application's distribution | A fixed monthly charge for the web ACL and each rule, plus a charge per million requests ([deployment guide](AWS_DEPLOYMENT_GUIDE.md#web-acl-aws-waf)) |
| Identity | Cognito user pool and Managed Login | Monthly active users and any federation/MFA features you add |
| Storage and secrets | S3 uploads, Secrets Manager secrets, CloudWatch logs, CloudWatch alarms (six without metering, eight with `redisFailover=on`; the metering module and its gateway add their own) | Stored GB, requests, retention, retrieval, log ingestion, alarm count |
| Gateway integration | AgentCore gateway plus the interceptor Lambda | Gateway/request pricing, Lambda requests/duration, logs |
| Model inference | Bedrock-compatible models reached through `bedrock-mantle` | Input, output, cache, tier, context, and routing dimensions for each selected model |

The repository builds and stores no application image in ECR. Fargate pulls the
selected official Open WebUI image from GHCR through a NAT gateway at each
task start, so the image's size times the task starts belongs in the NAT
gateway's processed GB. The two Amazon ECR endpoints are billed by the hour
whether or not anything is pulled through them; their one user in the sample
is the GuardDuty security agent's image.

## Variable model cost

For each model and pricing dimension, use the current published units. A simple
standard-token forecast is:

```text
monthly model cost =
  (input tokens  ÷ published unit) × current input rate
+ (output tokens ÷ published unit) × current output rate
+ applicable cache, tier, long-context, or routing charges
```

Do not collapse input and output into a blended rate unless you preserve the
assumed ratio and run sensitivity ranges. Conversation history, retrieval
context, tools, images, reasoning, retries, and response length can materially
change that ratio.

Useful starting points:

- [Amazon Bedrock pricing](https://aws.amazon.com/bedrock/pricing/)
- [AWS Fargate pricing](https://aws.amazon.com/fargate/pricing/)
- [Amazon Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/)
- [Amazon ElastiCache pricing](https://aws.amazon.com/elasticache/pricing/)
- [Amazon VPC pricing](https://aws.amazon.com/vpc/pricing/)
- [Amazon CloudFront pricing](https://aws.amazon.com/cloudfront/pricing/)
- [Amazon Cognito pricing](https://aws.amazon.com/cognito/pricing/)

Verify that a model is actually available through the deployment's Mantle
catalog and intended lane before using it in a forecast. The checked-in
capability matrix is a snapshot, not a current catalog promise.

## Optional served check cost

`servedCheck=on` ([the served check](AWS_DEPLOYMENT_GUIDE.md#the-served-check))
adds an hourly Lambda function that calls a model: one request an hour on
each of its lanes with 1 to 16 output tokens (2 an hour with the default
lanes, 3 with all three), one secret, two custom metrics and two alarms. As
with the metering module's served canary below, the metrics, the alarms and
the secret cost more than the calls.

## Optional metering-module cost

`./deploy.sh --metering` adds or activates:

- a DynamoDB on-demand table with streams and global secondary indexes;
- EventBridge, Lambda, SQS DLQ, Scheduler/Rules, SNS, and CloudWatch resources;
- a separate private-S3/CloudFront console and an HTTP API;
- hourly canaries, daily pricing refresh, and nightly reconciliation (the
  served canary is the one that calls models: one request an hour on each of
  its lanes with 1 to 16 output tokens, about $0.02 a month at `us-east-1`
  list price in 2026-12 for all three lanes with `qwen.qwen3-32b`,
  `openai.gpt-oss-20b` and `anthropic.claude-haiku-4-5`, under $0.01 for the
  two default lanes; its two custom metrics and two alarms cost more than its
  calls); and
- a metering interceptor version/alias with a CodeDeploy canary deployment.

Estimate those resources from expected model-call volume, ledger retention,
console traffic, schedules, and log/metric retention. There is no defensible
flat monthly add-on for every workload.

## What the runtime pricing catalog does—and does not do

When metering is enabled, the daily/on-demand pricing refresher parses regional
AWS Price List offers and writes model-keyed rates to DynamoDB. Admission and
settlement use the same resolver, with this precedence:

1. operator override;
2. AWS-published row;
3. unpriced.

The gateway↔pricing coverage join names and alarms on catalog-available models
that cannot be priced. It does **not** block those models or invent a rate;
unpriced calls record tokens and $0 until an operator supplies a defensible
rate or AWS publishes one.

This catalog is useful for operational metering. It is not a substitute for a
budget forecast because it does not predict adoption, concurrency, context
size, data transfer, database growth, support labor, or every billing
adjustment.

## Build a workload-specific estimate

1. **Choose the region and configuration.** Record task sizing, Aurora range,
   Redis class, AZ count, endpoints, retention, custom domain, and whether
   metering is enabled.
2. **Model adoption as ranges.** Estimate monthly active users, sessions per
   active user, turns per session, and peak concurrency. Keep registered users
   separate from active users.
3. **Measure token shape.** Use representative prompts and responses to produce
   low/base/high input and output distributions. Include conversation-history
   growth and retrieval/tool overhead.
4. **Assign traffic by model and lane.** Use only models you have validated for
   the account/region. Run sensitivity for routing, tier, and model mix.
5. **Price the AWS platform.** Enter the resource drivers from the first table
   in the AWS Pricing Calculator. Include the NAT gateways the deployment has
   (two unless `natGateways=1`), its four interface endpoints in two zones and
   both Aurora instances unless you intentionally change the architecture.
6. **Add operational headroom.** Include logs, backups, data transfer, retries,
   load tests, non-production environments, and incident/recovery activity.
7. **Set monitoring thresholds.** Use AWS Budgets and billing alarms. If
   metering is enabled, configure the pricing catalog and user policies only
   after reviewing its [enforcement boundaries](METERING.md#enforcement-contract).
8. **Reconcile after launch.** Compare estimates with Cost Explorer/CUR and
   measured application usage, then update assumptions rather than preserving a
   stale worked example.

## Cost-control levers

- Limit which models each Open WebUI group can see using native model RBAC.
- Set per-user USD and RPM policies with the optional metering module, while
  accounting for next-request enforcement, fail-soft paths, and unpriced calls.
- Clamp output-token requests and make response limits visible to users.
- Tune Fargate, Aurora, Redis, NAT, endpoint, log, and backup configuration from
  measured demand; do not assume the sample defaults fit a target workload.
- Pin and test an Open WebUI release so an unrelated deployment does not change
  the application version unexpectedly.

## A note on the retired 20,000-user forecast

The previous `COST_ANALYSIS_20K_USERS.md` mixed one education adoption scenario,
hardcoded model prices, competitor comparisons, and infrastructure assumptions
that no longer matched the deployed defaults or model menu. It is retained in
git history as context, not as current guidance. The stable path now points to
this source-driven planning method.
