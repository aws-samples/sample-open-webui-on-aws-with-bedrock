# AWS CDK infrastructure

[Documentation home](../docs/README.md) · [Deployment guide](../docs/AWS_DEPLOYMENT_GUIDE.md) ·
[Gateway architecture](../docs/GATEWAY_INTEGRATION_GUIDE.md)

This directory contains the TypeScript AWS CDK v2 application. Consumers should
deploy from the repository root with `./deploy.sh`. The script ends at
`cdk deploy`; what it adds is the input: it pins the image to a digest, vendors
the Lambda dependencies, finds the application's address and passes the
settings from `.env`. Bare CDK needs the same input as context (below).

## Composition

[`bin/app.ts`](bin/app.ts) is the composition root. Domain resources remain in
the corresponding stack files under [`lib/`](lib/).

| Stack | Primary resources | Dependency |
|---|---|---|
| `OpenWebUI-Network` | VPC, two-AZ public/private subnets, NAT gateways (`natGateways`), the Amazon S3 gateway endpoint and four interface endpoints, security groups | — |
| `OpenWebUI-Data` | Aurora PostgreSQL Serverless v2/pgvector, ElastiCache Redis, S3 uploads | Network |
| `OpenWebUI-Auth` | Cognito user pool, app client, its secret in Secrets Manager and the function that sets it, Managed Login, role groups | — |
| `OpenWebUI-Gateway` | AgentCore gateway, interceptor, inference target, optional capability refresher, optional served check | Auth |
| `OpenWebUI-Metering` | Optional table, settlement/recovery/pricing/assurance, admin API, console | Gateway |
| `OpenWebUI-Compute` | Fargate, internal ALB, CloudFront VPC origin, application secrets and runtime assets | Data, Auth, Gateway, Metering when enabled; consumes Network resources |

CDK may deploy independent branches concurrently; this is not one fixed linear
stack order.

## Consumer deployment

From the repository root:

```bash
cp .env.example .env
./deploy.sh --profile YOUR_PROFILE --region us-east-1
# add --metering only when the optional module is intended;
# --self-signup only when people may register their own account;
# --waf only when the distribution should have a web ACL
```

See the [deployment guide](../docs/AWS_DEPLOYMENT_GUIDE.md). Do not present
`npx cdk deploy --all` as an equivalent quick start: it needs the image
digest and the address first, and with the model refresher on its vendored
dependencies (`scripts/vendor-gateway-packages.sh --refresher`, from the
repository root; that synthesis refuses without them).

## Configuration precedence

`bin/app.ts` resolves most configuration in this order:

1. CDK CLI context;
2. ignored local `infra/deploy.config.json`; and
3. code/environment preset defaults.

`deploy.sh` forwards its supported flags and selected `.env` values into this
contract. Not every CDK context key has a shell flag.

`openWebuiImage`, `appHost`, `appEnv`, `domainName` and `certificateArn` belong
to one deployment. On the command line the plain key is this run's deployment.
In `deploy.config.json` a named environment reads keys of its own
(`devAppHost`, `prodOpenWebuiImage`, …) and not the plain ones, which are the
default deployment's: one deployment's image, address or domain is never taken
for another.

