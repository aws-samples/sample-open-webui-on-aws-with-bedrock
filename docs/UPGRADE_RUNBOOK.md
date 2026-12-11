# Open WebUI upgrade and rollback runbook

[Documentation home](README.md) · [Deployment guide](AWS_DEPLOYMENT_GUIDE.md) ·
[Gateway integration](GATEWAY_INTEGRATION_GUIDE.md)

This repository vendors no Open WebUI source and builds no application image.
A supported deployment runs an official `ghcr.io/open-webui/open-webui` release
and installs the AWS integration at runtime. An upgrade therefore changes the
selected image while preserving and revalidating the database and integration
contracts.

> [!CAUTION]
> Open WebUI is a separately licensed third-party application. Review its
> release notes and license, test the target release in an isolated environment,
> and own the database migration/rollback outcome. This sample does not certify
> an upstream release.

## Image-selection contract

The deployed image is a digest, pinned in the ignored
`infra/deploy.config.json` (`openWebuiImage`). It changes only when a deploy
names another image: `OPEN_WEBUI_IMAGE` in the ignored root `.env` file,
`./deploy.sh --image <reference>`, or `./deploy.sh --image-latest`. There is no
default; a deploy with no pin and no image named stops.

| Selection | Supported deploy behavior |
|---|---|
| Nothing named | The digest pinned by the last deploy is deployed again. A redeploy never moves the version. |
| `--image-latest` | `deploy.sh` discovers the latest official release tag and resolves its multi-architecture GHCR index to a digest. The deploy stops if either step fails. |
| Official release tag | The resolver replaces the tag with its immutable digest. If registry access fails, the deploy stops: a tag is never deployed. A tag left in `.env` is resolved again at each deploy. |
| Official digest | The exact reference is used without registry resolution. This is the most reproducible selection and the rollback format to record. |
| Custom registry/reference | Accepted only as a digest; the repository cannot claim official provenance for it. |

Do not set `:latest`; upstream uses it for a main-branch image rather than a
release. Bare CDK has no fallback image either: synthesis refuses a missing
image and a reference that is not a digest.

A named environment (`./deploy.sh --environment dev`) has a pin of its own
(`devOpenWebuiImage`, `prodOpenWebuiImage`): upgrading one deployment does not
move another. `--image` or `--image-latest` beside an `OPEN_WEBUI_IMAGE` line
in `.env` is refused, because the line is read on every deploy and the next
one would go back to it.

## 1. Record the running state

Confirm the account and region first:

```bash
aws sts get-caller-identity --profile YOUR_PROFILE
```

Record the image reference CloudFormation knows (the stack is
`OpenWebUI-Dev-Compute` or `OpenWebUI-Prod-Compute` for a named environment):

```bash
aws cloudformation describe-stacks \
  --stack-name OpenWebUI-Compute \
  --profile YOUR_PROFILE --region us-east-1 \
  --query "Stacks[0].Outputs[?OutputKey=='AppImageUri'].OutputValue" \
  --output text
```

It is a digest, and the same one as `openWebuiImage` in
`infra/deploy.config.json` on the machine that deployed it. Also record:

- current task-definition revision;
- current application URL;
- whether metering and scheduled model refresh are enabled;
- Aurora cluster identifier and latest restorable time;
- current stack status and any active alarms; and
- the image line in `.env`, if there is one, without copying secrets into the
  change record.

## 2. Select and inspect the target

Release notes are published at
<https://github.com/open-webui/open-webui/releases>. Choose an official release
that you have reviewed rather than asserting that the newest release is safe.

The stack sets `ENABLE_ORJSON=false` for every release, because the `orjson`
release Open WebUI pins is under four advisories with no fixed release
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#2-select-the-upstream-image-behavior)).
In the target's `backend/requirements.txt`, read which `orjson` it pins, and
whether the release notes name a package the image now uses in its place. The
setting stays until the pinned release is outside all four ranges.

Preview resolution without changing AWS resources:

