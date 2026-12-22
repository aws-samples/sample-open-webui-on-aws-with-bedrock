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

For a release that must not run beside the one before it, the path is three
deploys with the snapshot after the first: stop the service, wait until the
old tasks have ended, take the snapshot; deploy the new image while the
service is still stopped, and read that the service holds nothing of the old
one; then start it in a deploy that changes nothing else. The application is
down from the first deploy until the new task is healthy: 26 minutes 44
seconds in the one run of the stop and an upgrade, and at most 33 minutes 34
seconds in the one run of the whole order.

> [!IMPORTANT]
> The image never changes in the deploy that starts the service. In the one
> run of this path the upgrade put the count back and changed the image in one
> CloudFormation update, and ECS started a task of the old image before the
> new one's ([below](#the-path-as-run)). Steps 6 to 8 are the order that came
> of it. They were run once, through a pipeline, and no task of the old image
> started ([below](#the-order-as-run)); what was run and what was only read
> is in [What was run, and what was only read](#what-was-run-and-what-was-only-read).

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
  the old schema while the new task migrated it. The account's records show
  this much: CloudFormation made one `UpdateService` call that carried the
  count of 1 and the new task definition together; its answer listed two
  deployments, the new one and the previous one still `ACTIVE`, both at 0;
  ten seconds later the previous one had a task. The stop, which changed the
  count alone, had made no deployment. Why ECS gave the previous deployment a
  task is in neither AWS's documentation nor those records, so steps 6 to 8
  do not rest on a cause: when the count rises, step 7 has read that the
  service has no deployment of the old task definition, and the update that
  raises it holds no task definition.
- The deployment alarm read `OK` from the stop to the end and has no state
  change in its history. The load balancer had no request in the window, so
  `owui-open-webui-5xx` stayed `OK` too. No scaling activity ran.

#### The order as run

Steps 1 to 8 were run once from end to end, on 2026-12-20 (UTC), on the same
deployment, from v0.14.1 to v0.14.3 (one revision). A pipeline ran the
deploys with the bare CDK key: its run `f2726708` made the stop, and its run
`dee23d78` made steps 6 to 8 one after the other, with the read of step 7
between its two CloudFormation updates.

| | Time (UTC) | |
|---|---|---|
| Stop: CloudFormation updates the service | 08:14:58 | |
| The task's target is deregistered | 08:15:13 | the application is down from here |
| The task reads `STOPPED` | 08:21:05 | 6 min 2 s after ECS began to stop it (08:15:03) |
| The point to restore to | 08:22:00 | no task running or stopping |
| Step 6: the update with the new image, count 0 | 08:40:06 to 08:46:17 | the service resource took 5 min 55 s of it |
| Step 7: the read | 08:46:20 | one deployment, at the new task definition; count 0; no task |
| Step 8: the update that raises the count | 08:46:31 to 08:49:27 | it holds no task definition |
| The task of the new image is created | 08:46:43 | the only task since the count rose |
| The new task's migration, one revision | 08:48:09 | |
| The new task's server process starts | 08:48:13 | |
| The service reads steady | 08:48:47 | down for at most **33 min 34 s** |

- **Downtime: at most 33 min 34 s**, from the old target's deregistration to
  the service's steady state; the target's first healthy read was not timed.
  19 min 1 s of it lay between the old task's end and step 6's update: the
  second change's review and the pipeline's stages before its deploy.
  Step 6 took 6 min 11 s with nothing running, and step 8 took 2 min 56 s.
- **No task of the old image started.** The service's events name one task
  after the count rose, of the task definition step 6 registered. Raising
  the count made no deployment: the service's one deployment after step 8
  is the one step 6 made.
- **The way back** was again a point-in-time restore: the time written down
  was 08:22:00, `LatestRestorableTime` read 08:23:12, and the retention is
  7 days, so restorable until 2026-12-27.
- The deployment alarm read `OK` before step 6 and after step 8 and has no
  state change in its history.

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
  `--stopped` that names another image is refused while the Compute stack
  still has the service running.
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

**6. Deploy the new image while the service is stopped.** The command at
the top of [section 5](#5-deploy-the-target), with the target digest **and
with `--stopped`**:

```bash
./deploy.sh --stopped --image ghcr.io/open-webui/open-webui@sha256:TARGET_DIGEST \
  --profile YOUR_PROFILE --region us-east-1
```

- Every run of `deploy.sh` reads the Compute stack's template. This one
  goes on with another image because the template has the service's
  `DesiredCount` at 0, the stop of step 2. It does not read the tasks: step 3
  did.
- The deploy registers the new task definition and points the service at it.
  The count stays 0, so no task starts and nothing reads or writes the
  database.
- The same command without `--stopped` is refused at this point: it would
  raise the count and change the image in one update. `deploy.sh` compares
  the image it is to deploy with the stack's output `AppImageUri`, so this
  holds after a step 6 that failed and rolled back as well.
- Bare CDK: `-c serviceStopped=on` with the new `openWebuiImage`.

**7. Read that the service holds nothing of the old image.** Once the deploy
has returned:

```bash
aws ecs describe-services --cluster open-webui-cluster \
  --services YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'services[0].{count: desiredCount, running: runningCount, pending: pendingCount, service: taskDefinition, deployments: deployments[].[status,taskDefinition,rolloutState]}'
aws ecs list-tasks --cluster open-webui-cluster \
  --service-name YOUR_SERVICE_NAME \
  --profile YOUR_PROFILE --region us-east-1 \
  --query 'taskArns' --output text
```

Go on only when all of this holds:

- `count`, `running` and `pending` are 0, and the second command prints
  nothing.
- `deployments` has **one** entry, `PRIMARY`, and its rollout state is
  `COMPLETED`.
- Its task definition is the one `service` names, and that is the revision
  step 6 registered: a higher number than the tasks of step 1 ran
  (`aws ecs describe-tasks … --query 'tasks[].taskDefinitionArn'` on the file
  of step 1 gives theirs for an hour or so; the Compute stack's resource of
  type `AWS::ECS::TaskDefinition` is the new one).

Two entries mean ECS still holds a deployment of the old task definition:
wait and read again. If it does not go, do not start the service; the
service is stopped and can stay so while you find out why.

**8. Start the service, and change nothing else.** Write down the time, then
the command of step 6 without `--stopped` and without an image:

```bash
./deploy.sh --profile YOUR_PROFILE --region us-east-1
```

- `deploy.sh` saved the target digest as the pin in step 6, so this run
  names the image the stack has; it is refused if it names another. With
  the same flags and the same `.env`, the count and the scaling minimum are
  the only change, and the update holds no task definition. Bare CDK: the
  same context as step 6 without `serviceStopped`.
- The deploy ends when the task runs, not when it is healthy: CloudFormation
  waits for the service to reach a steady state, the template's count of
  tasks running
  ([AWS: the service does not stabilize](https://repost.aws/knowledge-center/cloudformation-ecs-service-stabilize)).
  Wait for the healthy target yourself, then validate as in section 6. A
  deploy that does not end is [below](#when-the-upgrade-fails).

Then read every task the service has started since the time you wrote down,
running or stopped. First the two lists into a file, then the tasks:

```bash
{ aws ecs list-tasks --cluster open-webui-cluster \
    --service-name YOUR_SERVICE_NAME --desired-status RUNNING \
    --profile YOUR_PROFILE --region us-east-1 \
    --query 'taskArns' --output text
  aws ecs list-tasks --cluster open-webui-cluster \
    --desired-status STOPPED \
    --profile YOUR_PROFILE --region us-east-1 \
    --query 'taskArns' --output text
} | tr '\t' '\n' | grep . > owui-tasks-after.txt
cat owui-tasks-after.txt
```

An empty file means ECS lists no task at all, running or stopped: the
service has started none yet, so wait and run it again. `describe-tasks`
fails when it is given no task, so run it only on a file that has a line:

```bash
aws ecs describe-tasks --cluster open-webui-cluster \
  --tasks $(cat owui-tasks-after.txt) \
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
tasks created after it, each must name the new task definition, the
revision step 6 registered. For one that names an earlier revision:

- **Still running:** the old release is running on the database now. Stop
  the service again (step 2) and decide on the restore.
- **Stopped:** read its log. One that ended on `Can't locate revision` did
  not start the application. One whose log shows the server starting ran
  the old release on the database during the migration: treat the database
  as suspect and decide on the restore.

#### What was run, and what was only read

- **Run** (2026-12-18, [above](#the-path-as-run)): steps 1 to 5, and an
  upgrade that put the count back and changed the image in one update, which
  is what steps 6 to 8 replace. In that run the stop, a change of the count
  alone, made no deployment.
- **Run** (2026-12-20, [above](#the-order-as-run)): steps 1 to 8, through a
  pipeline with the bare CDK key. A deploy of a new task definition at a
  count of 0 ended as the service's one deployment, which is what step 7
  reads, and raising the count alone made no deployment, as lowering it had
  made none.
- **Not run yet:** `deploy.sh --stopped` itself. Its two refusals and its
  reads of the stack are covered by tests with stand-ins for `aws` and
  `cdk`; the template query itself was run once against a deployed Compute
  stack.
- **Read in AWS's documentation, and inferred from it:** the circuit breaker
  and the deployment alarm judge a service deployment. Raising the count
  alone makes none, so the first task of the new image in step 8 is under
  neither, and nothing ends a start whose task does not stay up before
  CloudFormation's own wait of up to 3 hours for the service to be steady,
  which is AWS's text too ([below](#when-the-upgrade-fails)). A start whose
  task does not stay up has not been seen.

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

**Step 6 fails.** No task starts in step 6, so there is little that can: a
failed deploy rolls the Compute stack back to the stopped template of step 2,
the old image with a desired count of 0. The service stays stopped. Read the
error, and run step 6 again.

**Step 8 does not end, or the new task does not become healthy.** A task
that stops, or that is not healthy within the grace, is replaced by another
task of the new image. Once step 7 has read one deployment, the service
holds no other task definition for a task of the old image to start from
(read, not run: in the one run of steps 6 to 8 the first task stayed up).

While no task stays up, the deploy of step 8 does not end: CloudFormation
waits for the service to reach a steady state for up to 3 hours, the stack
is `UPDATE_IN_PROGRESS` all that time, and ECS goes on starting tasks of the
new image against the database
([AWS: the service does not stabilize](https://repost.aws/knowledge-center/cloudformation-ecs-service-stabilize);
read there, not seen). As far as AWS's documentation says, the circuit
breaker and the alarm do not end it sooner
([above](#what-was-run-and-what-was-only-read)). No deploy can start while
the stack is in that state, `./deploy.sh --stopped` among them. End it
yourself, with the name of your Compute stack (`OpenWebUI-Compute` for the
default environment):

```bash
aws cloudformation cancel-update-stack --stack-name OpenWebUI-Compute \
  --profile YOUR_PROFILE --region us-east-1
```

CloudFormation then rolls the update back to the template of step 6, the new
image with a desired count of 0, and so does its own timeout after the 3
hours. Wait for `UPDATE_ROLLBACK_COMPLETE`, then for the tasks as in step 3.

Where the deploy of step 8 did end and the tasks fail afterwards, stop the
service with the command of step 2 (`./deploy.sh --stopped`, which keeps the
pinned image, now the new one), and wait for the tasks as in step 3. The
snapshot of step 4 is from before any of it.

Read the stopped task's log (`/ecs/open-webui`; `/ecs/dev-open-webui`,
`/ecs/prod-…` for a named environment) before the next step. The database
may be migrated in full, in part or not at all.

- **The migration ran out of time:** set a longer grace (above) and start
  the service again (step 8; the grace is a change of the service, not of the
  task definition).
- **Anything else:** [roll back](#7-roll-back) to the snapshot of step 4,
  with the service stopped. The old image comes back in the same order:
  `./deploy.sh --stopped --image` with the old digest, the read of step 7,
  then the start of step 8.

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
3. Deploy the previous digest (`--image`, or the `.env` line) with
   `--stopped` and the deployment's flags: its task definition is registered
   while the count is 0. `deploy.sh` refuses a run that would start the
   service and change its image at once.
4. Read the service as in step 7 of that section: one deployment, at the
   task definition of the previous digest, and no task.
5. Start the service as in step 8: the same command without `--stopped`,
   and nothing else changed.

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

This section is for a deployment that has the Metering stack: one with
`metering=on`, and one between steps 1 and 2 of
[De-wire the module](METERING.md#de-wire-the-module), deployed with
`metering=detach` and with the stack not yet deleted. Others have no such
client and nothing changes for them.

A deploy with `metering=detach` does not touch the Metering stack, so there
the client stays as its last deploy with `metering=on` made it, whatever
the release. Go on to step 2: deleting the stack deletes the client. The
rest of this section is for `metering=on`.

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