| Context | Default | Maintainer meaning |
|---|---|---|
| `openWebuiImage` | none: synthesis refuses without it | The image, pinned by digest (`name@sha256:<64 hex>`); a tag is refused. The consumer script resolves and keeps it in `deploy.config.json`. |
| `appHost` | none | The application's host when there is no `domainName`: the distribution's name, in lower case. The app client's callback is built from it. Without it or a domain, synthesis refuses. Consumer flag: `--app-host`; the script finds and keeps it. `devUrl` is its earlier name and is still read. |
| `appHostPending` | unset | `true`, as CDK context and never from `deploy.config.json`, for the first deploy of a new deployment without a domain: the app client gets a placeholder callback and the Auth stack warns. Deploy again with `appHost`. |
| `deployConfig` | `infra/deploy.config.json` | Path of the config file. A path that does not exist is an empty config; the tests use that so a developer's own file is not read. |
| `appEnv` | `{}`, plus `operatorDefaults` | Operator settings for the task, as a JSON object. Only the names under `operatorSettings` in [`config/app-settings.json`](../config/app-settings.json), string values, no URL with credentials; anything else is refused. The consumer script fills it from `.env`. A name under `operatorDefaults` in that file that `appEnv` leaves out or empty gets its value there (`DEFAULT_USER_ROLE=pending`). |
| `metering` | `off` | `on` creates Metering and switches Gateway/Compute integration. Consumer flag: `--metering`. `detach` is the first step of taking the module out of a deployment that has the Metering stack: every stack as with `off`, no Metering stack in the application, and Auth and Gateway keep the two exports the deployed Metering stack reads ([`docs/METERING.md`](../docs/METERING.md#de-wire-the-module)). Consumer flag: `--metering-detach`. Any other value is refused, a boolean `true` in `deploy.config.json` included: write `"on"` or `"off"` ([upgrade runbook](../docs/UPGRADE_RUNBOOK.md#5-deploy-the-target)). |
| `meteringMode` | `enforce` | `observe` logs healthy deny decisions but still writes admission state. Consumer flag: `--metering-mode`. |
| `meteringGsiPhase` | unset | One-time staged GSI rollout for older metering tables. Consumer flag: `--metering-gsi-phase 1`. |
| `servedCanaryLanes` | `{"chat/completions":"qwen.qwen3-32b","responses":"openai.gpt-oss-20b"}` | The lanes the served check (`servedCheck=on`) calls, and with metering the lanes the served canary calls once an hour and the model it asks on each (`lib/served-canary-settings.ts`), a JSON object of lane (`chat/completions`, `responses`, `messages`) to model id. Another lane, or a model that is not a model id, is refused; a model the account cannot call makes the canary, and the check, report Failure every hour ([`docs/METERING.md`](../docs/METERING.md#the-served-canary)). Context or `deploy.config.json` (`devServedCanaryLanes`/`prodServedCanaryLanes` for a named environment); no shell flag. |
| `servedCheck` | `off` | `on` makes the served check in the Gateway stack (`lib/served-check-settings.ts`, `gateway/served-check/`): once an hour, one request on each lane of `servedCanaryLanes`, sent to the gateway as a user of the check's own, with its own app client, group, password, two metrics and two alarms. It needs no metering module and works with `metering` `on`, `off` and `detach`. Off, nothing is made and no model is called. With `on`, `mfa=required`, a `passwordMinLength` above 24, or (with the gateway's group check on) an `OAUTH_ALLOWED_ROLES` that names `served-check` stops synthesis. With metering on, its calls are billed and in no ledger row. Any value but `on` or `off` is refused ([The served check](../docs/AWS_DEPLOYMENT_GUIDE.md#the-served-check)). Context or `deploy.config.json` (`devServedCheck`/`prodServedCheck` for a named environment); no shell flag. |
| `selfSignUp` | `off` | `on` lets people register their own Cognito account; otherwise an administrator creates each one. Consumer flag: `--self-signup`. |
| `gatewayGroupCheck` | `on` | The gateway's authorizer carries one claim rule (`lib/gateway-settings.ts`): a token whose `cognito:groups` holds none of `OAUTH_ALLOWED_ROLES` ([`config/app-settings.json`](../config/app-settings.json)), or with metering the canaries' group `metering-canary`, or with `servedCheck=on` the check's group `served-check`, is refused with 403 `insufficient_scope`. `off` leaves the authorizer with the issuer and the app clients alone, and the group line with the application. With `on`, a group name outside `^[A-Za-z0-9_.:/-]+$` or an `appEnv.DEFAULT_USER_ROLE` of `user` or `admin` stops synthesis. Any value but `on` or `off` is refused. Context or `deploy.config.json` (`devGatewayGroupCheck`/`prodGatewayGroupCheck` for a named environment). Consumer flag: `--no-gateway-group-check`, or `GATEWAY_GROUP_CHECK=off` in `.env`; a run that names neither leaves the config file's value. |
| `appClientIdentityProviders` | unset | A JSON list of the identity providers of the application's app client (`lib/app-client-settings.ts`), such as `["COGNITO","MyProvider"]`: `COGNITO` is the pool's own directory, any other name a provider that already exists in the pool. The client names exactly the list. Unset, it names `COGNITO` alone. The sample creates no provider; one that is not in the pool fails the Auth stack's update, so on a new deployment the setting comes after the first deploy. Anything but a list of distinct names without white space is refused (an empty list too). Context or `deploy.config.json` (`devAppClientIdentityProviders`/`prodAppClientIdentityProviders` for a named environment); no shell flag. |
| `commandLineClientPort` | unset | A port, `1024` to `65535`, makes a second app client in the pool, `open-webui-cli`, for a tool that signs a person in from a terminal (`lib/command-line-client-settings.ts`): no secret, the authorization code grant alone, the one callback `http://localhost:<port>/callback`, the scope `openid` alone, the providers of `appClientIdentityProviders`, no sign-in through the API, an access token of 60 minutes and a refresh token of one day that can be revoked. Refused unless `appClientIdentityProviders` is given and leaves `COGNITO` out: a client without a secret offers no password form. The inference gateway's authorizer does not name it. The Auth stack's outputs `CommandLineClientId` and `CommandLineClientCallbackUrl` carry its id and callback, and the client has a Managed Login style of Cognito's own values. Unset, there is no such client and the Auth stack is what it was. Anything but a port in that range is refused. Context or `deploy.config.json` (`devCommandLineClientPort`/`prodCommandLineClientPort` for a named environment); no shell flag. |
| `appClientSecretSerial` | `1` | Which value of the app client's secret the deployment is on, a whole number from `1` (`lib/app-client-secret-settings.ts`); the number is not the value. A deploy with the number the last one had changes nothing. With another number the Auth stack's function (`auth/app-client-secret/`) adds a new secret to the app client and writes it to `open-webui/app-client-secret`, the service replaces its tasks, and the Compute stack then has the function delete the client's earlier secret ([deployment guide](../docs/AWS_DEPLOYMENT_GUIDE.md#the-app-clients-secret)). Context or `deploy.config.json` (`devAppClientSecretSerial`/`prodAppClientSecretSerial` for a named environment); no shell flag. |
| `passwordMinLength` | `8` | The least length of a password in the pool's own directory, `8` to `99` (`lib/auth-settings.ts`); with `metering=on` or `servedCheck=on`, to `24`, the length of the canaries' and the served check's password. Anything else is refused. Unset, the pool's template is what it was. Context or `deploy.config.json` (`devPasswordMinLength`/`prodPasswordMinLength` for a named environment); no shell flag. |
| `mfa` | `optional` | `required` makes an authenticator app (TOTP) a condition of sign-in for the pool's own directory: a person without one sets it up at the next sign-in through Managed Login. Refused with `metering=on` and with `servedCheck=on`, whose canaries and check sign in with a password alone. Any value but `optional` or `required` is refused. Context or `deploy.config.json` (`devMfa`/`prodMfa` for a named environment); no shell flag. |
| `adminApiRateLimit` | `50` | With `metering=on`: the requests a second the admin API takes on each of its two stages (`$default` and the console's `api`), set as the stage's default for its routes, `1` to `10000` (`lib/admin-api-settings.ts`). Above it the API answers 429. Context or `deploy.config.json` (`devAdminApiRateLimit`/`prodAdminApiRateLimit` for a named environment); no shell flag. |
| `adminApiBurstLimit` | `100` | With `metering=on`: the burst of requests the admin API takes above the rate, `1` to `10000` and not under `adminApiRateLimit`. Given like `adminApiRateLimit`. |
| `enableModelRefresh` | `false` | Adds scheduled probe, collapse guard, target refresh, and SNS diff. Consumer `.env`: `ENABLE_MODEL_REFRESH=true`. |
| `modelRefreshRateHours` | `24` | Refresher cadence when enabled. |
| `auroraBackupRetentionDays` | `7` | Days Aurora keeps its automated backups, `1` to `35` (`lib/data-settings.ts`). Context or `deploy.config.json` (`devAuroraBackupRetentionDays`/`prodAuroraBackupRetentionDays` for a named environment); no shell flag. |
| `redisSnapshotRetentionDays` | `0` | Days ElastiCache keeps each daily snapshot of the Redis node, `0` (none) to `35`. `0` by default: a default has to pass on the update of a deployment that exists, and ElastiCache refuses to turn snapshots on in an existing replication group without the node (next row). Context or `deploy.config.json`, as above; no shell flag. |
| `redisSnapshotNode` | unset | The id of the Redis node the snapshot is taken from (the replication group's id and `-001`), written as `SnapshottingClusterId` only when given. For an existing replication group that takes no snapshot yet; a new one takes the days alone. Anything but a node id, or a node while the days are `0`, is refused. Context or `deploy.config.json` (`devRedisSnapshotNode`/`prodRedisSnapshotNode` for a named environment); no shell flag. |
| `redisFailover` | `off` | `on` makes the Redis replication group two nodes in two Availability Zones with automatic failover; it doubles the cache's price. Any value but `on` or `off` is refused. Context or `deploy.config.json`, as above; no shell flag. |
| `redisAccessControl` | `off` | Redis access control by a user group on the replication group (`lib/data-settings.ts`): `off`, `attached`, `optional` or `required`, taken one value at a time in a deployment that serves, because each step changes one stack (`off` to `optional` may be one deploy: Data is deployed first and leaves the open `default`). Off by default: a default has to pass on the update of a deployment that exists. `attached` adds the group with ElastiCache's open `default` user and the application's user (Data); `optional` makes the tasks sign in, with `REDIS_PASSWORD` as a task secret and both Redis URLs composed by the container's command (Compute); `required` replaces the open `default` with a closed one (Data). Only `required` protects anything. Context or `deploy.config.json` (`devRedisAccessControl`/`prodRedisAccessControl` for a named environment); no shell flag. See [Redis access control](../docs/AWS_DEPLOYMENT_GUIDE.md#redis-access-control). |
| `redisPasswordSerial` | `1` | Which generated password the application's Redis user has, `1` to `9999`; the secret is `open-webui/<environment->redis-password-<serial>`. At a serial above `1` the user takes the password before and this one, and the Data stack exports both secrets, so the tasks that run stay signed in while the Compute stack moves to the new one. Raise by one. Refused while `redisAccessControl` is `off`. Context or `deploy.config.json`, as above; no shell flag. |
| `natGateways` | `2` | The number of NAT gateways, `1` or `2` (`lib/network-settings.ts`): one for each Availability Zone, or one in the first zone that both private subnets route to. `1` halves the gateways' hourly charge and leaves both zones without a way out when the first fails. Anything else is refused, `0` included. Context or `deploy.config.json` (`devNatGateways`/`prodNatGateways` for a named environment); no shell flag. |
| `terminationProtection` | `off` | `on` turns on CloudFormation's termination protection for every stack of the deployment (`lib/stack-settings.ts`); `cdk deploy` makes each stack it deploys match, with no resource changed. Any value but `on` or `off` is refused. Context or `deploy.config.json` (`devTerminationProtection`/`prodTerminationProtection` for a named environment); no shell flag. |
| `alarmNotification` | unset | An e-mail address, or the ARN of a standard SNS topic in the deployment's Region, that every alarm of every stack notifies (`lib/alarm-notification.ts`); the alarm that gates ECS deployments is left out. An address makes one topic in Data with the address subscribed; an ARN makes nothing. Unset, the base alarms have no action. Anything else is refused. Context or `deploy.config.json` (`devAlarmNotification`/`prodAlarmNotification` for a named environment); no shell flag. |
| `serviceStopped` | `off` | `on` deploys the service with no task: desired count 0, and the scaling minimum 0 where the service scales (`lib/service-settings.ts`). CloudFormation sets the count first and the minimum after the service has settled; until then the count is below the minimum, where [Amazon ECS](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-auto-scaling.html) says that if "an alarm initiates a scale-out activity, Service Auto Scaling scales the desired count up to the minimum capacity value" and that "a scale-in activity does not adjust the desired count". So a busy service can start a task again in those minutes: read the count after the deploy (`docs/UPGRADE_RUNBOOK.md`, step 3). For one run only: a deploy that does not say it starts the service again, and the key is refused in `deploy.config.json`. The first step of a release that forbids mixed versions (`docs/UPGRADE_RUNBOOK.md`). Any value but `on` or `off` is refused. The one key is the stop in every environment: `devServiceStopped` and `prodServiceStopped` are refused. Consumer flag: `--stopped`. |
| `healthCheckGraceSeconds` | `180` | Seconds a new task has before the load balancer's health checks count against it, `180` to `3600` (`lib/service-settings.ts`). Raise it for an upgrade whose database migration is long (`docs/UPGRADE_RUNBOOK.md`). The alarm that gates ECS deployments waits the larger of 15 minutes and the grace in whole minutes plus 5, so `180` to `600` leave it at 15. Context or `deploy.config.json` (`devHealthCheckGraceSeconds`/`prodHealthCheckGraceSeconds` for a named environment); no shell flag. |
| `waf` | `off` | `on` creates an AWS WAF web ACL in Compute and puts it on the application's distribution (`lib/app-edge.ts`); a monthly charge. Only where Compute is in `us-east-1`, where CloudFront web ACLs live; elsewhere synthesis refuses and names `webAclArn`. Any value but `on` or `off` is refused. Consumer flag: `--waf`. |
| `webAclArn` | unset | An existing CloudFront web ACL (`arn:aws:wafv2:us-east-1:<account>:global/webacl/<name>/<id>`) for the application's distribution, instead of `waf=on`. Context or `deploy.config.json` (`devWebAclArn`/`prodWebAclArn` for a named environment); no shell flag. |
| `edgeViewerRequestArn` | unset | A Lambda@Edge function version of your own (`arn:aws:lambda:us-east-1:<account>:function:<name>:<version number>`) that the application's distribution runs on every viewer request of its default behavior (`lib/app-edge.ts`). The sample creates no function, role or permission for it. `$LATEST`, an alias, another Region, an empty value or anything else is refused: CloudFront takes a numbered version in `us-east-1` only, and an empty value must not take a function off. Context or `deploy.config.json` (`devEdgeViewerRequestArn`/`prodEdgeViewerRequestArn` for a named environment); no shell flag. |
| `domainName` / `certificateArn` | unset | Custom CloudFront domain/certificate; consumer flags persist them locally. A domain without a certificate is refused. |
| `fargateCpu` / `fargateMemory` | 1024 / 2048 | Task sizing; consumer flags: `--cpu`, `--memory`. |
| `environment` | unset | `dev` or `prod`: presets, `OpenWebUI-Dev-*`/`OpenWebUI-Prod-*` stack names and resource names that carry the environment. Consumer flag: `--environment`. |

Do not commit `deploy.config.json` or `cdk.context.json`; they are local
deployment state.

## Image and runtime integration

Compute uses `ContainerImage.fromRegistry` and never builds Open WebUI. The
image is always a digest: the supported script resolves the release the
operator names and keeps the digest, and the stack refuses a tag. The Fargate command downloads AWS-authored pipe/seeder assets,
runs the seeders in the background, then executes upstream `bash start.sh`.

Provenance differs for a custom registry. See the
[upgrade runbook](../docs/UPGRADE_RUNBOOK.md).

## Important implementation boundaries

- CloudFront redirects viewers to HTTPS but uses an HTTP-only VPC origin to the
  internal ALB; the ALB forwards HTTP to port 8080.
- The ALB's security group is written by Network: port 80 from
  CloudFront's origin-facing prefix list, its only inbound rule. Compute adds the listener with
  `open: false`, so CDK writes no `0.0.0.0/0` rule beside it.
- The application's distribution (`lib/app-edge.ts`) uses the AWS managed
  `SecurityHeadersPolicy`, logs to a retained bucket in Compute (output
  `EdgeAccessLogBucket`, prefix `cloudfront/`, 90 days) and, with a custom
  domain, sets `TLSv1.2_2021`. Without one there is no `ViewerCertificate`:
  CloudFront fixes the policy for its own name. CloudFront standard logging
  cannot deliver to a bucket in every opt-in Region; check the CloudFront
  documentation before deploying Compute in one.
- CloudFront caching is disabled for the application behavior.
- `VECTOR_DB=pgvector` keeps retrieval vectors in Aurora rather than ephemeral
  task storage.
- Redis TLS and the Redis WebSocket manager share Socket.IO state across tasks.
- Cognito group claims drive Open WebUI role/group synchronization.
- The gateway validates the user's JWT and, with `gatewayGroupCheck` on,
  refuses a token whose `cognito:groups` holds none of `OAUTH_ALLOWED_ROLES`
  (with metering, also the canaries' group `metering-canary`; with
  `servedCheck=on`, also the check's group `served-check`); its execution
  role invokes Mantle.
- Every app client the gateway trusts is one only the deployment can sign in
  through: the application client needs its secret, and the metering canary
  client and the served check's client offer only `ADMIN_USER_PASSWORD_AUTH`
  (an IAM-authorized call) with Managed Login off. `test/sign-in-surface.test.ts` holds this on the
  synthesized templates.
- Every app client names its flows (`ExplicitAuthFlows`), and one without a
  secret has the refresh of its own tokens and, for the canaries' and the
  served check's, `ADMIN_USER_PASSWORD_AUTH`: nothing else. The metering
  console's client and the command-line client have the refresh alone, and
  sign a person in through Managed Login. The same test holds the whole list
  of clients, in every stack, so a new client is judged there.
- The three canary functions' roles hold `cognito-idp:AdminAddUserToGroup` on
  the pool, to put their own user in `metering-canary` at each run. Cognito
  has no narrower resource: the roles can put any user of the pool in any
  group.
- Metering wiring is conditional. With `metering=off`, no Metering stack or
  metering runtime assets/environment are synthesized.

## Validation

From `infra/`:

```bash
npm ci
npm run build
npx tsc --noEmit
npm test
../scripts/vendor-gateway-packages.sh --refresher   # only for -c enableModelRefresh=true
npm run synth:offline
```

With the model refresher on, the Gateway stack refuses to synthesize until
that command has installed the refresher's packages (Python 3 with pip, no
credentials); the tests stand in a placeholder where it has never run.
`synth:offline` needs no credentials and makes no AWS call: it pins a
placeholder account, `us-east-1`, and that region's CloudFront origin-facing
prefix list id, with lookups off, and `cdk.json` answers the availability-zone
lookup for the placeholder. It also names a placeholder image digest and
address, which have no default. A plain
`npx cdk synth --quiet` performs both lookups in your account. With
`-c metering=on`, synthesis packages the built console, so build it first
(`cd ../console && npm ci && npm run build`).

Use `npx cdk diff` with an explicitly verified account/profile before a real
infrastructure change.

For repository-wide checks, also run:

```bash
cd ..
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r metering/tests/requirements.txt
.venv/bin/python -m pytest metering/tests -q
node scripts/docs-integrity.mjs
node scripts/docs-check.mjs
bash -n deploy.sh
bash -n scripts/vendor-gateway-packages.sh
```

## Related source

- [`lib/gateway-stack.ts`](lib/gateway-stack.ts) — gateway/interceptor/target/refresher
- [`lib/metering-stack.ts`](lib/metering-stack.ts) — optional governance control plane
- [`lib/metering-console.ts`](lib/metering-console.ts) — console distribution and PKCE client
- [`lib/compute-stack.ts`](lib/compute-stack.ts) — upstream image, runtime assets, Fargate/ALB/CloudFront
- [`bin/app.ts`](bin/app.ts) — cross-stack composition and dependencies