```bash
# Resolve the current latest official release
python3 scripts/resolve-owui-image.py

# Resolve a chosen official tag
python3 scripts/resolve-owui-image.py \
  ghcr.io/open-webui/open-webui:vX.Y.Z
```

Record the returned digest. If resolution warns and returns a tag, the registry
could not be reached: `deploy.sh` stops on that reference.

### Known integration contracts to compare

This list is not exhaustive; it identifies repository-specific seams that need
explicit attention:

- container startup command and `bash start.sh`;
- `/health` behavior and startup timing;
- supported environment variables for OIDC, S3, Redis/WebSocket state, and
  pgvector;
- database migration compatibility and whether mixed old/new tasks are allowed;
- `config`, `function`, and OAuth-session database models used by the seeders
  and Claude pipe;
- OpenAI connection configuration (`auth_type: system_oauth`, headers,
  `api_type: responses`, prefixes, model IDs);
- OAuth manager/session access used to obtain the user's token;
- global filter inlet/outlet hooks and persisted assistant-message usage shape;
- streaming, tool, image, and usage conventions used by the Claude pipe; and
- Python/boto3 availability used by the runtime bootstrap.

Review upstream source/release changes for each seam. Database, auth, startup,
and usage-persistence changes deserve an isolated deployment even if the UI
looks unchanged.

## 3. Protect the database

Upstream migrations run when the new container starts. There is no separate
migration step in this repository and no guaranteed schema downgrade.

Before deploying:

1. create an Aurora cluster snapshot with a unique, compliant identifier;
2. wait for the snapshot to become `available`;
3. verify point-in-time restore state and retention;
4. record how a restored cluster would be connected to a replacement stack; and
5. read the upstream release's mixed-version guidance.

Example after substituting the verified cluster identifier:

```bash
SNAP="pre-owui-vX-Y-Z-$(date +%Y%m%d-%H%M%S)"

aws rds create-db-cluster-snapshot \
  --db-cluster-identifier YOUR_CLUSTER_ID \
  --db-cluster-snapshot-identifier "$SNAP" \
  --profile YOUR_PROFILE --region us-east-1

aws rds wait db-cluster-snapshot-available \
  --db-cluster-snapshot-identifier "$SNAP" \
  --profile YOUR_PROFILE --region us-east-1
```

A successful image rollback does not reverse a schema migration. The snapshot
or point-in-time restore plan is the database rollback.

## 4. Test outside the main environment

Deploy the target digest to an isolated account/environment with representative
configuration and non-sensitive data. Verify:

- Cognito sign-in, sign-out, group/role mapping, and callback URLs;
- upstream migrations and application health;
- startup seeding of `gw`, `gwr`, the Claude pipe, and the metering filter when
  enabled;
- model discovery and one real streamed response in each non-empty lane;
- WebSocket behavior with more than one task if scale-out matters;
- uploads, retrieval/pgvector, Redis-backed shared state, and application
  restart;
- admin actions and ordinary-user restrictions;
- provider usage persistence and metering settlement when enabled; and
- rollback to the recorded prior digest against an appropriate database copy.

Do not use a model-list HTTP 200 as the only inference check.

## 5. Deploy the target

Name the reviewed digest: add `--image <reference>` to the command below, or
set it in `.env` (not both):

```bash
OPEN_WEBUI_IMAGE=ghcr.io/open-webui/open-webui@sha256:YOUR_TARGET_DIGEST
```

Run the supported path with every feature flag the deployment already uses:

```bash
./deploy.sh --profile YOUR_PROFILE --region us-east-1

# Metering-enabled deployment:
./deploy.sh --metering --profile YOUR_PROFILE --region us-east-1
```

