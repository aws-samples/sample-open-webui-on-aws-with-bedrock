# Gateway integration and architecture

[Documentation home](README.md) · [Deployment guide](AWS_DEPLOYMENT_GUIDE.md) ·
[Metering guide](METERING.md)

This guide owns the current architecture, identity boundary, three model lanes,
and model-capability lifecycle for the sample. Open WebUI remains an unmodified
third-party image; the repository adds the Bedrock integration through AWS
infrastructure and runtime-seeded configuration.

## What the gateway solves

Open WebUI can use OpenAI-compatible connections, but a useful Bedrock model
menu needs two additional controls:

1. **A caller boundary.** Native connections and the Claude pipe send the
   signed-in user's Cognito access token to an AgentCore inference gateway. The
   gateway validates the JWT before the request reaches its target.
2. **API-aware model discovery.** Models exposed through the Mantle catalog do
   not all accept the same request API. The sample separates Chat Completions,
   Responses, and Anthropic Messages so a native connection does not advertise
   a model from the wrong API family.

The gateway is not a per-user AWS credential broker. It authenticates and
identifies the Cognito caller, then invokes Mantle with a shared gateway IAM
role.

## Canonical architecture

![Architecture flow from a user and Cognito through CloudFront, private Open WebUI on Fargate, an AgentCore gateway, Amazon Bedrock, and optional metering services.](images/architecture-light.svg#gh-light-mode-only)
![Architecture flow from a user and Cognito through CloudFront, private Open WebUI on Fargate, an AgentCore gateway, Amazon Bedrock, and optional metering services.](images/architecture-dark.svg#gh-dark-mode-only)

The maintainable Mermaid source and regeneration commands live in
[`diagrams/`](diagrams/README.md). This is the repository's single canonical
system topology.

### Request and trust boundaries

1. The browser reaches CloudFront over HTTPS. CloudFront uses a VPC origin to
   reach the internal ALB over HTTP; the ALB forwards HTTP to the Fargate task.
2. Cognito Managed Login performs the authorization-code flow. Open WebUI's
   built-in OIDC integration stores the user's OAuth session and synchronizes
   supported Cognito group claims.
3. At container start, the repository's seeder writes two native OpenAI
   connections and one global Claude manifold pipe into the application
   database. The official Open WebUI startup script still runs unchanged.
4. A native connection or the Claude pipe sends the user's access token to the
   AgentCore inference endpoint. The gateway's `CUSTOM_JWT` authorizer trusts
   the deployment's Cognito discovery metadata and allowed app client and,
   with the group check on (the default, `gatewayGroupCheck`), accepts only a
   token whose `cognito:groups` holds one of the application's role groups
   (`OAUTH_ALLOWED_ROLES`); any other is answered 403 `insufficient_scope`.
5. The gateway execution role signs the outbound Mantle request. This role—not
   a Cognito user IAM principal—is the AWS caller at that boundary.
6. The Claude pipe performs one material exception: its model-discovery hook has
   no user context, so it signs a read-only direct Mantle catalog request with
   the Fargate task role. Claude inference still uses the user's token through
   the gateway unless an operator explicitly enables the shared-role fallback.
7. Aurora PostgreSQL/pgvector, Redis, S3 uploads, and application secrets serve
   the Fargate task from the private application/data tier. NAT and managed
   service calls mean the entire data path is not VPC-only.

## Identity matrix

| Interaction | Identity presented | AWS identity used downstream | Notes |
|---|---|---|---|
| Browser sign-in | Cognito authorization-code session | Open WebUI application client | Cognito groups map to Open WebUI roles/groups. |
| Native model inference | User's Cognito access token at AgentCore | Gateway execution role to Mantle | `system_oauth`; no static provider key. |
| Claude inference | User's Cognito access token at AgentCore | Gateway execution role to Mantle | Pipe translates OpenAI-shaped input/output to Anthropic Messages. |
| Claude model discovery | No user context | Fargate task role, signed directly to Mantle | Read/list only; bypasses the gateway interceptor. |
| Claude `SIGV4_FALLBACK=true` | No user token required | Fargate task role, direct to Mantle | Off by default; loses per-user gateway attribution. |

AgentCore Policy and Bedrock Guardrails are **not configured by this
repository**. The JWT boundary is a place where an operator can design
additional controls; it is not evidence that those controls already exist.

## The three model lanes

| Lane | Seeded integration | Request path | Discovery source |
|---|---|---|---|
| **Chat Completions** | Native connection prefix `gw`, `auth_type: system_oauth` | `/inference/v1/chat/completions` | Interceptor returns the `chat_completions` list selected by `x-models-flavor`. |
| **Responses** | Native connection prefix `gwr`, `api_type: responses`, `system_oauth` | `/inference/v1/responses` | Interceptor returns the `responses` list selected by `x-models-flavor`. |
| **Anthropic Messages** | Global `gateway_anthropic` manifold pipe | `/inference/v1/messages` | Pipe signs a direct `/v1/models` catalog read, keeps available `anthropic.*` IDs, and applies its optional exact-ID allowlist. |

![The live Open WebUI model picker showing Claude models and gateway-qualified Bedrock models from the capability-filtered catalog.](images/open-webui-bedrock-models.png)

This is an authentic non-production capture from the sample deployment. It proves that the seeded Claude and native gateway integrations coexist in the Open WebUI picker at that point in time; it does not guarantee that every listed model remains invokable in every account or region.

The checked-in `messages` array remains part of the capability snapshot used by
probe/coverage tooling, but the current Claude pipe does **not** use the gateway
model-list interceptor for discovery.

### Runtime seeding

[`pipe/seed.py`](../pipe/seed.py) waits for the required Open WebUI database
tables, then:

- upserts the Claude pipe as active and global;
- inserts or reasserts the two native gateway connections; and
- uses a `system` owner when no admin row exists yet.

Seeding is tied to schema readiness, not to a first-user or first-admin sign-in
event. It runs in the background and does not replace or patch upstream code.

## Source ownership

| Source | Responsibility |
|---|---|
| [`infra/lib/gateway-stack.ts`](../infra/lib/gateway-stack.ts) | AgentCore gateway, JWT authorizer, interceptor selection, IAM role, inference target, optional model refresher |
| [`gateway/interceptor/index.py`](../gateway/interceptor/index.py) | Base native-lane model-list short circuit and request passthrough |
| [`gateway/metering-interceptor/index.py`](../gateway/metering-interceptor/index.py) | Model listing plus optional quota admission, reservation, request mutation, and attribution headers |
| [`gateway/provisioner/index.py`](../gateway/provisioner/index.py) | The earlier custom resource of the inference target, kept for one release as the [hand-over](#the-first-update-from-a-release-with-the-custom-resource) |
| [`config/model-capabilities.json`](../config/model-capabilities.json) | Checked-in, dated lane snapshot for a specific probe context |
| [`gateway/refresher/`](../gateway/refresher/) | Optional scheduled catalog probe, collapse guard, write of the served list, target refresh, and SNS diff |
| [`pipe/seed.py`](../pipe/seed.py) | Idempotent installation of runtime connections and pipe |
| [`pipe/gateway_anthropic_pipe.py`](../pipe/gateway_anthropic_pipe.py) | Claude discovery, OAuth lookup, Messages translation, invocation, streaming, tools, images, and usage normalization |

## Native model listing

For the two native connections, Open WebUI requests `.../v1/models` and includes
an `x-models-flavor` header. The gateway invokes its global REQUEST interceptor.
The interceptor matches the path, chooses the corresponding array, prefixes
each ID with the target name (`bedrock/`), and short-circuits with an OpenAI
model-list response. Other requests pass through in the base configuration.

Path matching is intentional because the gateway event representation does not
provide a dependable distinction for the original model-list method. Filtering
at REQUEST also avoids buffering or rewriting streamed model responses.

The snapshot narrows obvious API mismatches; it is not a permanent guarantee
that every listed model will succeed. Account authorization, regional catalog
changes, provider incidents, stale target routing, and probe heuristics can
still affect a request.

## Claude translation path

The manifold pipe:

- obtains the user's access token from Open WebUI's OAuth session manager;
- translates system prompts, text/images, tool definitions, tool calls/results,
  stop sequences, and supported generation parameters to Anthropic Messages;
- routes both streaming and non-streaming responses back into OpenAI-shaped
  objects Open WebUI understands; and
- emits normalized token usage when the provider supplies it.

By default, missing OAuth state returns an instruction to sign in with SSO.
Enabling `SIGV4_FALLBACK` changes the trust and attribution model, so treat it
as an explicit architecture decision rather than a login convenience.

## Operating the model catalog

### Manual snapshot refresh

Use the deployment account/region credentials and write the reviewed result to
the checked-in file:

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

The probe tries the supported candidate API paths for every available Mantle
catalog model. Only a successful response is treated as lane support; an
observed account gate excludes the model. A probe that ends in a timeout, a 429
or a 5xx decides nothing: that model keeps the lane membership it had (in the
snapshot file for this command, in the served list for the scheduled refresher)
and the run names it. With `--metering`, the served list is the snapshot in the
interceptor's package until a run of the refresher has written its row, and the
refresher compares against that same snapshot, so such a model keeps the
membership the snapshot gives it. That heuristic is useful evidence, not a
service-level guarantee.

### Scheduled refresh

Set these in `.env` before a full deployment:

```bash
ENABLE_MODEL_REFRESH=true
MODEL_REFRESH_RATE_HOURS=24
```

Then run `./deploy.sh` with the deployment's usual flags. The opt-in refresher:

1. probes the live Mantle catalog;
2. refuses a suspicious collapse of a previously populated lane;
3. writes the served capability list;
4. updates the target so connector routing can refresh; and
5. publishes a lane diff to the `ModelRefreshTopicArn` SNS topic, with the
   models whose probes got no answer (timeout, 429 or 5xx) and so kept their
   state. A run with such models and no diff still publishes their names.
   A run whose target update failed, or that found no target under the
   configured name, says so in the one notification it publishes: also when
   the list is unchanged and every probe answered, with the error and what to
   check.

With `--metering` the target is refreshed first, on every run: also when the
guard refuses, when the list is held and when the list could not be read.
Without it the order is as numbered, and a run the guard refuses refreshes no
target.

Where step 3 writes depends on the metering module:

| | Without `--metering` | With `--metering` |
|---|---|---|
| The served list | The `MODEL_CAPS` variable of the models filter | One row of the metering table, read by the interceptor; the snapshot in the interceptor's package while there is no valid row |
| What the refresher changes | That function's configuration | That row. It has no Lambda permission: it cannot change the interceptor's code, configuration, versions or `live` alias |
| What a deployment does to the list | Sets it back to the checked-in snapshot | Nothing: the row stays, and the snapshot is what is served without it |

With `--metering` the interceptor's code and configuration therefore change
only by a deployment, behind its CodeDeploy canary. A change of the list is not
a deployment and has no canary: it is checked for shape before it is written,
the collapse guard compares it with what is served, and an operator can put the
earlier list back and hold it there. [`METERING.md`](METERING.md#the-model-list-with-the-scheduled-refresher)
has the row, those commands and what to do after an upgrade.

It is off by default. Without `--metering`, a later CDK deployment starts from
the checked-in snapshot, so commit intentional probe results even when live
refresh is enabled; with `--metering` the snapshot is still what is served
whenever the row is absent, held without a list or not valid.

## Inference target lifecycle

The inference target is a resource of the gateway stack, of CloudFormation's
type `AWS::BedrockAgentCore::GatewayTarget` (`InferenceTarget` in
[`infra/lib/gateway-stack.ts`](../infra/lib/gateway-stack.ts)). It holds the
gateway, the name `bedrock`, the connector `bedrock-mantle`, the gateway's own
role as its only credential, and the description
`Inference target of <stack name>`. CloudFormation creates, updates, and
deletes it with the credentials of the deployment:

- **A change of the connector or the description** is one update in place.
  The target keeps its ID and is not `READY` for a few seconds.
- **A new gateway** (another logical ID) gets its target before the old target
  and the old gateway are deleted.
- **The name is not a setting.** The interceptors' `TARGET_PREFIX`, the
  refresher's `CONNECTOR_TARGET_NAME`, and the pipe's model prefix name
  `bedrock` too and would change with it.
- **A name that is in use** on the gateway fails the create (`AlreadyExists`),
  and the update rolls back with the other target untouched.

The model refresher updates the same target outside CloudFormation and sends
the description back unchanged.

### What the deploying role needs

The role CloudFormation deploys the gateway stack with (the CDK bootstrap's
execution role, unless you deploy with another) calls the service for the
target. It needs `bedrock-agentcore:CreateGatewayTarget` on the gateway, and
`bedrock-agentcore:GetGatewayTarget`, `UpdateGatewayTarget`, and
`DeleteGatewayTarget` on the gateway's targets. At each create and update the
service lists the connector's models with the gateway's role, which the stack
already allows. The stack adds no IAM statement for the target.

### The first update from a release with the custom resource

Earlier releases made the target with a custom resource (`MantleTarget`, the
function in [`gateway/provisioner/index.py`](../gateway/provisioner/index.py)).
A target's name is unique on its gateway, so the type cannot create `bedrock`
while that target has it. This release keeps the custom resource as the
hand-over: in one stack update it deletes its target, and `InferenceTarget`
then creates the new one. Both come after every other resource of the stack.

- **The gateway has no `READY` target for about 10 seconds** (measured: 10 s
  from the old target's deletion to the new one `READY`). Model requests
  through the gateway fail in that time. The gateway, its address, and the
  target's name do not change; the target's ID does.
- A later deployment of this release changes nothing on the target.
- **Do not replace the gateway in the same update.** The hand-over's function
  may delete targets of the stack's current gateway only, so it leaves the
  earlier target where it is, and the earlier gateway, which still has a
  target, is not deleted: the update completes, its cleanup reports
  `DELETE_FAILED` for the earlier gateway, and both stay until the target is
  deleted by hand. After the hand-over a gateway is replaced as described
  above: the hand-over resource then makes no call, at that update and when
  it is deleted (by the release that removes it, or with the stack), because
  its target is gone and its function may not call the earlier gateway.
- **An earlier release cannot be deployed over this one.** Its function
  finds the type's target under the name; the update fails and rolls back,
  and the type's target keeps serving.
- A new deployment, which never had the custom resource's target, makes one
  target, of the type.
- [`UPGRADE_RUNBOOK.md`](UPGRADE_RUNBOOK.md#the-inference-targets-hand-over)
  has the check to make before the upgrade, and why this release cannot be
  skipped.

### When the hand-over update fails

An update that fails before the hand-over (any other resource of the stack)
rolls back with the earlier target untouched. An update in which the type's
create is refused before a target is made (the deploying role is not allowed,
for one) rolls back too: the earlier release's function makes its target
again, and the gateway has been without one for about half a minute
(measured: 24 s and 28 s).

Two failures do not roll back. Both end with the gateway stack in
`UPDATE_ROLLBACK_FAILED`, and the failed resource is `MantleTarget`.

1. **The type's create leaves a target that is `FAILED`. The gateway has no
   serving target until you act.** `InferenceTarget` shows `CREATE_FAILED`
   with `NotStabilized`. CloudFormation keeps the failed target, and with it
   the name, until the end of the rollback, so the earlier release's function
   cannot make its target again.
2. **The update fails after the type's target is `READY`** (the update was
   canceled, for one). **That target keeps serving.** The earlier release's
   function finds the name in use.

In both, the status reason of `MantleTarget` (`UPDATE_FAILED`) is one of
these, by the release the stack had before:

```text
gateway <gateway id> already has a target named 'bedrock' (<target id>: connector '<connector>', credential providers ['GATEWAY_IAM_ROLE']) that this resource did not make; it was left as it is
```

```text
An error occurred (ConflictException) when calling the CreateGatewayTarget operation: A target with name 'bedrock' already exists in this gateway
```

To tell the two cases apart, read the target (`GATEWAY_ID` is the gateway
stack's `GatewayId` output; `GATEWAY_STACK` below is that stack's name,
`OpenWebUI-Gateway` unless the deployment names an environment):

```bash
aws bedrock-agentcore-control list-gateway-targets --gateway-identifier GATEWAY_ID
```

**The way out is the same for both:** continue the rollback without the
hand-over resource, then deploy this release, or a later one, again.

```bash
aws cloudformation continue-update-rollback \
  --stack-name GATEWAY_STACK --resources-to-skip MantleTarget
# when the stack is UPDATE_ROLLBACK_COMPLETE:
./deploy.sh --profile YOUR_PROFILE --region us-east-1   # with the flags of the deployment
```

- The end of the rollback deletes the type's target. From then until the new
  deployment's target is `READY` the gateway has none: 49 seconds, measured
  with the deployment started at once, when the target was serving. In the
  first case the gateway has been without a target since the hand-over; the
  measured run was 2 minutes 31 seconds in all.
- **Deploy this release or a later one, not the earlier one.** After the skip
  the stack is the earlier release's without a target, and a deployment of
  that release makes none: its function makes no call when its properties did
  not change.
- Find the cause of the first failure in the stack events before you deploy
  again; in the first case it is in the target's `statusReasons`.

## Optional metering interceptor

`./deploy.sh --metering` replaces the base models-only handler with the metering
interceptor behind a versioned `live` alias and CodeDeploy canary. Model-list
behavior remains (the list comes from the interceptor's package or, with the
scheduled refresher, from its row of the metering table; never from the
function's environment), while inference paths add per-user admission checks,
reservations, output clamps, and project/workspace headers. The rest of that
contract—including what ENFORCE refuses and what OBSERVE forwards—is owned by
[`METERING.md`](METERING.md).

## Constraints and non-claims

- The gateway validates user identity, but the gateway IAM role invokes Mantle.
- Native model lists are based on a snapshot or refresher output, not a live
  per-request capability test.
- Claude discovery is separate from native-lane listing and can surface a
  discovery-error pseudo-model if its catalog request fails.
- The checked-in snapshot is region/account specific; GatewayStack does not
  reject a different deployment region automatically.
- `SIGV4_FALLBACK` trades away per-user attribution and bypasses the gateway,
  its group check included.
- The gateway's group check reads the token, not the application's role: an
  account with a role in the application and no permitted Cognito group gets
  no model
  ([deployment guide](AWS_DEPLOYMENT_GUIDE.md#4-review-registration-and-groups)).
- AgentCore Policy, Guardrails, and custom per-model authorization are not part
  of the deployed default.
- `bedrock-mantle:*` remains broad on the gateway execution role because the
  connector's service authorization surface does not offer narrower resources
  in this implementation.
- Availability of AgentCore, Mantle APIs, and individual models changes. Verify
  the target account and region rather than relying on model counts in prose.

## Troubleshooting

### Native lane is empty

1. Confirm the seeder completed in `/ecs/open-webui` logs.
2. Confirm `gw`/`gwr` connection rows exist in Open WebUI.
3. Check that the expected IDs are in `config/model-capabilities.json` for the
   target region/account, or, with `--metering` and the scheduled refresher,
   in its row of the metering table
   ([how to read it](METERING.md#read-put-back-hold-release)).
4. Inspect interceptor logs for the model-list path and flavor header.

### Claude lane is empty or shows a discovery error

The pipe reads Mantle directly with the Fargate task role for discovery. Check
its task-role permissions, region, egress, and ECS logs. An empty result can be
a valid regional catalog result.

### Model lists but invocation fails

A listed model can still be unavailable to the account or stale in connector
routing. Run the probe in the deployment context, inspect the specific Mantle
response, and either redeploy/update the target or remove the model from the
snapshot until the discrepancy is understood.

### User is told to sign in with SSO

The Claude pipe could not find a usable OAuth session and shared-role fallback
is off. Sign in through Cognito. Enable fallback only if shared-role inference
is acceptable for the deployment.

## Related guidance

- [Deployment and troubleshooting](AWS_DEPLOYMENT_GUIDE.md)
- [Consumption governance](METERING.md)
- [Open WebUI upgrade runbook](UPGRADE_RUNBOOK.md)
- [Cost planning](COSTS.md)
