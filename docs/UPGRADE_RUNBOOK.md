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
- the names the metering filter reads for a router model (`owned_by: "router"`
  on its record, `model_id` in the metadata the outlet is given naming the
  model that was called, `selected_model_id` and the chosen model's record
  given to the inlet, and the inlet and outlet of one turn running in one
  process);
- what the metering filter reads for a workspace model: `info.base_model_id`
  on the record both hooks are given as `__model__`, and the connection being
  called with that base model's id;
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

The default upgrade is a rolling one: the new task starts and migrates the
database while the old task still runs on it. The old task goes on until the
new one is healthy, and for the load balancer's deregistration delay (300
seconds) after that. Where the release notes forbid mixed versions, or a
migration removes or renames something the running release reads, a snapshot
taken now is taken with the old release still writing. Take it inside
[A release that forbids mixed versions](#a-release-that-forbids-mixed-versions)
instead, after the service has stopped.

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

**Time the migration.** Run the target on a copy of the main database (a
cluster restored from its snapshot) and read the new task's log: from
Alembic's first `Running upgrade` line to the server's first line. A new
task has the health check grace period (`healthCheckGraceSeconds`, 180
seconds by default) to become healthy; past it the service stops the task, in
the middle of the migration if that is where it is. If the migration's time
plus 240 seconds is more than the grace, set the grace to that sum before
the upgrade
([the grace period](#the-grace-period-covers-the-migration)).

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
and admission from newly synthesized Gateway/Compute resources, but that
deploy does not complete while a Metering stack stands:
[De-wire the module](METERING.md#de-wire-the-module) has the three steps
that take the module out.

From the release that has `--metering-detach`, the `metering` setting (CDK
context, or the key in `infra/deploy.config.json`) is one of three words,
`on`, `off` or `detach`, and the synthesis stops on any other value, before
any stack is touched. Earlier releases read every value but `on` as off. So
a config that holds the boolean, `"metering": true`, deployed without the
module on those releases and is now refused with
`metering must be on, off or detach, got true.` The same value given as
context, `-c metering=true`, is refused with `got "true"`. Write the word in
its place: `"metering": "off"`, or the key taken out, keeps the deployment as
it is, without the module. `"metering": "on"` is what the boolean may have
been meant to say, and it is a change: it adds the Metering stack and puts
admission on the gateway ([METERING.md](METERING.md)). The boolean
`"metering": false` is still read as off; the word in quotes, `"false"`, is
refused like any other. `deploy.sh` passes the setting itself on every run
(`--metering`, `--metering-detach` or `METERING` in `.env`, else `off`) and
never writes the key, so the refusal is met only by a bare `cdk` command
(`synth`, `diff`, `deploy`) or a pipeline that synthesizes from the file.

The script prints the selected image. Compare it to the approved digest before
accepting the deployment. The ECS service uses a circuit breaker, healthy-host
alarm, and bake time, but those controls detect deployment health—not every
functional regression.

### A release that forbids mixed versions

The command above replaces tasks one after another, so for some minutes the
old release runs on the schema the new one has migrated. On one measured
rolling upgrade (v0.11.3 to v0.14.0, 27 revisions) the old task ran on the new
schema for 8 minutes 18 seconds and logged a failed query once a second all
that time. It ran 5 minutes 22 seconds past the service's event
`has stopped 1 running tasks`.

For a release that must not run beside the one before it, the path is two
deploys with the snapshot between them: stop the service, wait until the old
tasks have ended, take the snapshot, then run the upgrade. The application is
down from the first deploy until the new task is healthy: 26 minutes 44
seconds in the one run of it.

> [!WARNING]
> As written, this path does not keep the old image off the database when the
> count comes back: in the one run of it, step 6 started a task of the old
> image beside the new one ([below](#the-path-as-run)). Read the service's
> tasks and the log after step 6 as that section does.

#### The path as run

The path was run once from end to end, on 2026-12-18 (UTC), on a deployment
of the default environment with one task and metering detached, from
v0.14.0 to v0.14.1 (five revisions). A pipeline ran the two deploys with the
bare CDK key `serviceStopped=on` in place of `deploy.sh --stopped`: its runs
`da396201` (the stop) and `36952549` (the upgrade).

| | Time (UTC) | |
|---|---|---|
| Stop: CloudFormation updates the service | 08:15:15 | |
| The task's target is deregistered | 08:15:28 | the application is down from here |
| The task reads `STOPPED` | 08:21:40 | 6 min 22 s after ECS began to stop it (08:15:18) |
| The point to restore to | 08:22:00 | no task running or stopping |
| Upgrade: CloudFormation updates the service | 08:39:55 | the count had been 0 for 24 min 40 s |
| A task of the **old** image is created | 08:40:06 | |
| The task of the new image is created | 08:40:15 | |
| The old task's seeder writes to the database | 08:41:26 | |
| The new task's migration, five revisions | 08:41:31.9 to 08:41:32.3 | 0.4 s |
| The old task's migration step fails | 08:41:37 | `Can't locate revision identified by '7d2f4b9c1e60'`; the task exits |
| The new task is running | 08:41:41 | |
| The new task's target reads healthy | 08:42:12 | down for **26 min 44 s** |
| The deployment is complete | 08:47:42 | |

- **Downtime: 26 min 44 s**, from the old target's deregistration to the
  first read of a healthy target (read every 15 seconds or so). 18 min 15 s
  of it lay between the old task's end and the upgrade's update: the second
  change's review and the pipeline's stages before its deploy. The new task
  was healthy 2 min 17 s after the upgrade's update.
- **The database's way back was a point-in-time restore, not the snapshot of
  step 4.** The role that ran the path may not create a cluster snapshot. In
  its place the run wrote down a time after the last task had stopped
  (08:22:00), read the cluster's `LatestRestorableTime` past that time
  (08:23:10) and its backup retention (7 days, so restorable until
  2026-12-25). A snapshot does not lapse with the retention; take it where
  you can.
- **The old image started again.** When the upgrade's update raised the count
  from 0 to 1 with the new task definition, ECS created a task of the
  previous task definition 9 seconds before the new one's. Both were
  registered with the load balancer; the old one never read healthy. Its
  seeder wrote to the database. Its migration step ran 5 seconds after the
  new task had migrated, failed on the revision it did not know, and the
  task exited ([section 7](#when-the-previous-image-cannot-start-on-the-migrated-database)).
  Had it run 5 seconds earlier, the old application would have started on
  the old schema while the new task migrated it. Why ECS started it was not
  found in AWS's documentation; the likely cause is that the previous
  deployment, still active at a count of 0, takes the new count until the
  new deployment is healthy.
- The deployment alarm read `OK` from the stop to the end and has no state
  change in its history. The load balancer had no request in the window, so
  `owui-open-webui-5xx` stayed `OK` too. No scaling activity ran.

**1. Record the tasks that run now.** The cluster is `open-webui-cluster`
(`dev-open-webui-cluster`, `prod-…` for a named environment), and the service
is the Compute stack's output `ServiceName`. With no deployment in progress:

```bash
aws ecs list-tasks --cluster open-webui-cluster \
  --service-name YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'taskArns' --output text > owui-tasks.txt
cat owui-tasks.txt
```

The file holds one ARN for each running task. Keep it for step 3.

**2. Stop the service.** The usual command with the deployment's flags, and
`--stopped`:

```bash
./deploy.sh --stopped --profile YOUR_PROFILE --region us-east-1
```

- It names no image, so it deploys the pinned digest. With the flags and
  the `.env` of the last deploy, the stop is the only change. A run with
  `--stopped` that names another image is refused.
- `--stopped` (`SERVICE_STOPPED=on`; bare CDK: `-c serviceStopped=on`) sets
  the service's desired count to 0, and the scaling minimum to 0 where the
  service scales. CloudFormation changes the count first and the minimum
  only once the service has settled, so for those minutes the count is
  below the minimum. [Amazon ECS says of that state](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/service-auto-scaling.html):
  if "an alarm initiates a scale-out activity, Service Auto Scaling scales
  the desired count up to the minimum capacity value", while "a scale-in
  activity does not adjust the desired count". A service busy enough to
  scale out can so be started again in those minutes; an idle one should
  not be. Step 3 reads the count either way. The stop holds for that run
  only and is refused in `infra/deploy.config.json`: the next deploy without
  it starts the service again. Do not leave `SERVICE_STOPPED=on` in `.env`.
- From here a person who opens the application gets an error, HTTP 503 from
  the load balancer, which has no task to send the request to. An open chat
  loses its connection. Announce the window before this step.
- The alarm `owui-open-webui-5xx` goes to `ALARM`, and notifies where
  `alarmNotification` is set, if 10 or more requests arrive in each of two
  consecutive 5-minute periods. Nothing else of the deployment alarms on a
  stopped service: with metering on, the block, capture and served canaries
  call the gateway and not the application, and keep reporting.

**3. Check that the service stayed stopped, and wait until each recorded
task has ended.** First the count, once the deploy has returned. The second
command prints nothing where the service does not scale (the environment
`dev`):

```bash
aws ecs describe-services --cluster open-webui-cluster \
  --services YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'services[0].desiredCount' --output text
aws application-autoscaling describe-scalable-targets --service-namespace ecs \
  --resource-ids service/open-webui-cluster/YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'ScalableTargets[].MinCapacity' --output text
```

Both must read `0`. A minimum that is not 0 means the deploy did not finish:
read its error and run step 2 again. A count that is not 0 with the minimum
at 0 means a scale-out alarm raised it between the deploy's two changes, and
the service has started a task of the old release. Another `--stopped` deploy
changes nothing then, because the template is the same. Set the count
yourself; with the minimum at 0, scaling does not raise it again:

```bash
aws ecs update-service --cluster open-webui-cluster \
  --service YOUR_SERVICE_NAME --desired-count 0 \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'service.desiredCount' --output text
```

Then the tasks. The deploy may return before they have ended: each one is
first taken off the load balancer, for the deregistration delay of 300
seconds.

```bash
aws ecs describe-tasks --cluster open-webui-cluster \
  --tasks $(cat owui-tasks.txt) \
  --profile YOUR_PROFILE --region us-east-1 \
  --query '{tasks: tasks[].[taskArn,lastStatus,stoppedAt], gone: failures[].[arn,reason]}'
```

Go on when every task reads `STOPPED` with a time in `stoppedAt`. ECS returns
a stopped task for at least an hour; after that it is under `gone` with the
reason `MISSING`, which is ended too. (An empty file in step 1 means no task
ran: there is nothing to wait for.)

Then check that the service started no other task after step 1:

```bash
aws ecs list-tasks --cluster open-webui-cluster \
  --service-name YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'taskArns' --output text
```

It must print nothing. If it prints a task, read the count again as at the
top of this step, and set it to 0 if it is not; then add the task to the
file and wait for it in the same way. This command alone is not the wait, and neither
is the service's running count: `list-tasks` returns tasks whose desired
status is `RUNNING` unless asked otherwise, and a task that is being stopped
no longer has that desired status while its process still runs and writes.

**4. Take the snapshot** with the commands of
[section 3](#3-protect-the-database), and wait until it is `available`. No
task of the service is connected to the database now, so the snapshot is the
state the old release left. If you may not create a snapshot, write down the
time now and check that it can be restored to, as
[the run](#the-path-as-run) did:

```bash
aws rds describe-db-clusters --db-cluster-identifier YOUR_CLUSTER_ID \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'DBClusters[0].[LatestRestorableTime,BackupRetentionPeriod]'
```

Go on once `LatestRestorableTime` is later than the time you wrote down.
That time can be restored to for the retention's days and no longer.

**5. Check the deployment alarm.** `owui-open-webui-no-healthy-hosts`
(`<environment>-open-webui-no-healthy-hosts`) must read `OK`:

```bash
aws cloudwatch describe-alarms --alarm-names owui-open-webui-no-healthy-hosts \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'MetricAlarms[0].StateValue' --output text
```

A target group with no target publishes no datapoint and the alarm does not
count missing data, so a stop should leave it `OK`. It matters because of
what [Amazon ECS does with an alarm that is already in `ALARM`](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/deployment-alarm-failure.html)
when a deployment starts: it does not monitor alarms for that deployment.
Only the circuit breaker would then end a failed upgrade. If it reads
`ALARM`, read its state reason
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#compute-stack-fails-with-ecs-deployment-alarm-detected))
and go on only once it is `OK`.

**6. Run the upgrade.** The command at the top of
[section 5](#5-deploy-the-target), with the target digest and without
`--stopped`. It puts the count and the scaling
minimum back with the new image, in one CloudFormation update. Then validate
as in section 6.

That one update also started a task of the old image in
[the run](#the-path-as-run). So write down the time just before you start
this step, and after it read every task the service has, running or stopped:

```bash
aws ecs describe-tasks --cluster open-webui-cluster \
  --tasks $(aws ecs list-tasks --cluster open-webui-cluster \
      --service-name YOUR_SERVICE_NAME --desired-status RUNNING \
      --profile YOUR_PROFILE --region us-east-1 \
      --query 'taskArns' --output text) \
    $(aws ecs list-tasks --cluster open-webui-cluster \
      --desired-status STOPPED \
      --profile YOUR_PROFILE --region us-east-1 \
      --query 'taskArns' --output text) \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'tasks[].[createdAt,group,taskDefinitionArn,lastStatus,taskArn]' --output text
```

The second list has no `--service-name`: with it, the stopped tasks of the
run were not returned. So it holds every stopped task of the cluster, and
the service's are those whose group is `service:YOUR_SERVICE_NAME`. Look
only at those whose `createdAt` is later than the time you wrote
down. The tasks of step 1 are in the list too, for an hour or so after they
stopped: they were created before it, their logs show the old release
running as it should have, and they say nothing about this step. Of the
tasks created after it, each should name the new task definition, the
revision the upgrade registered. For one that names an earlier revision:

- **Still running:** the old release is running on the database now. Stop
  the service again (step 2) and decide on the restore.
- **Stopped:** read its log. One that ended on `Can't locate revision` did
  not start the application. One whose log shows the server starting ran
  the old release on the database during the migration: treat the database
  as suspect and decide on the restore.

#### The grace period covers the migration

`healthCheckGraceSeconds` is how long a new task has before health checks
count against it: 180 seconds by default, up to 3600. On the measured upgrade
the migration took 3.6 seconds, the server started 22 seconds after the task,
and the target turned healthy between 134 and 182 seconds after it (the
metric has one point a minute, so the moment is known no closer). Start-up
and the load balancer's checks take nearly all of the default. Where the
migration on the copy of the database (section 4) takes longer than a few
seconds, set the grace to the migration's time plus 240 seconds (the
measured 182 and a margin), in
`infra/deploy.config.json` (`devHealthCheckGraceSeconds`,
`prodHealthCheckGraceSeconds` for a named environment) before the upgrade:

```json
{ "healthCheckGraceSeconds": 900 }
```

The alarm that gates the deployment follows it: it waits the larger of 15
minutes and the grace in whole minutes plus 5, so it does not roll back a
migration the grace allows. A long grace also means that a task which never
becomes healthy is found that much later. Take the key out again once the
upgrade is validated; the next deploy puts the default back.

#### When the upgrade fails

A task that does not become healthy within the grace is stopped and replaced;
after repeated failures the circuit breaker, or the alarm, fails the
deployment and CloudFormation rolls the Compute stack back (a stack the
deploy updated before Compute stays updated). The template it rolls back to
is the stopped one: the old image with a desired count of 0. The service
ends stopped, and nothing restarts against the migrated database in a loop.
While the rollback is under way, ECS may start the old image once or more,
until the rollback's count of 0 ends that. What such a task does is in
[section 7](#when-the-previous-image-cannot-start-on-the-migrated-database);
the snapshot of step 4 is from before any of it.

Read the stopped task's log (`/ecs/open-webui`; `/ecs/dev-open-webui`,
`/ecs/prod-…` for a named environment) before the next step. The database
may be migrated in full, in part or not at all.

- **The migration ran out of time:** set a longer grace (above) and run the
  upgrade again. `deploy.sh` saved the target digest as the pin before the
  failed deploy, so the same command without an image deploys the target.
- **Anything else:** [roll back](#7-roll-back) to the snapshot of step 4.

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

### When the previous image cannot start on the migrated database

Open WebUI migrates the schema forward only. A release started on a database
that a later release has migrated finds a revision it does not have
(Alembic's `Can't locate revision`). At v0.11.3 and at v0.14.0 the start-up
code raises that error again (`run_migrations` in
`backend/open_webui/config.py`), so the process exits: deploying the previous
digest onto that database gives a service whose tasks start and exit, and the
deploy fails. It was seen once: a v0.14.0 task started on a database that
v0.14.1 had migrated five seconds before logged that error and exited
([the run](#the-path-as-run)). For v0.11.3 it was read in the source and not
run. Read the same function
in the release you would go back to: one that only logs the error starts and
runs on the newer schema, which is the mixed state this path avoids. The
order is:

1. Stop the service if it runs: `./deploy.sh --stopped`, then read the
   count and wait for the tasks as in
   [A release that forbids mixed versions](#a-release-that-forbids-mixed-versions).
   The stop keeps the pinned image, which after an upgrade is the target.
2. Restore the database: the snapshot taken with the service stopped, or a
   point in time before the new release's first task started. Connect the
   restored cluster as recorded in section 3. What people wrote after that
   point is lost.
3. Deploy the previous digest (`--image`, or the `.env` line) without
   `--stopped`, with the deployment's flags.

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

## The metering console's client names its flow on an existing deployment

This section is for a deployment with `metering=on`. Others have no such
client and nothing changes for them.

From the release that has this section, the console's app client
(`metering-console`, in the Metering stack) names its flows: one,
`ALLOW_REFRESH_TOKEN_AUTH`, the refresh of a token the client issued. The
console signs people in through Managed Login (authorization code with PKCE)
and refreshes its tokens, so it works as before.

- **What the next deploy does.** The Metering stack's change set modifies
  the client in place: the property `ExplicitAuthFlows`, and nothing else of
  it. The client keeps its id, its callback and sign-out addresses and its
  token lifetimes. No other stack changes for this.
- **Sessions.** A person signed in to the console stays signed in: the
  tokens the client issued stay valid, and the console goes on refreshing
  them for the eight hours a refresh token lasts. Nobody signs in again
  because of the deploy.
- **Tokens issued before the deploy.** The deploy touches no token the
  client has issued: each stays valid until it expires, an access token for
  up to 60 minutes and a refresh token for up to eight hours, and a refresh
  gives a token of the scopes the first one had. To end a user's sessions
  on every client of the pool, run
  `aws cognito-idp admin-user-global-sign-out --user-pool-id <pool-id> --username <user>`:
  it ends the refresh of that user's tokens, and Cognito's own API refuses
  the access tokens from then. The console's API reads an access token
  without asking Cognito, and accepts one already issued until it expires;
  the person signs in to the console again at the next refresh.
- **The API.** `InitiateAuth` with this client's id signs nobody in: with
  `USER_SRP_AUTH`, `USER_PASSWORD_AUTH`, `USER_AUTH` or `CUSTOM_AUTH` it is
  refused. The sample has nothing that calls it; sign in through Managed
  Login.

Read the client after the deploy; the answer is the one flow:

```bash
aws cognito-idp describe-user-pool-client \
  --user-pool-id <pool-id> --client-id <console-client-id> \
  --query 'UserPoolClient.ExplicitAuthFlows'
# [ "ALLOW_REFRESH_TOKEN_AUTH" ]
```

The pool id is the Auth stack's output `UserPoolId`; the client id is the
Metering stack's output `ConsoleClientId`.

To go back, deploy the earlier release: the same in-place change, the other
way.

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