A deployment that lets people register their own account passes
`--self-signup` (or `SELF_SIGNUP=on` in `.env`) on every deploy; without
it the deploy closes registration
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#4-review-registration-and-groups)).
The same holds for `--waf` (`WAF=on`): a deploy without it takes the web
ACL off the distribution and deletes it
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#web-acl-aws-waf)).
The gateway's group check goes the other way: it is on unless a deploy says
off, so the first deploy of a release that has it puts it on a deployment
that never had it. Read
[The gateway's group check reaches an existing deployment](#the-gateways-group-check-reaches-an-existing-deployment)
before that deploy.

If scheduled capability refresh is enabled, retain
`ENABLE_MODEL_REFRESH=true` in `.env`. Omitting `--metering` de-wires capture
and admission from newly synthesized Gateway/Compute resources even though an
older Metering stack may remain.

The script prints the selected image. Compare it to the approved digest before
accepting the deployment. The ECS service uses a circuit breaker, healthy-host
alarm, and bake time, but those controls detect deployment health—not every
functional regression.

## 6. Validate after deployment

- [ ] CloudFormation and ECS deployment report complete/stable.
- [ ] Running tasks use the approved image digest.
- [ ] ALB targets remain healthy through the bake window.
- [ ] Cognito login/logout and role/group mapping work.
- [ ] The seeder reports success without blocking application startup.
- [ ] Chat Completions lane lists and streams a response.
- [ ] Responses lane lists and streams a response.
- [ ] Claude discovery and Messages translation work in a region where Claude
      is available.
- [ ] Uploads, retrieval, WebSocket updates, and restart persistence work.
- [ ] If metering is enabled: a representative request creates/settles usage,
      pricing remains fresh, admin/self-service authorization works, and no new
      DLQ/alarm condition appears.
- [ ] Logs contain no new migration, auth, schema, or integration errors.

Record the new digest and validation evidence in the change record.

## 7. Roll back

If the target is unhealthy, the deployment controls may return ECS to the prior
task definition. For a regression discovered later, name the digest recorded in
step 1 (`--image`, or the `.env` line) and run the same supported deployment
command/feature flags.

```bash
OPEN_WEBUI_IMAGE=ghcr.io/open-webui/open-webui@sha256:PREVIOUS_DIGEST
./deploy.sh --profile YOUR_PROFILE --region us-east-1
# include --metering, --self-signup, --waf and --no-gateway-group-check when applicable
```

Then repeat the validation checklist. If the prior application cannot use the
new schema, do not repeatedly restart it against that database. Execute the
predefined Aurora restore/replacement plan and preserve the failed environment
for diagnosis if policy allows.

## The inference target's hand-over

The gateway's inference target is CloudFormation's type
`AWS::BedrockAgentCore::GatewayTarget` (`InferenceTarget` in the gateway
stack). Earlier releases made it with a custom resource (`MantleTarget`) and
a function of the stack. One release, the hand-over release, carries both: its
first update deletes the custom resource's target and creates the type's.
This release has only the type. **A deployment made before the hand-over
release must deploy that release first, then this one.** The commands below
name the gateway stack `OpenWebUI-Gateway`; a deployment with a named
environment has its prefix in the stack's name.

- **Which of the two a deployment is:**

  ```bash
  aws cloudformation list-stack-resources --stack-name OpenWebUI-Gateway \
    --query "StackResourceSummaries[?LogicalResourceId=='InferenceTarget' || LogicalResourceId=='MantleTarget'].[LogicalResourceId,ResourceType,ResourceStatus]" \
    --output text
  ```

  `InferenceTarget` in the answer with the status `CREATE_COMPLETE` or
  `UPDATE_COMPLETE`: the hand-over is done, with or without `MantleTarget`
  beside it. Deploy this release. Its update removes
  `MantleTarget`, the function behind it, and their roles, and does not
  touch the target: same ID, `READY` throughout.

  `MantleTarget` alone: deploy the hand-over release first (next point).
- **The hand-over release** is the commit before the one that removed the
  custom resource's function (the directory gateway/provisioner) from this
  repository:

  ```bash
  git checkout "$(git rev-list -n 1 HEAD -- gateway/provisioner/index.py)^"
  ./deploy.sh --profile YOUR_PROFILE --region us-east-1   # with the flags of the deployment
  git checkout -   # then deploy this release
  ```

  The first command reads the repository's history: in a shallow clone or
  an archive of the source it finds nothing and the checkout fails. Fetch
  the history first (`git fetch --unshallow`), or clone again.

  Its `docs/UPGRADE_RUNBOOK.md` and `docs/GATEWAY_INTEGRATION_GUIDE.md`
  ("Inference target lifecycle") are the ones to follow for that update. In
  short: check before it that the existing target reads `READY`
  (`aws bedrock-agentcore-control list-gateway-targets`); the gateway has no
  `READY` target for about 10 seconds; the gateway, its address, and the
  target's name stay, and the target's ID changes. If that update ends
  `UPDATE_ROLLBACK_FAILED` on `MantleTarget`, continue the rollback with
  `--resources-to-skip MantleTarget` and deploy the hand-over release again,
  as its guide describes.
- **What skipping it gives.** This release has no custom resource. Deployed
  over a deployment that still has the custom resource's target, its create
  of the type's target finds the name `bedrock` in use (`CREATE_FAILED`,
  `AlreadyExists`, 409), and the update rolls back with the earlier target
  untouched and serving. Nothing is lost; deploy the hand-over release, then
  this one.
- **After the update to this release,** a checkout that was deployed before
  still holds the packages an earlier `deploy.sh` installed in the directory
  gateway/provisioner, which git no longer tracks or ignores. Nothing reads
  them; delete the directory. The log groups of the two functions the
  update removed (`/aws/lambda/<stack name>-TargetProvisioner…` and
  `…-TargetProviderframeworkonEvent…`) were never the stack's and stay,
  the first with 30 days of retention and the second with none. Neither
  has a writer any more, and no stack resource names them. This lists them
  with their retention and size (no other function of the stack has a name
  that starts with `Target`):

  ```bash
  aws logs describe-log-groups \
    --log-group-name-prefix "/aws/lambda/<stack name>-Target" \
    --query 'logGroups[].[logGroupName,retentionInDays,storedBytes]' \
    --output table
  ```

  Delete each with `aws logs delete-log-group --log-group-name <name>`
  when its content is no longer wanted. A deployment without the model
  refresher no longer installs any Python package:
  `scripts/vendor-gateway-packages.sh` has only the refresher's to install.

## The gateway's group check reaches an existing deployment

From the release that has the setting `gatewayGroupCheck`, the gateway
refuses a token whose `cognito:groups` holds none of the application's role
groups (`admin`, `webui-admins`, `admins`, `user`, `power-users`,
`basic-users`), with 403 `insufficient_scope`
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#4-review-registration-and-groups)).
The setting is on by default, so an existing deployment gets the rule at its
next deploy: the Gateway stack's update changes the gateway's authorizer in
place, and from then on an account that has a role in the application and is
in no permitted group opens the application and gets no model. The first
account of the deployment is such an account if nobody put it in `admin`.

**Before that deploy, find the accounts that use models and are in no
permitted group.**

- With metering on, the interceptor's log has each caller's groups: every
  inference request it lets through or holds to its budget writes one line
  with `sub` and `groups` (a model listing writes none, and the line of a
  request refused before the budget has no `groups`). In CloudWatch
  Logs Insights, on the log group
  `/aws/lambda/open-webui-gw-metering-interceptor`
  (`/aws/lambda/dev-open-webui-gw-metering-interceptor`, `…/prod-…` for a
  deployment made with `--environment`), over as long as the group keeps
  (30 days):

  ```
  fields @timestamp, @message
  | filter @message like /"decision"/ and @message like /"groups"/
  | parse @message /"sub": "(?<caller>[^"]+)"/
  | parse @message /"groups": \[(?<groups>[^\]]*)\]/
  | stats count(*) as requests, max(@timestamp) as last_request, latest(groups) as latest_groups by caller
  | filter latest_groups not like /"(admin|webui-admins|admins|user|power-users|basic-users)"/
  | sort last_request desc
  ```

  Each row is a caller whose latest request carried none of the six groups;
  `caller` is the account's `sub` in the pool
  (`aws cognito-idp list-users --user-pool-id … --filter 'sub = "…"'` gives
  the account). The line holds a caller's first five groups, so a row with
  five groups can be an account whose permitted group is a sixth: check that
  one in Cognito. A row with an empty `latest_groups` whose requests come
  once an hour is the block canary; the deploy puts its user in a group of
  its own (below). The log shows who called while it was kept, not who is
  allowed to: an account that has not asked for a model in that time is not
  in it.
- Without metering nothing logs a caller's groups. Compare the application's
  user list (Admin Panel → Users: every account whose role is `user` or
  `admin`) with the members of the permitted groups
  (`aws cognito-idp list-users-in-group --user-pool-id … --group-name …` for
  each).

Put each account that should keep its models in a permitted group
(`aws cognito-idp admin-add-user-to-group`), or deploy with the check off
(`./deploy.sh --no-gateway-group-check`, `GATEWAY_GROUP_CHECK=off` in `.env`,
or the key in `infra/deploy.config.json`) and keep it off on every later
deploy until they are. A `DEFAULT_USER_ROLE` of `user` or `admin` in `.env`
or `appEnv` stops a deploy that has the check on: drop the value or turn the
check off.

**With metering, expect the block canary to fail once.** The canaries' users
pass the check through the group `metering-canary`. The Gateway stack makes
the group and puts the rule on the gateway; the Metering stack, which
CloudFormation updates after it, brings the canary code that puts each
canary's user in the group. A block-canary run that starts between the two
updates is refused by the gateway (403), reports `BlockCanaryFailure`, and
the alarm `…-metering-block-canary` goes to `ALARM` for that hour's period.
The canary runs once an hour, so at most one scheduled run falls between the
two updates of a deploy that goes through; a refused run reports once and is
not tried again. If the deploy stops between the two stacks, every hourly run fails
until the Metering stack is updated. The capture canary does not call the
gateway and is not affected. The first block-canary run after the Metering
stack's update reports `BlockCanaryOK`. The served canary is made by the
Metering stack's update, after the group exists, so its first run is not in
this window; on a later deploy that turns the check on, the same holds for it
as for the block canary (`ServedCanaryFailure`, `…-metering-served-canary`).

The quiet way is two deploys: the first with the check off, which brings the
group and the canary code and changes nothing on the gateway's authorizer;
then, after the block canary has run once more (a `BlockCanaryOK` datapoint
later than that deploy: its user is now in the group), the second with the
check on.

Rolling back to a release without the setting takes the rule off the gateway
again; the group `metering-canary` is deleted with it and the earlier canary
code does not ask for it. The same order gives the rollback a window of its
own: the Gateway stack deletes the group before the Metering stack brings the
earlier code back, and a run of a canary between the two cannot join the
group, fails before it signs in and reports `BlockCanaryFailure`,
`CaptureCanaryFailure` or `ServedCanaryFailure` (Lambda tries a failed run of
the first two twice more, one and three minutes later). The next run after the Metering stack's update reports OK.

## Capability refresh is a separate change

An Open WebUI upgrade does not require a model-capability refresh. Keep image
and model-menu changes separate when possible so failures have one cause.

To update the checked-in snapshot deliberately:

```bash
aws sts get-caller-identity --profile YOUR_PROFILE
python3 scripts/probe-model-capabilities.py \
  --profile YOUR_PROFILE \
  --region us-east-1 \
  --out config/model-capabilities.json \
  --yes

git diff -- config/model-capabilities.json
./deploy.sh --profile YOUR_PROFILE --region us-east-1
```

See the [gateway guide](GATEWAY_INTEGRATION_GUIDE.md#operating-the-model-catalog).

## Historical metering migrations

Older installations may predate the current pricing catalog or console GSIs.
Their migration rationale and one-time procedures are preserved under the
[historical plans index](plans/README.md). Treat those records as version-bound
history: inspect the live table/schema and current CDK before applying a
historical command.

## Change-record minimum

For each upgrade, retain:

- old and new image digests;
- upstream release link and reviewed integration changes;
- database snapshot/restore identifiers;
- enabled deployment flags;
- test environment and results;
- production/evaluation deployment result and alarms;
- post-deploy lane and metering evidence; and
- rollback decision/result, if used.
