# Metering, consumption governance, and quotas

[Documentation home](README.md) · [Architecture](GATEWAY_INTEGRATION_GUIDE.md) ·
[Deployment guide](AWS_DEPLOYMENT_GUIDE.md) · [Cost planning](COSTS.md)

The opt-in metering module adds a user-aware consumption control plane around
the unmodified Open WebUI application. It can answer three operational
questions the base sample cannot answer by itself:

1. What token usage and estimated model cost did Open WebUI persist for each
   Cognito user?
2. Should the next request be admitted under that user's monthly USD and RPM
   policy?
3. Which gateway-available models are missing a defensible price, and what
   accounting or capture paths are unhealthy?

Enable it with `./deploy.sh --metering`. It is off by default.

> [!IMPORTANT]
> This module is a **governance sample**, not an exact billing system or an
> unconditional cost ceiling. In ENFORCE mode (the deploy default) an inference
> request that cannot be metered is refused, so the metering table and the
> user pool's signing-key URL must be reachable before traffic arrives. With
> the module on, the gateway's inference endpoint serves the three metered
> paths and the model list; in ENFORCE a request on any other path is refused
> ([what that changes for a deployment already in use](#a-path-outside-the-metered-lanes)).
> OBSERVE mode is the availability-first setting: it never refuses. Read the
> enforcement contract and failure posture below before relying on a quota.

## Is this module a fit?

Use it to evaluate:

- per-Cognito-subject monthly USD and request-rate controls at the inference
  boundary;
- pre-request reservations followed by provider-usage settlement;
- an append-only usage ledger and user counters;
- best-effort team allocation through Bedrock Project/workspace headers;
- a single pricing store refreshed from the AWS Price List plus operator
  overrides;
- proactive gateway↔pricing coverage and operational alarms; and
- separate admin and self-service Cloudscape views.

Do **not** treat it as:

- a monthly or daily token-quota engine;
- enforced group/team quota policy;
- a zero-overshoot hard limit (a request that fits is admitted whole, so the
  counter can pass the limit by one request's estimate, whether the requests
  differ or one body is sent again and again);
- mid-stream cutoff;
- guaranteed capture for every model/API/upstream release;
- durable billing for direct-to-gateway callers under the default refund mode;
- exact deployment-scoped invoice reconciliation; or
- a reason to call the sample production-ready.

## Lifecycle

![Optional metering lifecycle showing real-time admission, asynchronous settlement, pricing coverage, estimate recovery, operator controls, and assurance signals.](images/metering-flow-light.svg#gh-light-mode-only)
![Optional metering lifecycle showing real-time admission, asynchronous settlement, pricing coverage, estimate recovery, operator controls, and assurance signals.](images/metering-flow-dark.svg#gh-dark-mode-only)

The editable source is [`diagrams/metering-flow.mmd`](diagrams/metering-flow.mmd).
This is a mechanism sequence; the canonical system topology remains in the
[gateway guide](GATEWAY_INTEGRATION_GUIDE.md#canonical-architecture).

## Enforcement contract

### Scope and policy precedence

Admission keys usage by Cognito `sub` and UTC calendar month. The effective
policy is:

1. `USER#<sub>` policy, when present;
2. explicit `DEFAULT` policy, when present; or
3. deployment defaults.

Group policies and group counters are stored and displayed as advisory team
ceilings. The gateway admission path does not read them.

Default interceptor values are:

| Control | Default | Semantics |
|---|---:|---|
| Hard limit | USD 5 per user/month | A request is denied when previously recorded `used_usd + max(est_usd, 0)` is already at or above the limit. The check and the request's own estimate are one write, so of requests that arrive together only those that find room are admitted. Every admitted request holds an estimate of its own, a body the same user sends again included, so the counter can pass the limit by at most one request's estimate, with the request rate on or disabled. |
| Soft limit | USD 4 | The seeded Open WebUI filter can show a throttled warning toast from the user's counter snapshot. |
| Request rate | 30 requests/minute | Per-user UTC-minute bucket. The bucket is counted only while it is under the rate, in the same write as the estimate: requests that arrive together cannot pass it. |
| Output clamp | 8,192 tokens | Applied to the lane's output-token field (`max_tokens`; `max_output_tokens` on Responses) before forwarding. An absent or `null` field is set to the clamp and a larger value is lowered to it. A whole number written as `256.0` is forwarded as `256`. A value that is not a positive integer is refused (`output_tokens` below). The estimate is priced at the value that is forwarded. |
| Store-degradation grace | 10 requests per user, per container, per 5-minute window | While the quota store fails (the read, or the admission write for a cause that is not one of its own conditions or a conflict with another write), each Lambda container forwards this many requests per user and window, without an estimate (after a failed write, with the clamp, the usage option and the attribution header of an admitted request). In ENFORCE mode it then answers 503 until its window resets. The count is per container: every concurrent container has its own, so scale-out multiplies it. `GRACE_REQUESTS=0` means no grace. |

A hard limit or a request rate of 0 means no limit: that check is off. The
admin API accepts 0 and refuses a negative value; enforcement reads a stored
value that is not above 0 as no limit.

### What happens before a request

For a parseable inference request with a locally verified Cognito subject, the
interceptor:

1. reads the lane from the path, once: the query string, a fragment, white
   space around the path, trailing slashes and letter case do not change it,
   and every later choice (output-token field, `include_usage`, attribution
   header, the estimate's lane) uses that lane;
2. checks the lane's output-token field (a value that is not a positive integer
   is refused before anything is read);
3. performs one strongly consistent batch read for the user counter and the
   user and default policies;
4. estimates input tokens from serialized request bytes and output tokens from
   the clamped request limit, at the current model rates from DynamoDB;
5. admits and reserves in one DynamoDB transaction: the request's own OPEN
   estimate (new key only), the counter plus the estimate (only if recorded spend is what
   was read and the open estimates leave room under the hard limit) and the
   RPM bucket plus one (only while it is under the rate). All three are
   written, or none; and
6. injects the lane-appropriate Bedrock Project/workspace header when a project
   mapping exists.

The decision uses what is **already recorded**: a request that crosses the
limit is admitted, and the next request sees the updated counter and is
denied. Requests that arrive together are decided one after another by the
store, so those that find no room, or no place in the minute's bucket, get the
429. The overshoot is at most one request's estimate, for distinct bodies and
for one body sent again alike (below). The estimate is conservative
bookkeeping, not provider tokenization.

When another write to the same counter (another admission, a settlement, the
sweeper) gets in between, the transaction is tried again on the counter as it
then is, up to 8 times in all, with a short random wait after a transaction
conflict. A request still contended after the last try is refused with 429
(`contention` below) and nothing is written: it is the user's own traffic that
kept the counter busy, so it gets no store-degradation grace.

The counter's other writers are refused the same way while a transaction holds
it, and none of them reads that as a failure of the store on the first
refusal: the reset, the block canary's pin of its own counter and the debit
function's threshold stamp try again up to five times in all after a short
random wait (a stamp still refused is left to that user's next settlement), a
settlement fails its invocation so that Lambda sends the event again, and the
sweeper leaves the estimate OPEN for its next run.

Each admission reserves for itself. The estimate row's key is made at random
for the request (128 bits, once per invocation of the function) and is not
derived from the request, so no request is forwarded on another's estimate. A
user who sends the same body again, in the same minute or after the first
call has settled, is admitted like any other request: a row of their own, one
more estimate on the counter and one more in the bucket, or the 429 when the
counter is at the limit or the bucket full. The bound for a repeated body is
therefore the bound for distinct bodies, one request's estimate over the hard
limit, and it does not depend on the request rate: it holds with `rpm_limit`
at 0.

The gateway may run the interceptor a second time for one request (AWS asks
that an interceptor be idempotent because the gateway "may retry on
failures"), and the event it sends carries no identifier of the request, so a
retry cannot be told from the caller sending the same body again. A retry
therefore reserves again, under the same conditions: it is refused if the
first run's estimate brought the counter to the limit or filled the bucket,
and otherwise leaves a second OPEN estimate for one model call. That call's
usage event closes the oldest OPEN estimate of the user and model; the other
is closed by the first sweeper run after it is 15 minutes old, unless a later
usage event of that user and model has closed it first. While that user's calls on the model
keep settling inside that time, each closes the oldest estimate, and one
estimate more than the calls in flight stays on the counter, as for
[a turn with tool calls](#settlement). With `refund` (what the stack
deploys) the sweeper takes it off the counter and nothing is charged for it.
In `settle` mode it is debited at the estimate, like
[any estimate with no usage event](#orphaned-estimates-and-direct-callers):
a gateway retry then costs the user one estimate in addition to the call's
usage.

The admission path makes two DynamoDB calls for an admitted request (the read
and the transaction), a repeat and a gateway retry included, and one more for
each further try. In OBSERVE mode a request that ENFORCE would refuse at the write is
written with a second transaction. The price rows are a third read once per model and container every five
minutes. A transactional write costs twice the write units of a plain one, and
a strongly consistent read twice the read units.

In ENFORCE mode, a quota or rate deny returns HTTP 429 with an OpenAI-shaped
JSON error. The live block canary verifies the transport-level Chat Completions response. This
repository does not contain browser automation proving the exact presentation
for every Open WebUI release and all three lanes.

### A request that cannot be metered

On the three inference paths (`/chat/completions`, `/responses`, `/messages`),
ENFORCE mode forwards a request only after the steps above, with its estimate
written; the one exception is the store-degradation grace in the limits table.
One that cannot be metered is refused with an OpenAI-shaped JSON error, and
so is a request on a path that is none of the three and is not the model list
(`path` below). Only `quota`, `rate` and `contention` are answered 429; of the
other answers only `path`, `body` and `output_tokens` say what was wrong with
the request. The cause is the `Reason`
dimension of the `Metering/DenyDecisions` metric (with `Mode`) and the `reason`
field of the interceptor's decision log line.

| `Reason` | When | Answer in ENFORCE |
|---|---|---|
| `quota` | Recorded spend is at or above the hard limit | 429 `quota_exceeded` |
| `rate` | The minute's requests are at or above the RPM limit | 429 `rate_limit_exceeded`, `Retry-After: 60` |
| `contention` | Other writes to the user's counter got ahead of every try of the admission (many requests of one user at once), or a row already stood under the request's estimate key at every try | 429 `too_many_concurrent_requests`, `Retry-After: 1` |
| `no_token` | The request reaches the interceptor without a bearer token | 401 `subject_not_verified` |
| `token_unverified` | The token's signature, key ID, algorithm, or expiry does not verify against the pool's keys | 401 `subject_not_verified` |
| `no_subject` | The token verifies and has no `sub` claim | 401 `subject_not_verified` |
| `no_key_url` | The interceptor has no `JWKS_URL` | 503 `metering_unavailable`, `Retry-After: 60` |
| `key_fetch` | The signing keys were needed and could not be read from `JWKS_URL` | 503 `metering_unavailable`, `Retry-After: 60` |
| `no_table` | The interceptor has no `TABLE` | 503 `metering_unavailable`, `Retry-After: 60` |
| `store` | The read of the quota state, or the admission write, fails for a cause that is not one of its own conditions or a conflict with another write, and the container's grace for that user is spent | 503 `metering_unavailable`, `Retry-After: 60` |
| `path` | The path names none of the three inference paths and is not the model list. Decided before the token, the body or the table is read | 404 `unsupported_path` (an MCP request: a JSON-RPC error, see below) |
| `body` | The body is absent or is not a JSON object | 400 `invalid_request_body` |
| `output_tokens` | The lane's output-token field is present and is not a positive integer (negative, zero, a fraction, text, a boolean, a list) | 400 `invalid_output_tokens` |
| `internal` | Any other error in the interceptor (a stored policy value or a request field it cannot use, for example), or an event it cannot read | 500 `internal_error`, one fixed body with no error text |

The model list (a path ending in `/models`) is answered by the interceptor
itself in both modes: it needs none of the above, is never refused for a
quota or a missing token, and is not forwarded to a target. If the interceptor
fails while making the list, the answer is the 500 of `internal` in both
modes.

#### A path outside the metered lanes

A path is read the same way for all of this: without its query string and
fragment, without trailing slashes, in any letter case, by how it ends. What
ends in `/chat/completions`, `/responses` or `/messages` is metered; what ends
in `/models` is the model list; everything else is `path`, an event that
carries no path included. The rule is written
from what the module meters, not from a list of other paths: a request it has
no estimate, counter or price for is not sent to a model under ENFORCE.

**An MCP request.** The interceptor is the gateway's one request interceptor,
and the sample adds no MCP target to the gateway. If you add one, the gateway
hands each MCP request (`POST /mcp`) to the interceptor too. It is on no
metered lane, so it is decided as `path` and counted like any other, with
`/mcp` as the path of its decision line; the answer is in the form the gateway
takes for an MCP request:

| Mode | What an MCP request gets |
|---|---|
| OBSERVE | Passed on to the gateway's MCP targets unchanged. |
| ENFORCE | Not passed on. The caller gets a JSON-RPC error response with the request's `id` (HTTP status 200, error code `-32600`, the `unsupported_path` message, and under `error.data` the `type` `invalid_request_error` and the `code` `unsupported_path`). The `id` is `null` for a request that carries none: a notification, or a batch, which gets one error. |
| Module off (the default) | Passed on unchanged by the base interceptor. |

An interceptor error on an MCP request is answered in the same form: `path`
as above, or, if that cannot be made either, a JSON-RPC error with code
`-32603` and the fixed `internal_error` text in ENFORCE, and the request
passed on in OBSERVE. If the gateway also calls the interceptor for the
response, the response is passed on unchanged in both modes.

The module does not meter tool calls. A deployment that wants MCP tools while
ENFORCE is on puts them on a gateway of their own, without this interceptor.

What the sample itself sends is inside that: Open WebUI's two connections
(`/v1/models`, `/v1/chat/completions`, `/v1/responses`), the Anthropic pipe
(`/v1/messages`), the block canary (`/v1/chat/completions`) and the served
canary (the lanes it is given, `/v1/chat/completions` and `/v1/responses`
unless set otherwise). The model refresher and the capture canary do not call
the gateway's inference endpoint.

**What changes for a deployment already in use.** A client of
your own that calls the gateway's inference endpoint on another path now gets 404
`unsupported_path` in ENFORCE. To see whether you have one before it is
refused, deploy with `--metering-mode observe` first: OBSERVE forwards those
requests as they came and counts each on `Metering/DenyDecisions` with `Mode` =
`OBSERVE` and `Reason` = `path`; the decision log line carries the path as it
was received, up to 200 characters. A
count of zero over a period that covers your clients' normal use means ENFORCE
refuses nothing of theirs for this reason. With the module off (the default)
nothing changes: the gateway's base interceptor is not touched.

Before ENFORCE takes traffic, the metering table must exist and the interceptor
must be able to read the user pool's signing keys over HTTPS. The stacks this
sample deploys set both names; a deployment that changes them, removes the
table, or blocks the function's outbound access gets `no_table`, `store`, or
`key_fetch` refusals. There is no setting that keeps ENFORCE forwarding in
those states: use OBSERVE for that.

### The service tier a request is forwarded at

The module counts a call at the model's standard rate, so with the module on
a request is sent to the model asking for the standard service tier, whatever
tier its body asked for. This is a rewrite, never a refusal, and it is the
same in ENFORCE and OBSERVE: OBSERVE meters too, and the tier is what the call
is billed at.

On the three lanes the tier is asked for in the body field `service_tier`. A
request without the field is served at standard.

| Lane | Left as sent | Anything else in `service_tier` |
|---|---|---|
| `/chat/completions`, `/responses` | no field, or `default` | The field is taken out: `priority`, `flex`, `auto`, `scale`, `reserved`, `ultrafast`, a name the interceptor does not know, or a value that is not a name |
| `/messages` | no field, or `standard_only` | The field is taken out: `auto`, `priority`, `default` and the rest as above |

The field is taken out, not set to a standard name, because a request without
it is the one form every model on a lane accepts. `auto` is taken out too: it
leaves the tier to a setting outside the request. On the Messages lane the
endpoint served `auto` at standard and refused `priority` and `flex` when
this was measured (one Claude model, December 2026); the rewrite there means
such a request is answered at standard instead of refused.

The rewrite is made as soon as the lane is known, before the token is read,
on a body the interceptor can read as a JSON object. It therefore holds on
each way such a request is forwarded: admitted, forwarded by OBSERVE where
ENFORCE would refuse, and forwarded within the store-degradation grace. A
body that carries `service_tier` goes on serialized again from what the
interceptor read (the same JSON values; spacing and escapes can differ), with
the field once at most. Each request that asked for another tier is:

- logged by the interceptor as `{"decision": "tier_rewrite", "mode", "lane",
  "asked", "path"}` (`asked` is the value's first 40 characters, or the type
  of a value that is not text). The line has no subject, since it is written
  before the token is read; the `allow` line of an admitted request and the
  `quota` or `rate` line, which have the subject, carry `tier_asked`;
- counted on `Metering/TierRewrites` with the dimensions `Mode` and `Lane`,
  once per request that asked, whether it is then forwarded or refused. The
  metric is published only with its dimensions; it has no alarm and no
  dashboard line.

The reply names the tier it was served at (`service_tier`; on the Messages
lane `usage.service_tier`), so a client that asked for another tier reads
`default` or `standard` there.

**The gateway's role holds the same rule.** With the module on, the role the
gateway calls the model endpoint with carries a deny
(`StandardServiceTierOnly`) of `bedrock-mantle:CreateInference` where the
condition key `bedrock-mantle:ServiceTier` is present and is not `default`. A
request that names no tier, or `default`, was not matched when this was
measured, and neither was `auto` or the Messages lane's `standard_only`. One
that reached the model endpoint still asking for `priority` or `flex` is
answered 403 `access_denied` there; the interceptor's rewrite comes first, so
a client sees that only where OBSERVE forwards a request without the rewrite
(a body the interceptor cannot read as a JSON object, a path that names no
lane, or an error in the rewrite itself). The deny names "not `default`" and
no list of tiers, so a tier added later is covered. With the module off the
role has no such statement.

Not measured: an account that has bought reserved capacity. Where the
condition key holds `reserved` for a request that names no tier, the deny
matches every request. Before turning the module on in such an account, send
one request through the gateway and read the answer.

Headers and other fields: a tier or a latency setting sent as a header
(`X-Amzn-Bedrock-Service-Tier`, `X-Amzn-Bedrock-PerformanceConfig-Latency`)
or as the body's `performanceConfig` did not change the tier served on these
lanes when measured, and the Messages lane refused `speed` and
`inference_geo`; the interceptor leaves all of them as sent. The lifetime of a
prompt-cache write (`cache_control` with `ttl`) is forwarded as sent
([how a write is priced](#how-each-token-count-is-priced)).

**What changes for a deployment already in use.** With the module on, a
client that sets `service_tier` to `priority`, `flex` or another tier is now
served, and billed by AWS, at standard. To see whether you have such a client,
read `Metering/TierRewrites` or the `tier_rewrite` log lines. A deployment
that wants another tier for some traffic is outside what this module meters.
With the module off (the default) nothing changes: requests are forwarded
with the tier they ask for and the role is as it was.

### OBSERVE mode

ENFORCE is the metering default. To evaluate decisions without refusing any
request, use the supported deploy flag:

```bash
./deploy.sh --metering --metering-mode observe \
  --profile YOUR_PROFILE --region us-east-1
```

You can instead set `METERING_MODE=observe` in the ignored `.env` file and keep
using `./deploy.sh --metering`. OBSERVE still writes RPM and reservation state
for requests it can meter, including those ENFORCE would refuse for quota or
rate. Every decision ENFORCE would refuse on (each
`Reason` above) is logged, counted on `DenyDecisions` with `Mode=OBSERVE`, and
the request is forwarded; a request that could not be metered is forwarded
as it arrived, but for a
[service tier it asked for](#the-service-tier-a-request-is-forwarded-at) in a
body the interceptor can read. The accepted values are `enforce` and `observe`.

`deploy.sh` and the Gateway stack always set the function's `ENFORCE_MODE`.
The function refuses only when that variable is exactly `ENFORCE`; unset or
any other value behaves as OBSERVE.

### Legacy console-GSI upgrade

Fresh metering deployments create both console indexes in one pass. A metering
table created before the console indexes may require two CloudFormation updates
because DynamoDB permits one GSI addition per table update:

```bash
# First pass: add by-window only
./deploy.sh --metering --metering-gsi-phase 1 \
  --profile YOUR_PROFILE --region us-east-1

# After that update completes: add by-sub
./deploy.sh --metering \
  --profile YOUR_PROFILE --region us-east-1
```

Use this only after confirming the live table lacks both indexes. Do not leave
the phase-1 flag in routine deploy configuration.

## Usage capture and settlement

When metering is enabled, the Compute stack delivers and seeds
[`pipe/metering_filter.py`](../pipe/metering_filter.py). It is a global Open
WebUI filter with two fail-soft hooks:

- **inlet:** reads the user's counter for a rate-limited soft-limit warning
  and, from filter 1.5.0, keeps a router model's choice for the outlet
  (below; from 1.6.0 also the chosen model's base model, by its id);
- **outlet:** reads normalized usage persisted on the latest assistant message
  and emits one EventBridge usage event.
  From filter 1.6.0 a reply through a workspace model (**Workspace →
  Models**: a name, a prompt and settings on top of a base model, made by
  an administrator or by a person the administrator lets make them) is
  sent under its base model. Open WebUI calls the connection with the base
  model's id, so that is the model the interceptor admitted: the reply is
  charged at the base model's price, settles the estimate held for it and
  counts toward the person's limit as a chat with the base model does. The
  event carries the workspace model's own id beside it as
  `workspace_model`, and the debit function writes it on the ledger row
  under the same name (at most 256 characters), so the ledger says which
  workspace model was picked; it is a name its maker chose, and nothing
  is priced, grouped or limited by it. The outlet reads the base from the
  record Open WebUI hands it (`info.base_model_id`; run on v0.14.0 in a
  saved chat, a temporary chat and a call not made from a chat, streamed
  and not). A filter before 1.6.0 sent such a reply under the workspace
  model's id: an unpriced record at USD 0, the estimate left to the
  sweeper, and the alarm `open-webui-metering-unpriced-model`. A workspace
  model on a model that has no price (a connection of your own that is
  not the sample's gateway) is an unpriced record under that base model,
  as a chat with the base model is.
  From filter 1.5.0 a reply through a router model (**Admin Panel → Settings
  → Models**: a model that passes each chat to one of several) is sent under
  the model the router chose, the one that was called: that model's price,
  and its admission estimate settled. Open WebUI (v0.14.0) hands the outlet
  the router's id and record, not the chosen model's. The outlet reads the
  id of the model that was called from its own metadata (`model_id`). The
  inlet of the same turn is given the choice as `selected_model_id` and
  keeps it in the task's memory for the outlet: up to 4,096 turns at once,
  the oldest dropped first. The outlet uses what was kept only where its
  metadata names no other model than the router. From filter 1.6.0 the
  inlet, which is also given the chosen model's record (it says what a
  workspace model is built on), keeps that model's base model with the
  choice, and under the chosen model's id (up to
  4,096 ids, the oldest dropped first, each used for an hour after it was
  read, since a workspace model can be given another base model), which
  serves a call with no message id (one not made from a chat), a turn
  whose choice was dropped and a reply for which another model was kept
  than the one its metadata names. A workspace model a router chose is so
  sent under its base model, with `workspace_model`. Where no inlet of the
  task read the chosen model's record within the hour (a reply whose usage
  reaches a task other than the one that took the request, an id dropped
  from the 4,096, or an Open WebUI whose inlet is not handed that record),
  the reply is sent under the chosen model's id, with one warning line
  (`a reply through a router model whose chosen model's record no inlet
  of this task kept`): a workspace model is then an unpriced record under
  its own id.
  A reply that reaches another task than the one that took its request
  within the hour after that task read the model, and after the model was
  given another base model, is sent under the base that task read.
  A workspace model whose base model is itself a workspace model or a
  router is sent under that base's id, one step and no further; whether
  Open WebUI serves such a model was not run.
  Where neither the metadata nor the inlet names the
  model, an Open WebUI that no longer gives it under these names, the event
  is sent under the router's id with one warning line (`a reply through a
  router model whose choice the outlet was not given`). A router's id has no
  price, so such a reply is an unpriced record at USD 0 and raises
  `<prefix>open-webui-metering-unpriced-model`. A filter before 1.5.0 sent every
  reply through a router so.

Neither hook holds Open WebUI's event loop: each AWS call runs in a worker
thread of the filter's own (four for events, two for the counter read, apart
from the pool the application uses), on a client that makes one attempt with
a 2-second connect and a 5-second read timeout. The inlet waits at most `WARN_READ_TIMEOUT_SECONDS`
(2) for the counter and then lets the turn go on without a warning; after a
read that failed it does not read again for a minute. The outlet builds the
event and returns: the chat turn never waits for EventBridge.

The event is sent by a task of its own. A failed send (the call, or the entry
in an accepted call) is repeated with a doubling, jittered wait, at most
`USAGE_EVENT_ATTEMPTS` (4) times and with no attempt starting later than
`USAGE_EVENT_DEADLINE_SECONDS` (20) after the first. A refusal EventBridge
would repeat (no grant, no such bus, a malformed entry) is not retried. An
event that is still undelivered is written to the application log on one
line, at ERROR:

```text
METERING_USAGE_DROP {"attempts":4,"detail":{...},"reason":"InternalFailure"}
```

`detail` is the event's detail as it was sent: the user's subject and Open
WebUI ids, group names, the model, for a workspace model its id
(`workspace_model`, a name its maker chose), the chat, message and response ids, the
token counts, their `usage_scope` and the event time. It holds no prompt, no reply and no email
address. `reason` is an error code or class name, never a message; `Backlog`
means 200 sends were already waiting, `Deadline` that a send waited for
a worker thread until after its deadline, and `Cancelled` that the server
stopped during the retry (the last call may have been accepted). There is no queue
between the filter and the bus: a task killed without a clean stop inside
those 20 seconds loses its event with no line, and the reservation is then
closed by the sweeper like any other request with no usage event.
[Send a dropped usage event again](#send-a-dropped-usage-event-again) is the
replay.

The seeder installs the filter's code when a task starts, so a deployment
runs a changed filter only after the Compute stack has been deployed with it
and its tasks replaced. The seeder's log line `filter content sha256=` is the
hash of the file it installed (`sha256sum pipe/metering_filter.py`); the
valves an administrator set are kept, and the ones this version adds take
their defaults.

The interceptor forces `stream_options.include_usage=true` only for streamed
Chat Completions. Responses and Messages depend on provider/Open WebUI usage
normalization. If no nonzero usage is persisted, the outlet emits nothing.

### What the usage of a message holds

A turn can make several model calls: one per round of tool calls, and one
more each time a reply is continued on the same message. Open WebUI stores
one usage on the message, and what it holds depends on the release:

| Open WebUI | Turn with tool calls | Reply continued on the same message |
|---|---|---|
| before 0.10.0 | the last call's counts | the continuation's last call |
| 0.10.0 to 0.12.4 | the sum of the turn's calls | the sum of the continuation's calls |
| 0.12.5 and later | the sum of the turn's calls | the sum of every call made under the message |

The sums are in `input_tokens` and `output_tokens`. In 0.10.x
`prompt_tokens` and `completion_tokens` hold the same sums; from 0.11.0 they
hold the last call's counts only. So the filter (1.2.0 and later) reads the
summed names, each count by itself, and uses the other name only where the
summed one is absent; filter 1.1.0 read the others first and so, from 0.11.0,
charged a turn with tool calls for its last call. Before 0.10.0 the stored usage is the
last call's whichever name is read: the earlier calls of such a turn are not
in any usage event.

The event says which of the two sums it carries in `usage_scope`: `message`
from Open WebUI 0.12.5, `turn` before it. The filter reads the version from
Open WebUI once; a version it cannot read is taken as `message`, with one
warning line in the application log. If that happens on a release before
0.12.5, a continued reply is charged only for what its counts exceed the
earlier ones by, which is too little: act on that line.

A reply the user stops sends no usage event: the outlet does not run. From
0.12.5 the calls that finished before the stop are stored on the message, so
they are in the message's next event if the reply is continued; a stopped
reply that is never continued is closed by the sweeper like any other request
with no usage event.

### How each token count is priced

A usage event holds four counts. `input_tokens` is the whole input of the
calls it sums. Two parts of it have rates of their own: `cached_tokens`, the
tokens read from a prompt cache, and `cache_write_tokens`, the tokens written
to one. `output_tokens` is the output.

| Count | Catalog rate | Where a row has no such rate |
|---|---|---|
| Input less the reads and the writes | `input` | The model is unpriced |
| Cache reads (`cached_tokens`) | `cache_read` | `input` |
| Cache writes (`cache_write_tokens`) | `cache_write_5m` for a Claude model (a catalog id that starts with `anthropic.`), `cache_write_30m` for any other | `cache_write`, the write rate without a lifetime, then `input` |
| Output | `output` | The model is unpriced |

A cache rate is looked up only for an event that holds that count. A cache
count charged at the `input` rate sets `rate_fallback` on the ledger row, as
a rate taken from another tier or routing does; a write charged at the rate
without a lifetime does not, since that is the rate the catalog holds for it.
An operator override is followed before the published rates. A cache count
the override does not name is charged at the override's `cache_write` where
it is a write and the override sets one, otherwise at the override's `input`
where it sets one (flagged `rate_fallback`): the published cache rates are
not mixed into a model whose input rate the operator set. With neither, the
published rate applies. The row's `price_source` is that of its input and
output rates.

The ledger row keeps the whole input in `tokens_in`, the reads in
`tokens_cached` and the writes in `tokens_cache_write`, with `rate_in`,
`rate_out` and, for a count the row charged, `rate_cache_read` and
`rate_cache_write`. The monthly counter's input count stays the whole input.
A reply through a workspace model has the workspace model's id on its row as
`workspace_model` (filter 1.6.0 and later); every other row has no such
attribute.

An event whose reads and writes together exceed its input cannot be split.
Its whole input is charged at the `input` rate, its row holds no cache count,
and the debit function logs one line that starts `cache counts exceed the
input`.

Where the filter takes the counts from:

- Chat Completions and Responses report the cache counts inside the input,
  in `prompt_tokens_details` or `input_tokens_details` (Open WebUI copies the
  second to the first, and adds the maps up over the calls of a turn). The
  filter takes the larger of the two for each count, never their sum.
- The Messages API reports them beside the input
  (`cache_read_input_tokens`, `cache_creation_input_tokens`). The Claude pipe
  (1.1.0 and later) hands Open WebUI the whole input with both counts in
  `prompt_tokens_details`, taken from the stream's `message_delta` where it
  holds them and from `message_start` otherwise. For a usage that still
  carries the Messages names and no cache count in either map, the filter
  adds them to the input, so the event is whole either way.

From which version:

- Cache reads are priced from the debit function released with filter 1.3.0
  and pipe 1.1.0, whatever filter sent the event: every filter sends
  `cached_tokens`. Before it, the whole input was charged at the `input`
  rate. One exception: a filter before 1.3.0 sent the reads of a usage in
  the Messages names beside the input, not inside it, so such an event (a
  dropped one sent again, a ledger row of before) is read as holding less
  plain input than it had. The Claude pipe before 1.1.0 reported no cache
  count, so no reply through this sample's lanes is such an event.
- Cache writes are priced once the filter is 1.3.0 as well, which is the
  first to send `cache_write_tokens`. An event of an earlier filter holds no
  write count, and its writes are charged at the `input` rate, inside the
  input.
- A Claude reply holds cache counts once the pipe is 1.1.0. Earlier pipes
  dropped them and reported the input without them. The pipe does not ask
  for caching: it sends no `cache_control`, so a Claude request through it
  reads and writes no cache today.
- Nothing is recomputed. A ledger row of before has no `tokens_cache_write`
  and no cache rate, and its `tokens_cached` was charged at the `input` rate.

Not measured on a deployment:

- where `cache_write_tokens` sits in the usage of Chat Completions on the
  endpoint. The filter reads it from the details maps, which is where the
  Responses API documents it;
- whether GPT-5.4 and GPT-5.5 report `cached_tokens` above zero through the
  gateway; and
- whether the open-weight models of the Chat Completions lane report cached
  tokens at all.

A model that reports no cache count is charged as before: its whole input at
the `input` rate.

### Settlement

The debit Lambda prices the event and attempts one DynamoDB transaction that:

- inserts the idempotency row `IDEM#<idempotency key>` (for a `message` sum
  it updates the record of what is charged instead, described below);
- inserts a unique `LEDGER#<day>` row;
- adds actual USD/input/output/request counts to the monthly user counter;
- subtracts the matched reservation from the counter that holds it, the one
  of the month the estimate was admitted in (the same counter, except for a
  reply that ends in the month after its request); and
- changes the matched estimate from OPEN to SETTLED.

For an event that is not a `message` sum, provider response ID is the
preferred idempotency input. The idempotency row does not hold the event time, so a second delivery of the same usage is one
debit even when it carries another time; it expires with its ledger row. A
response ID is the whole key. Any other key (chat and message ID, estimate key,
or subject and event time) is extended with the event's input and output token
counts, because two model calls can share it: a reply continued on the same
message is a second call under the same message ID, and it is a debit of its
own that consumes its own estimate. Duplicates are counted (`DuplicateSettles`)
and write nothing; a duplicate response ID whose token counts differ from the
settled row is also counted in `DuplicateSettleMismatch`, and the first debit
stands. A debit settled before the idempotency row existed is recognised only
when its redelivery carries the same event time.

That is how an event is settled whose `usage_scope` is `turn` or absent, or
that has no chat ID or no message ID: an event from Open WebUI before 0.12.5,
a canary's event, an event of filter 1.1.0 or earlier, a line filter 1.1.0
dropped and you send again. Its counts are the charge (the capture canary's
event is settled the same way and charged nothing:
[what each canary leaves in the books](#what-each-canary-leaves-in-the-books)).

An event with `usage_scope` `message` and a chat and message ID is a running
sum, and is settled against a record of what has been charged for it,
`DEBITED#<digest>`, instead of an idempotency row; its response ID is not
used. The record is one per subject, chat ID, message ID, canonical model and
routing, and holds the input, output, cache-read and cache-write token counts
charged so far.
For each count the charge is the event's sum less the record, never below
zero, and the record becomes the larger of the two. The reads and the writes
are parts of the input: of the input now due, the reads take their own
difference, the writes theirs from what is left, and the rest is charged at
the `input` rate, so no event is charged more input than its sum adds. So a reply of 1000/400
continued by a call of 1450/250 is two events, 1000/400 and 2450/650, and two
ledger rows, 1000/400 and 1450/250. A ledger row of a sum has
`usage_scope` `message`; its token counts and USD are what that one debit
charged, and `sum_in` and `sum_out` are the message's sums once it was
charged. Its sort key is `<time>#sum#<digest>#<sum_in>#<sum_out>`; the chat
and message ID are on the record. An
event with nothing left to charge (the same event again, a redrive, or an
event that arrives after a later one of its message) is counted in
`DuplicateSettles`, writes nothing and consumes no estimate. The record is
written in the debit's transaction on the condition that it is still what the
charge was computed from: of two events of one message settled at the same
moment one is refused, reads the record again and charges what is left
(`MessageSumRaces`); after five such rounds the invocation fails and the event
is retried. The record expires with the ledger rows, about 15 months after
the message's last debit.

Because the record is per model, a reply continued under another model, or
under the same model with another routing prefix, is charged for the whole
sum at that model's rate, the earlier calls included.

A turn with tool calls passes admission once per model call, so it holds one
estimate per call. Its one usage event closes the oldest of them; the sweeper
closes the others (refunded, or in `settle` mode debited in addition to the
usage, as for [any estimate with no usage event](#orphaned-estimates-and-direct-callers)).

A record written before cache counts were priced is read as it is: it holds
the reads the earlier events named and no writes. A reply continued after the
upgrade is charged only its further tokens, each at its rate; what the record
holds was charged at the `input` rate and stays so.

Nothing is recomputed for requests settled earlier. A reply that was settled
without a record and is continued once events are `message` sums is charged
whole, so its earlier calls are charged once more. That is a reply settled
before filter 1.2.0 was installed on Open WebUI 0.12.5 or later, or settled
on a release before 0.12.5 and continued after the upgrade to it. On a
release before 0.12.5 installing filter 1.2.0 changes no continued reply's
charge.

Estimate matching uses the oldest OPEN estimate for the same subject and
canonical model. All OPEN estimates share one index partition, so the lookup
reads it page by page until it finds a match or the partition ends, for at most
`ESTIMATE_LOOKUP_MAX_PAGES` pages (default 10, about 1 MB each). When that
bound stops a lookup, `EstimateLookupTruncated` is emitted, the usage still
lands, and the reservation waits for the sweeper (which refunds it, or in
`settle` mode debits it in addition to the usage). Concurrent requests can
associate an event with the wrong same-model estimate even though the actual
usage still lands once.

A model with no price row settles at $0 and is flagged unpriced. A price read
that fails is different: it is not cached, the invocation fails, and after the
retries the event is kept in the debit DLQ, whose alarm fires. Nothing is
settled at $0 because the catalog could not be read.

Ledger rows expire after roughly 15 months. User counters and policies do not
use the same TTL. Resetting a counter does not delete ledger history; it is an
enforcement reset, not an accounting correction. It sets the recorded spend of
that user and month to 0 and closes the user's OPEN estimates of that month in
the state `RESET`, taking each one off the counter in the same write. The
sweeper and the debit function act only on OPEN estimates, so a request that
was under way at the reset is debited at its actual cost when its usage event
arrives and its estimate is not subtracted a second time
([Counter reset](#counter-reset)).

## Orphaned estimates and direct callers

A five-minute sweeper looks for OPEN estimates older than 15 minutes:

- **`refund` (deployed default):** close as REFUNDED and subtract the estimate;
- **`settle`:** close at the estimate and create an estimate-based ledger row.

An estimate that a settlement or a reset closed first is skipped. One whose
write DynamoDB cancelled because another write held the estimate or its
counter is not closed: it stays OPEN and the next run takes it. `SweptEstimates`
and `SweptEstimateUSD` count only what the sweeper closed itself. In `settle`
mode the ledger row is dated by the estimate (its `created_at`), not by the
sweep, so an estimate made in a month's last minutes and swept in the next
month is in the same month on the ledger, on the user counter and on the group
counter.

An estimate whose write DynamoDB cancels for any other cause (the reason on
its counter is a validation error, for example) is one the sweeper cannot
close. It writes an error to its log with the estimate's key and the codes of
the cancellation's reasons, leaves the estimate OPEN, and goes on: the
estimates behind it, of every user, are closed in the same run. When the pages
are finished and `SweptEstimates`, `SweptEstimateUSD` and the summary line
(with the count as `failed`) are out, the run fails, naming the count, the
first such estimate and its reasons. Such an estimate stays OPEN, on its
user's counter, and fails every run for as long as its cause lasts: one run
where the reason was a throttled write; where the cause is in the rows
themselves, until it is removed or DynamoDB deletes the expired row, 7 days
after its admission at the earliest (the deletion takes nothing off the
counter). No writer of this version makes such rows. A write
that fails without a cancellation (throttling, the table or the role
refusing) ends the run where it is, after the metrics and the summary line for
what it had closed (`"complete": false` on the line); the next run starts
over 5 minutes later. Lambda does not
run a failed sweep again (the function's asynchronous retries are 0): the
schedule is the retry, and a failed run is one error on the function's
`Errors` metric. The alarm `…-sweeper-errors`
([Assurance and failure posture](#assurance-and-failure-posture)) notifies when
runs fail for 15 minutes on end.

The stack currently hard-codes `refund`; it exposes no `deploy.sh` flag for
strict settlement. A direct caller can receive inference through the gateway
without producing an Open WebUI filter event, so its reservation is normally
refunded after the stale window. Do not describe default direct-gateway traffic
as durably metered.

## Pricing and coverage

### One runtime price store

Admission and settlement import the same resolver from [`metering/pricing/`](../metering/pricing/).
Rate precedence is:

1. model-specific operator `OVERRIDE` row;
2. AWS-published `PUBLISHED` row; then
3. unpriced.

The scheduled/on-demand refresher reads three regional AWS Price List offer
files, Bedrock control-plane model metadata, the Mantle catalog, the served
capability list, and operator aliases. It writes model-keyed rates,
unmatched-review rows, refresh metadata, and `PRICING#_COVERAGE`.

A Price List row that names a model, not a model id, is bound to the Bedrock
control-plane model of the same name. A marketplace product is listed with its
provider in front (`OpenAI GPT-6 Astra (Amazon Bedrock Edition)`), so a name
that matches no model's name is compared once more with each model's provider
and name together. Both comparisons take the whole name, normalized the same way; a name with no
match or more than one stays in the unmatched review list.

The published grid has one leaf per service tier the Price List names:
`standard`, `batch`, `flex`, `priority`, `latency_optimized` and `ultrafast`.
Settlement reads the tier from the usage event and takes `standard` when the
event names none, and no emitter (the pipe, the filter, the gateway
interceptor, the sweeper) sets one; admission asks for `standard`. Every call
is therefore metered at the model's standard rate, and the gateway sends each
request on the three lanes asking for the standard tier
([the service tier a request is forwarded at](#the-service-tier-a-request-is-forwarded-at)).
The other leaves are in the grid for the console and the export; no call
through the gateway is priced from them.

A new deployment does not synchronously seed the pricing catalog. After the
first metering deploy, sign in to the console as an admin and select **Model
pricing → Refresh from AWS**, or wait for the daily schedule, before treating
USD policies as meaningful.

### Unpriced models remain available

If either input or output rate cannot be resolved, the call remains available,
its tokens are recorded, and its authoritative settled cost is `$0` with
`unpriced: true`. The coverage join and reactive metrics surface the gap; they
do not invent a price or remove the model.

Use [`scripts/diagnose-model-pricing.py`](../scripts/diagnose-model-pricing.py)
to distinguish parser/join failures from an AWS publishing gap. Add an operator
override only from a defensible source and record that provenance in the note.
Do not copy a number from a dated planning document.

### Coverage is an observation, not an invocation test

The coverage item joins:

- lane membership served by the interceptor;
- model IDs currently reported available by the Mantle catalog;
- Bedrock control-plane presence; and
- resolvable published/override rates.

It does not invoke every model. A Mantle-catalog fetch failure writes partial
coverage with an error; inspect refresh health as well as the unpriced gauge.

"Lane membership served by the interceptor" is the same list the interceptor
answers `GET /v1/models` from, found by the same rule (next section). If the
row cannot be read during a pricing refresh, that refresh joins against the
packaged snapshot and logs a warning.

## The model list with the scheduled refresher

This section applies when the module is deployed together with the scheduled
model refresher (`ENABLE_MODEL_REFRESH=true`, see the
[gateway guide](GATEWAY_INTEGRATION_GUIDE.md#scheduled-refresh)). Without that
refresher the interceptor serves the snapshot in its package
(`config/model-capabilities.json` as of the deployment) and reads nothing else.

### Where the list is

The refresher writes one row of the metering table:

| Attribute | Type | Meaning |
|---|---|---|
| `pk`, `sk` | S | `CONFIG#MODEL_CAPS`, `CURRENT` |
| `caps` | S | JSON: `{"chat_completions": [...], "responses": [...], "messages": [...]}` |
| `rev` | N | 1 on the first write, one more on each later write |
| `updated_at` | N | Epoch seconds of the write |
| `previous` | S | JSON of the list that write replaced; on the first write, the packaged snapshot |
| `hold` | BOOL | Set by an operator: the refresher writes nothing while it is there with any value but `false` |

One rule decides what is served, and the interceptor's listing, the refresher's
comparison and the pricing coverage join all use it
([`gateway/served_caps.py`](../gateway/served_caps.py)):

- the row's `caps`, when the refresher is deployed and `caps` is valid: three
  lanes, each a list of model ids, with at least one chat model;
- otherwise the packaged snapshot. That covers no row, a row without `caps`,
  and a `caps` that is not valid.

The refresher has no permission on the interceptor function. Of the table it
may read and write the `CONFIG#MODEL_CAPS` partition, which holds this row and
nothing else, so the interceptor's code and
configuration change only by a deployment, behind the canary. The list is not
in the interceptor's environment; a `MODEL_CAPS` variable there is not read.

Each interceptor container reads the row at most once a minute, so a write, a
hold or a deletion is served everywhere about a minute later. A read that fails
is not retried within that minute and never fails the listing: the container
keeps the last list it read, or the packaged snapshot if it has read none, and
counts `ModelCapsFallback` (namespace `Metering`, dimension `Reason` =
`read_failed`). A `caps` that is not valid counts the same metric with
`Reason` = `malformed`. Neither has an alarm; add one if the list matters to
you more than the snapshot's age.

### A list change has no canary

The CodeDeploy canary covers interceptor code and configuration. A new list is
data, and is served by every container within about a minute of the write.
What stands in for a canary:

- the refresher writes only a list the rule above serves;
- the collapse guard refuses a run in which a populated lane loses more than
  half its models, compared with what is served (the packaged snapshot when
  there is no valid row);
- the write is conditional on the row having the `rev` the run read and no
  `hold`, so it never overwrites a hold, a deletion or another run's write
  made during the run (a `caps` edited by hand without `hold` is not seen:
  set `hold` with it); and
- every write keeps the list it replaced in `previous`.

Every refusal is published to the `ModelRefreshTopicArn` topic. Subscribe to
it: it is also where a held row is reported, on every run, and where a run
says that its refresh of the gateway target failed or found no target, also
when the list is unchanged.

The guard has one case with no automatic way out: the packaged snapshot was
probed in another Region or account, or a lane has lost more than half its
models for good, and there is no valid row. Every run is then refused and the
snapshot stays served. Probe again
(`scripts/probe-model-capabilities.py`, see the
[gateway guide](GATEWAY_INTEGRATION_GUIDE.md#manual-snapshot-refresh)), commit
`config/model-capabilities.json` and deploy; the notification says the same.

### Read, put back, hold, release

`TABLE` is the metering table (`open-webui-metering`, with the environment
prefix if the deployment has one). `hold` is a reserved word in DynamoDB
expressions, hence `#h`.

```bash
KEY='{"pk":{"S":"CONFIG#MODEL_CAPS"},"sk":{"S":"CURRENT"}}'

# What is in the row (nothing printed: no row, the packaged snapshot is served).
aws dynamodb get-item --table-name "$TABLE" --key "$KEY" --consistent-read

# Serve the list from before the last write again, and keep it.
aws dynamodb update-item --table-name "$TABLE" --key "$KEY" \
  --update-expression 'SET caps = previous, #h = :t' \
  --condition-expression 'attribute_exists(previous)' \
  --expression-attribute-names '{"#h":"hold"}' \
  --expression-attribute-values '{":t":{"BOOL":true}}'

# Serve the packaged snapshot again, and keep it.
aws dynamodb update-item --table-name "$TABLE" --key "$KEY" \
  --update-expression 'SET #h = :t REMOVE caps' \
  --expression-attribute-names '{"#h":"hold"}' \
  --expression-attribute-values '{":t":{"BOOL":true}}'

# Release: the next run compares with what is served and may write.
aws dynamodb update-item --table-name "$TABLE" --key "$KEY" \
  --update-expression 'REMOVE #h' --expression-attribute-names '{"#h":"hold"}'

# Start over from the packaged snapshot: no row, no hold.
aws dynamodb delete-item --table-name "$TABLE" --key "$KEY"
```

`previous` holds one list. After `SET caps = previous` the row's `caps` and
`previous` are equal until the next write; to go further back, use the table's
point-in-time recovery or write `caps` by hand (and set `hold`, or the next run
replaces it). While `hold` is set the refresher still probes, still refreshes
the connector target, and publishes "list HELD by an operator" with the diff it
did not apply on every run, so a hold is not forgotten.

### After an upgrade, and when the refresher is turned off and on

- **Upgrading a deployment that had both the module and the refresher.** Until
  the refresher's next run the served list is the packaged snapshot, not the
  list the earlier refresher had last written to the function. Invoke the
  refresher once after the deployment (the function of the gateway stack
  whose name contains `ModelRefresher`, with an empty event; find it with
  `aws lambda list-functions --query "Functions[?contains(FunctionName, 'ModelRefresher')].FunctionName"`)
  instead of waiting for the schedule, or accept the snapshot for that time. The interceptor's new version goes
  through the canary like any deployment; during it, the new version serves
  the snapshot and then the row, and the old version serves what it served.
- **The gateway stack is updated before the metering stack.** A run of the
  refresher before the table exists publishes "LIST READ FAILED" and writes
  nothing; the next run after the metering stack is deployed writes the row.
- **Turning the refresher off** (a deployment without `ENABLE_MODEL_REFRESH`)
  makes the interceptor and the coverage join stop reading the row: the
  packaged snapshot is served. The row stays in the table.
- **Turning it on again** serves that row again until the next run. If the row
  is old and you do not want it served for that time, delete it before the
  deployment. If the next run's collapse guard trips against it (the old list
  has more than twice the models the Region now answers for a lane), the row
  stays and the notification says so: delete the row, and the following run
  compares with the packaged snapshot.
- **Rolling back to a version from before this row** leaves the row unread.
  That version's interceptor serves the list of its own environment or
  package, as it did.

## Team attribution

[`config/metering-groups.json`](../config/metering-groups.json) defines ordered
Cognito groups: `admin`, `power-users` and `basic-users`, three of the groups
the Auth stack creates. A name in the file that is not a group of the pool
attributes nobody's requests. If you made a group of your own in the pool,
add its name to the file, in the place its precedence has.

The Gateway stack provisions a Mantle Project per configured
group plus a catch-all and freezes the group→project map into the live
interceptor version. The interceptor chooses the first configured group and
adds:

- `OpenAI-Project` for Chat Completions/Responses; or
- `anthropic-workspace-id` for Messages.

Projects can be archived but not deleted, and an archived project refuses
inference. When the provisioner's resource is deleted (the Gateway stack is
deleted, the module is taken out
([De-wire the module](#de-wire-the-module)), or the environment prefix changes),
it archives only the projects it names exactly (the environment prefix plus each
configured group, and the catch-all); any other project is left as it is,
whatever its name starts with. One it could not list or archive is named in the
provisioner's log and stays active. Removing a group from the configuration, or
changing the Mantle Region, leaves the projects that are no longer mapped active
and names them in the log; archive them yourself once nothing sends their ids.

A deployment made while the file had `admins` in the place of `admin` changes
at its next deploy with metering on: a project for `admin` is made; requests
of the members of `admin` are attributed to it from then on (before, to the
next of their groups in the file, or to the catch-all); the interceptor gets
the new map as a new version, through its staged deployment; and the `admins`
project stays active with nothing mapped to it, named in the provisioner's
log. Spend already attributed does not move. Admission is not touched: it is
by person and by default, not by these groups; the ledger rows and the
advisory group counters of those members carry `admin` from then on. If your
pool has a group `admins` of your own, put that name back in the file.

This creates an attribution path, not an automatic finance guarantee. Activate
the project cost-allocation tags in Billing, account for propagation delay and
non-retroactivity, and validate the resulting CUR/Cost Explorer dimensions.
Requests with no configured group use the catch-all. DynamoDB group rollups are
asynchronous and advisory; exact application usage comes from ledger rows, and
billed cost comes from AWS billing data.

## Console and API

The metering deployment builds a React/Cloudscape SPA and serves it from a
private S3 origin through a separate CloudFront distribution. A dedicated
public Cognito app client uses authorization code + PKCE. API Gateway validates
JWT audiences; the Lambda separately checks Cognito group claims for admin
routes.

The console's client, `metering-console`, has no secret and signs a person in
through Managed Login alone. It names one flow, `ALLOW_REFRESH_TOKEN_AUTH`,
the refresh of a token it issued: no SRP, no password and no admin flow, so
the Cognito API signs nobody in through it. Its scopes are `openid`, `email`
and `profile`. An existing deployment gets the flow at its next deploy
([upgrade runbook](UPGRADE_RUNBOOK.md#the-metering-consoles-client-names-its-flow-on-an-existing-deployment)).

- **Any authenticated pool user:** module config, own current usage, own ledger.
- **Members of `admin`, `admins`, or `webui-admins`:** users/groups, policies,
  audit, estimates, metrics, alarms, subscriptions, pricing/coverage, counter
  resets, and pricing refresh.

The API takes 50 requests a second and a burst of 100, set as the default of
the routes of the `$default` stage (scripts) and of the console's `api` stage
alike; above that the API answers 429. The console asks for a handful of
things when a page opens and one for each action, so a person does not reach
the limit. The settings `adminApiRateLimit` and `adminApiBurstLimit` change it
([`infra/README.md`](../infra/README.md)). Both stages write one line for each
request to the log group `/aws/vendedlogs/apigateway/open-webui-metering-admin`
(with the environment's name before `open-webui` in a named environment), kept
30 days: the request's id and time, the stage, the route, the status, the
address the request came from, the subject of the token, the authorizer's or
the integration's error, and the answer's size and time. The address is the
one API Gateway records as the request's source; on `api`, which the
console's requests reach through CloudFront, treat it as the browser's all
the same. No header, query string or body is written. The
subject and the address are personal data: who may read the group, and
whether 30 days suits, are yours to decide. What an administrator changed is
in the audit records, not here.

Client-side navigation mirrors these roles, but the API is the authorization
boundary. Admin mutations are audited. Self-targeted user policy changes,
overrides, and counter resets are rejected so a second admin must act.

### Policy and override input

`PUT /policy/{scope}` and `POST /override` take `hard_limit_usd` (required),
`soft_limit_usd`, `rpm_limit`, `until` and `note`. A value the API refuses is
a 400 whose body names the field, and nothing is stored:

```json
{"error": "soft_limit_usd: must not be above hard_limit_usd", "field": "soft_limit_usd"}
```

| Field | Accepted | Refused |
|---|---|---|
| `hard_limit_usd` | 0 (**0 means no limit**), or 0.000001 to 1,000,000,000 | not a number, `NaN`, `Infinity`, negative, outside the range |
| `soft_limit_usd` | as the hard limit; absent or `null` is the hard limit | the same, and a value above a hard limit that is above 0 |
| `rpm_limit` | a whole number from 0 (**0 means no limit**) to 1,000,000; absent or `null` is 30 | not a number, a fraction, negative, above the range |
| `until` | epoch seconds in the future; absent or `null` is no marker | not a whole number, now or earlier, a value in milliseconds |

A number may be sent as a JSON number or as text of digits with an optional
fraction and exponent (`"12.5"`, `"1e3"`); `true` and `false` are not numbers. The body of every route is a JSON object.

### Policy caveats

- `until` is a future-date marker for operator cleanup; enforcement does not
  ignore or delete an expired policy automatically.
- `GROUP#...` policy rows are advisory, not admission inputs.
- A counter reset does not rewrite the ledger. It closes the user's open
  reservations of that month ([Counter reset](#counter-reset)).
- The pricing surface has a bounded full-table-scan fallback for older
  installations whose catalog metadata lacks the current key inventory.

### Counter reset

`POST /counter-reset` (`{"sub": ..., "window": "YYYY-MM"}`, the current month
when `window` is absent) answers 200 with the number of estimates it closed:

```json
{"reset": true, "sub": "...", "window": "2026-07", "estimates_closed": 2, "estimates_closed_usd": 0.75}
```

Recorded spend (`used_usd`) is set to 0 and the soft-limit alert marker is
cleared. `est_usd` is lowered by exactly the estimates that were closed, in
the same transaction that closes them, so it goes to 0 unless a request was
admitted while the reset ran: that request's estimate stays OPEN, stays on the
counter and is settled or swept as usual. The audit row (`COUNTER_RESET`)
holds the counter as it was and the number and sum of the estimates closed.

The other case is a counter left by an earlier version of the reset, which set
`est_usd` to 0 and left the estimates open: reset while estimates were open,
it holds a negative `est_usd`, because their settlements subtracted
afterwards. A reset does not clear it. Until that month ends, admission's
condition on open estimates (`est_usd` below the room that recorded spend
leaves under the hard limit) leaves that much of the user's open estimates
uncounted. The check on recorded spend is not affected (it counts a negative
`est_usd` as 0), nor are the soft-limit warning in Open WebUI and the admin
API's totals, which count it as 0 too; the next month's counter is new. No
writer of this version makes `est_usd` negative: a settlement takes the
estimate it matched off the counter of the month the estimate was admitted in,
as the sweeper and the reset do, also when the reply ends in the next month
(the charge and its ledger row are the next month's). Earlier versions took it
off the counter of the month of the usage event, which never held it, and left
it on the old month's. A counter they left below 0 this way stays so until its
month ends, as in the reset's case above.

The reset reads the OPEN estimates of every user (they share one index
partition) to the end before it writes anything, with no page bound: a read
that takes longer than the function's 15 seconds ends as a 5xx with nothing
written. The debit function's lookup in the same partition stops at 10 pages
and emits `EstimateLookupTruncated`.

One transaction holds the counter and up to 99 estimates. A user with more
open estimates is reset in several transactions; the last one sets the spend
to 0. A request that arrives between two of them is checked against the spend
of before the reset plus the estimates still open: the counter never holds
less than what is open.

While an admission, a settlement or the sweeper is writing the same counter,
DynamoDB refuses the reset's transaction. The API tries it again, five times
in all with a short random wait (an estimate that another writer closed in
the meantime is left out and is not one of the five). If every try is refused
the answer is 409
(`the counter is busy ...`): the spend was not reset, no `COUNTER_RESET` audit
row is written, and the request can be sent again. When earlier transactions
of a reset in several had already closed estimates, the 409 carries
`estimates_closed` and the audit row is `COUNTER_RESET_INCOMPLETE`; the same
row is written when a later transaction fails for another cause (a 500).
Sending the request again finishes the reset.

### Pricing refresh

`POST /pricing/refresh` starts the refresher and answers 202 at once with the
generation that was in force:

```json
{"started": true, "refresh_generation": 41, "refreshed_at": 1783000000}
```

A run takes up to five minutes. Its result is the catalog's record:
`GET /pricing` returns `meta.refresh_generation`, `model_count`, `row_count`,
`unmatched_count` and `partial`, and the run has ended when the generation is
later than the one the 202 named. The console's **Refresh from AWS** waits for
that and then shows the counts. A request is one run: a run that fails is not
repeated by Lambda. A run that fails writes no new generation: it raises the
`PricingRefreshFailure` metric (alarm `open-webui-metering-pricing-refresh`),
the console says after six minutes that no result was recorded, and the next
request or the daily schedule (also one run a day) makes the next attempt.

For a populated, non-sensitive evaluation view, follow the authorized
seed/capture/cleanup procedure in
[`images/SCREENSHOT-SPEC.md`](images/SCREENSHOT-SPEC.md). The demo script creates
no Cognito user, uses a unique conditional namespace, and blocks a second run
until its manifest is cleaned up.

## Assurance and failure posture

| Mechanism or failure | What it proves or does | What it does not prove |
|---|---|---|
| No locally verified subject (no token, no key URL, keys unreadable, token does not verify, no `sub`) | ENFORCE refuses (401 or 503 by cause); OBSERVE forwards and logs the decision; both emit `DenyDecisions` with the cause as `Reason`. AgentCore remains the upstream JWT authorizer | That the interceptor is the authorizer, or that a key-read outage leaves chat available in ENFORCE |
| No metering table configured | ENFORCE refuses with 503; OBSERVE forwards and logs the decision | Availability of chat in ENFORCE without the table |
| Body absent or not a JSON object, or the lane's output-token field not a positive integer | ENFORCE refuses with 400; OBSERVE forwards and logs the decision | Validation of the other fields inside a JSON object |
| DynamoDB failure on the admission path (the read, or the write for a cause that is not one of its own conditions or a conflict with another write) | Requests pass within the grace budget (per user and per container) without an estimate: as they came after a failed read, as an admitted request is forwarded after a failed write; ENFORCE returns 503 after that container's budget is exhausted; OBSERVE keeps forwarding | Permanent fail-open or one account-wide grace count |
| A path that is none of the three inference paths and is not the model list, an MCP request included | ENFORCE refuses with 404 (an MCP request: with a JSON-RPC error, [above](#a-path-outside-the-metered-lanes)) and forwards nothing; OBSERVE forwards the request as it came and logs the decision; both emit `DenyDecisions` with `Reason` = `path` | That OBSERVE refuses anything |
| A request that asks for a service tier other than standard (`service_tier`) | A body the interceptor can read is forwarded asking for standard in both modes, logged and counted on `TierRewrites`; with the module on the gateway's role also denies inference that names another tier | That a call is priced at another tier's rate, or that an alarm watches the count |
| Any other interceptor error | ENFORCE answers 500 with one fixed body and no error text (an MCP request: decided as `path`, [above](#a-path-outside-the-metered-lanes)); OBSERVE forwards and logs the decision. An error while making the model list is answered 500 in both modes and never forwarded | That the cause is visible to the caller; it is in the function's log |
| Pricing read, metric, or filter failure | Logs/signals and preserves chat, in both modes: a failed price read estimates the request at $0 | Complete accounting for the affected request |
| Missing price | Admits and settles at $0, records tokens, emits coverage/traffic signals | Free inference or a hard pricing gate |
| Block canary | Real Cognito auth (the canary client's `ADMIN_USER_PASSWORD_AUTH`, signed with the function's role) + real gateway Chat Completions path returns the expected quota 429 | Browser rendering or Responses/Messages blocking UX |
| Capture canary | Synthetic EventBridge event reaches debit/counter settlement; the event is settled and is not spend ([the books](#what-each-canary-leaves-in-the-books)) | Open WebUI filter health, real model usage, or estimate matching; that an event is priced or that `SettledUSD` moves |
| Served canary | A request the gateway admits is answered 200 with a model's reply, on each lane it is given: real Cognito auth, the gateway's authorizer, the interceptor's admission, the gateway role's call to Bedrock ([the served canary](#the-served-canary)) | The application, the pipe or the filter (it calls the gateway directly); a lane it is not given; streaming; a model other than the one it asks; that the reply's content is right |
| Disable seeded filter | Stops new Open WebUI usage events while chat continues | Capture canary failure—the canary bypasses the filter |
| Nightly reconciliation | Compares D-2 ledger token totals with the Cost Explorer usage types the stack's own account was billed in the stack's Region, above a volume floor ([what it compares](#what-the-reconciliation-compares)) | Deployment/project-isolated invoice accuracy: two deployments in one account and Region share the comparison |
| Group stream rollup | Provides a low-cost advisory aggregate; a batch whose counter write fails part-way is retried from its first failed record, so the rows before it are added once | Exactly-once team accounting under stream redelivery: a write applied but answered with an error, or an invocation that ends without an answer, is added again; a row the function cannot read is logged and left out of the counter |

The alarm `…-fault-refusals` notifies the alerts topic when ENFORCE refuses
inference for metering's own fault: 3 or more `DenyDecisions` in one 15-minute
period with `Mode` = `ENFORCE` and a `Reason` answered 503 or 500
(`no_key_url`, `key_fetch`, `no_table`, `store`, `internal`). The alarm's state
reason gives the count; the dashboard and the interceptor's log give the
reason. The threshold is the stack's default (`infra/lib/metering-stack.ts`):
one stray answer does not notify, and a missing setting or signing keys out of
reach refuse every request, so a single person using chat reaches it. What it
does not see: a store failure while each user stays within the grace budget
(those requests are forwarded unmetered and counted on `DegradedChecks` with
`Reason` = `store`, and are refused only past the budget), and the answer of the
last resort, when the interceptor's own error handling fails (counted on
`DegradedChecks` with `Reason` = `outer`). A store failure within the grace
budget is not silent when it lasts: the block canary fails within the hour,
because its own writes to the table raise or its request is forwarded instead
of refused. What neither that canary nor this alarm sees is an admission write
that fails for the interceptor alone while reads work (the canary's counter is
over its limit, so its request is refused on the read, before any write), and
a failure that comes and goes; **Module health** shows both on the `store`
line of degraded checks. A period with no such refusal does
not breach, and OBSERVE, which refuses nothing, never raises it. The refusals
that are the caller's (`quota`, `rate`, `contention`, the 401 reasons, `path`,
`body`, `output_tokens`) have no alarm, and neither has `DegradedChecks`.

`DenyDecisions` (dimensions `Mode` and `Reason`) and `DegradedChecks`
(dimension `Reason`: `store`, a quota read or admission write that failed;
`jwt`, a request that carried a token from which no verified subject came;
`outer`, an error the interceptor did not expect) are published only with their
dimensions, so CloudWatch returns them only to a query that names those
dimensions. The CloudWatch dashboard and the console read both with a search
over the dimension names, one line per value that has reported: a reason the
interceptor gains later appears without a change. The console's dashboard
shows requests refused (ENFORCE) or that would have been (OBSERVE) by reason,
with the limit decisions (`quota`, `rate`, `contention`) marked apart from the
requests that were not metered; **Module health** shows degraded checks by
reason. Where `contention` is frequent, one user sends more requests at once
than the admission's retries absorb. A search finds a series only if it
reported in the last two weeks.

Each canary owns the policy row of its synthetic user, and the block canary
that user's counter for the month: every run sets the policy's limits again
and the block canary sets `used_usd` back to its pinned value, so an edit to a
canary user's policy or counter through the admin API lasts until that
canary's next run (the capture and served canaries' counters are not written
by their canaries). The capture canary's row also holds `synthetic`, which
says that this user's events have no model call behind them
([what each canary leaves in the books](#what-each-canary-leaves-in-the-books)).

Each canary signs in as a user of the pool that it makes itself, with the
stack's generated password, which it sets at every run
(`metering-block-canary@example.invalid`,
`metering-capture-canary@example.invalid`,
`metering-served-canary@example.invalid`), so a user left in the pool by an
earlier Metering stack signs in with the new stack's password. At every run
it also puts that
user in the Cognito group `metering-canary`, which the Gateway stack makes
with the canary app client. The gateway's group check lets that group through
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#4-review-registration-and-groups));
it is not one of the application's role groups and not a cost-center group of
`config/metering-groups.json`, so the canary users have no role in the
application and attribute to `unassigned`. Do not take the users out of the
group or delete it: each canary's next run puts its user back, and
without the group the run fails before it signs in. The canary functions'
roles hold `cognito-idp:AdminAddUserToGroup` on the pool for this; Cognito has
no narrower resource for it than the pool.

Each canary has two alarms. `…-block-canary`, `…-capture-canary` and
`…-served-canary` fire on a
reported failure, which includes a run that ended in an error before its
verdict (Lambda retries such a run of the block and the capture canary, and
each failed attempt reports, so an error that a retry gets past still
notifies once; a run of the served canary is not retried); they treat missing data as
not breaching. `…-block-canary-silent`,
`…-capture-canary-silent` and `…-served-canary-silent` fire when a canary has reported neither OK nor
Failure in two consecutive hourly periods: its schedule is gone, or the
function cannot start, is cut off by its timeout, or cannot write its metric.
A silent alarm goes to
`ALARM` soon after it is created and stays there until the first runs have
reported (the canaries run hourly), so expect one notification per canary
after the deployment that adds it.

The alarm `…-sweeper-errors` notifies the alerts topic when the sweeper
function's `Errors` (`AWS/Lambda`) is 1 or more in each of three consecutive
5-minute periods, the schedule's rate: three failed runs in a row. One failed
run does not notify, and a period with no run does not breach. It notifies
once, when it goes to `ALARM`, and not again while the runs keep failing,
whatever the cause then is. It fires for an
estimate the sweeper cannot close (the other estimates are still closed; the
key and the reasons are in the function's log), for a table or a role that
refuses its reads or writes, and for runs cut off by the timeout. It does not
see a sweeper that is not invoked at all (a schedule that is disabled or
gone): OPEN estimates then stay on the counters, and no alarm of this stack
says so.

### The served canary

The block canary passes on a refusal and the capture canary does not call the
gateway, so neither sees a gateway that admits a request and cannot have it
answered: a change to the gateway's role, to the interceptor or to the
account's model access that stops every request leaves both green. The served
canary (`…-metering-served-canary`, hourly) sends that request. It signs in
as its own user, as the block canary does, and calls the gateway's address
with that user's token, once on each lane it is given, asking for the fewest
output tokens the lane takes (`max_tokens` 1 on `chat/completions` and
`messages`, `max_output_tokens` 16 on `responses`, the least that API takes).
On `chat/completions` and `responses` the request says `store: false`, as a
chat of the deployment does by its default, so Amazon Bedrock does not keep
the canary's hourly Responses request for 30 days
([what it keeps otherwise](AWS_DEPLOYMENT_GUIDE.md#gwr-store)); `messages`
has no such field. It does not go through the application, the pipe or the
filter, and no person's sign-in is involved.

A run reports `ServedCanaryOK` only when every lane it called answered 200
with a model's reply: a chat completion with a choice, a response that is
`completed` or cut at the token limit (`incomplete`) and carries no error, a
message. Anything else is `ServedCanaryFailure`, and the lanes after a failed
one are still called.

The served canary is part of the module and goes when the module is taken
out. A deployment that wants the same question asked without the module, or
while it is being taken out, turns on the
[served check](AWS_DEPLOYMENT_GUIDE.md#the-served-check) (`servedCheck=on`):
a function of the Gateway stack with its own user, client and group, which
calls the same lanes and needs no table and no bus. The two can run side by
side; turn the check on, and see it report OK, before the first step of
[De-wire the module](#de-wire-the-module) if the deployment should not be
without such a check in between.

**Which lanes, which models.** `servedCanaryLanes` (CDK context or
`infra/deploy.config.json`, `devServedCanaryLanes`/`prodServedCanaryLanes` for
a named environment; no shell flag) is a JSON object of lane to model id.
Unset, it is

```json
{"chat/completions": "qwen.qwen3-32b", "responses": "openai.gpt-oss-20b"}
```

two open-weight models an account calls without a step of its own, so the
canary reports OK on a new deployment. Name `messages` once the account can
call an Anthropic model (its one-time use-case form is submitted):

```bash
npx cdk deploy --all -c metering=on \
  -c servedCanaryLanes='{"chat/completions":"qwen.qwen3-32b","responses":"openai.gpt-oss-20b","messages":"anthropic.claude-haiku-4-5"}'
```

A lane that is not one of the three, or a model that is not a model id
(`provider.model`, without the `bedrock/` prefix), stops the synthesis. The
model is not checked against the catalog: a lane whose model the account
cannot call, or that the Region does not serve on that lane, is answered 403
or 404, and the canary reports Failure every hour, naming the lane, until the
lane is given another model or left out. Each such call was admitted before
it was refused, so it also leaves an estimate that the sweeper refunds: one
more on `SweptEstimates` an hour for each such lane. Before naming a lane's
model, read `aws bedrock get-foundation-model-availability --model-id ID`: an
`agreementAvailability.status` of `NOT_AVAILABLE` says the model's agreement
is not accepted in the account, and a call may then be answered 403 with a
message that names `aws-marketplace` although the model is listed and
authorized. Accepting the agreement is the account owner's step.

**What a Failure means.** At least one lane did not serve an admitted request
in that run; people's requests on that lane probably fail the same way. The
block canary green and the served canary red is enforcement that works in
front of a model nobody reaches. First reads:

1. The function's log (`/aws/lambda/…-metering-served-canary`). Each failed
   lane has one line, `SERVED CANARY FAILED: lane=… status=… code=… body=…`
   (the first 300 characters of the answer's JSON object, as the block
   canary logs, with the canary's token replaced if the answer repeats it;
   `body={}` and an empty `code=` for an answer that is not a JSON object,
   an HTML error page for one). `status=none` is a call that got no
   connection, or no answer or a broken one within 30 seconds; `code` is
   then the kind of error.
2. The status and code. 401, or 403 (`insufficient_scope` where the answer
   carries a code): the gateway's authorizer (the canary client, the group
   check); 401 `subject_not_verified` is the interceptor's, for a token it
   could not verify. 429 `quota_exceeded`:
   the canary user's counter for the month stands at its limit, which its own
   traffic does not do (the run sets the policy before it calls): read that
   user's counter and ledger rows. 429 `rate_limit_exceeded`: something else
   calls as that user. 429 `too_many_concurrent_requests`: the interceptor
   could not write that user's counter for other writes to it. 503
   `metering_unavailable`, 500
   `internal_error`: the interceptor, whose own log has the cause. 403 or 404
   with a model-side code (`not_found_error`, an access-denied message): the
   gateway's role or the account may not call that model. Another 429 or
   5xx: the gateway or Bedrock.
3. The interceptor's log for the canary user's `sub` at that time. A
   `"decision": "allow"` line means the request was admitted and failed
   behind the interceptor (the gateway's role, Bedrock, the model); a
   `"decision": "deny"` line names the reason (with `meteringMode` `observe`
   such a request is still sent on). No line with that `sub` at that time:
   look for a `deny` line with `sub` `unknown` (the interceptor could not
   read or verify the token) and for the warning `quota check degraded for
   <sub>` (sent on while the table did not answer); with neither, the request
   did not reach the interceptor.

A run that ends in an error before its verdict (it cannot sign in, or its
lanes are not lanes) also reports Failure. Unlike the other canaries' it is
not tried again by Lambda: a second try would be a second call on every
lane, and the next hour's run is the next reading.

**The books.** Each call the gateway admits writes an estimate on the canary
user's counter, like any request, and no usage event follows by itself: the
filter that sends one is in the application, which the canary does not use.
So after each reply the canary sends the usage event itself, with the reply's
id and its own token counts, `source` `CANARY`. The debit function settles
the estimate at that amount within seconds and writes the ledger row
(`source` `CANARY`, the lane, the model, billing group `unassigned`): the
ledger holds what the canary's calls cost, as the bill does, so they are no
reconciliation drift. They count in `SettledUSD` and `SettledCalls`, and on
the month's counter of the group `unassigned`: with three lanes, 72 calls and
well under a cent a day. An estimate the canary does not close is refunded by
the sweeper 15 to 20 minutes later, and adds 1 to `SweptEstimates` and its
amount to `SweptEstimateUSD`. That is every admitted call that was not
answered with a reply (refused or failed behind the interceptor: the
gateway's role, Bedrock, a model the account cannot call; not answered in 30
seconds; answered 200 with something that is not a reply), and a reply whose
usage event could not be sent or was not settled (the debit function is
down). It is the same refund an aborted request gets, and the sweeper's
alarm, which is on the function's errors, does not move. A lane refused
before admission (the authorizer's 401 or 403, the interceptor's own
refusals) writes no estimate.

The user's policy is the canary's, set again at each run: $100 a month and 60
requests a minute. Its own traffic cannot reach either. Three lanes hourly
are 2,232 calls in a 31-day month; at $100 each would have to cost over $0.04,
which with one-word prompts and at most 16 output tokens is an output rate
above $2,500 per million tokens, and the counter starts again each month. At
list price in `us-east-1` (2026-12) the three calls with the models above
cost about $0.00003 an hour, $0.02 a month ([costs](COSTS.md#optional-metering-module-cost)).

### What each canary leaves in the books

| Canary | What it writes each run | Counted as spend | What the bill holds |
|---|---|---|---|
| Block | Its user's policy row and counter (`used_usd` set over the limit). In ENFORCE the gateway refuses its one request before admission: no estimate, no event, no ledger row. In OBSERVE the request is admitted and forwarded (the canary reports Failure): an estimate that no event closes, which the sweeper refunds | Nothing in ENFORCE. In OBSERVE what the sweeper does with any unclosed estimate | Nothing in ENFORCE; in OBSERVE one call an hour |
| Capture | Its user's policy row, with `synthetic` true; one usage event of 1,000 input and 100 output tokens that no model call stands behind. The debit function settles it: the idempotency row, a ledger row (`source` `CANARY`, `synthetic` true, `usd` 0, `usd_list` what the tokens would cost), and the user's counter (`req_count` and the token counts move, `used_usd` does not) | Nothing: not in `SettledUSD` or `SettledCalls`, on no group's counter, not on the ledger side of the reconciliation (reported apart, under `synthetic`); the console shows the row as "canary, not spend" | Nothing: no model is called |
| Served | Its user's policy row; for each lane an admission estimate, a real call, and the usage event of the reply. The debit function settles the estimate and writes a ledger row (`source` `CANARY`, no `synthetic`) | All of it: `SettledUSD`, `SettledCalls`, the user's counter, the group `unassigned`, the ledger side of the reconciliation | The same calls, at the same token counts ([the served canary](#the-served-canary)) |

The opt-in served check of the Gateway stack
([deployment guide](AWS_DEPLOYMENT_GUIDE.md#the-served-check)) is no canary
of the module and settles nothing. Where it is on beside the module, each of
its requests leaves an admission estimate that no event closes, which the
sweeper refunds: no ledger row, nothing counted as spend, and the bill holds
its calls (one an hour on each lane, 1 to 16 output tokens), on the billed
side of the reconciliation only.

**What marks the capture canary's event.** Not a field of the event. At
every run, before it sends the event, the capture canary writes `synthetic`
(a Boolean, true) on the policy row of its own user
(`POLICY#USER#<sub>`); the block and served canaries remove it from theirs,
so a user that changes hands does not keep it. The debit function looks for it only when an event
says `source` `CANARY` and finds no open admission estimate of its
subject and model, with one consistent
read of that row, and then settles the event without dollars and logs
`synthetic usage settled for …` with the list price in place of the two
metrics. A read that fails fails the invocation before anything is written,
and the event is delivered again.

**Who can put events on the bus, and what the mark gives them.** The bus has
no resource policy, so it is the principals of the account that IAM allows
`events:PutEvents` on it: the application's task role (the filter runs in
the application), the three canary functions, and whoever administers the
account. `source` is theirs to write, which is why it decides nothing by
itself: an event that says `CANARY` for a subject whose policy row holds no
mark is counted like any other. The mark is in the metering table. The
application's role can read items of that table and write none, so it
cannot mark a user. What is left to it is an event that says `CANARY` for
the capture canary's own user: that settles without dollars on that user's
counter, and hides nothing, because the application already decides whether
a usage event is sent at all and the spend of a request the gateway admitted
is on the admission's estimate, not on the event. Such events show in the
reconciler's report as more `synthetic` rows than the canary's runs (one a
run, a run Lambda retried included); nothing alarms on that count.

An event that finds an open estimate of its subject and model is spend
whatever the row says. The mark therefore changes the settle of a marked
subject only where no estimate is found: no request went through the gateway
(the capture canary), or the estimate was already refunded by the sweeper or
closed, could not be read, or is of another model. A user who holds the mark
and also made real calls would lose the dollars of those; no user but the
capture canary's holds it, and that user calls nothing.

Writing the mark takes write access to the table's policy rows. IAM gives
that to the debit function, the sweeper, the rollup, the three canaries, the
pricing refresher, the admin API and the gateway's interceptor (which writes
estimates and counters and no policy row), and to the account's
administrators; whoever has it can write a counter or a limit directly. The
admin API cannot set the mark: a policy saved through it replaces the row
without it, and the canary's next run writes it again before its event. An
event already on its way when the row is replaced or deleted is settled as
spend, once: counted over, never under. To see who holds the mark, scan for
policy rows with `synthetic`: the capture canary's user, and any earlier user
of that canary whose row was left behind (delete such a row).

A capture-canary row settled before this (a release older than the mark) has
no `synthetic` and stays as it was written: counted, 1,100 tokens of
`CANARY_MODEL` an hour on the ledger side of its day. The reconciliation
reads a day once, two days later, so those rows end with the second day
after the release; nothing needs to be deleted. A debit function setting
that named canary subjects (`CANARY_SUBS`) is gone: nothing could set it.

### What the reconciliation compares

`ReconciliationDriftPct` is, for day D-2, the difference between the tokens of
the settled ledger rows that are not `synthetic` and the tokens Cost Explorer reports, as a percentage
of the billed tokens and without its sign, for each model and for all of them
(`Model` `ALL`), where at least the volume floor was billed. The
billed side is every page of one Cost Explorer query, grouped by Region and
usage type and limited to the account the reconciler runs in (the linked
account). In an account that pays for others, the usage of the other accounts
is left out. Of that, the reconciler compares:

- what is under the Region of the metering stack, which is the Region the
  gateway calls as the stacks are wired (a gateway stack given another
  `mantleRegion` needs the reconciler's `MANTLE_REGION` set to it). Cost
  Explorer reports a Region for these usage types. Usage of the endpoint
  under any other Region is not compared: it is reported under
  `left_out.other_region`, by Region and usage type. Read that key when a
  model is metered above its billed side: if `other_region` holds that model
  for the same day, the model was called in that Region. Setting
  `MANTLE_REGION` to it is the fix only when that is the Region the gateway
  calls; usage there from anything else is not this deployment's; and
- the token usage types of the gateway's endpoint, each against its count
  of the settled ledger rows:

  | Direction | Usage types | Ledger side |
  |---|---|---|
  | `input` | `…-mantle-input-tokens-<tier>` | `tokens_in` less `tokens_cached` less `tokens_cache_write` |
  | `output` | `…-mantle-output-tokens-<tier>` | `tokens_out` |
  | `cache_read` | `…-mantle-cache-read-tokens-<tier>` | `tokens_cached` |
  | `cache_write` | `…-mantle-cache-write-tokens-<tier>`, and the same with a lifetime before the tier (`-1h-`, `-30m-`, `-5m-`), all added | `tokens_cache_write` |

  The tier is one or more lower-case words. Measured forms are `standard`
  and, for a model called through a global cross-Region profile,
  `global-standard`; measured lifetimes of a write are none, `-1h-` and
  `-30m-`, and `-5m-` is the form the price list names. All tiers of a model
  are added: a model called both ways on one day has one billed side.

A model's drift is that of its four directions together. The report holds
each direction's two sides under the model's `directions`, so cache tokens
that were metered as plain input (an event of a filter before 1.3.0, a lane
that reports no cache count) show there as input metered above its bill and
a cache direction billed with nothing metered, while the model's drift stays
level. A ledger row of before the cache counts were priced is read the same
way: its `tokens_cached` is taken out of its input.

Usage types of the endpoint (those that hold `-mantle-`) that are not compared
are not dropped. The reconciler's report, which is its return value and its
one JSON log line, names each under `left_out` with the quantity Cost Explorer
gives (thousands of tokens for a token type):

| `left_out` key | Usage types | Why not compared |
|---|---|---|
| `not_recognised` | Any other usage type under the gateway's Region that holds `-mantle-` | Its form is not one the reconciler knows; read the entry before trusting the drift of that model |
| `other_region` | Every usage type that holds `-mantle-` under any other Region, by Region, whatever its form | The ledger does not say which Region a request was served in; see the Region item above |

Neither key has a metric or an alarm. To read the report, open the
reconciler's log group and take the last JSON line. The same report counts
the day's `synthetic` ledger rows (the capture canary's, one a run) and their
tokens under `synthetic`; they are on neither side of the comparison.

The two sides are joined on the model's name. The ledger holds the id the
request named, without its routing scope (`global.`, `us.`, …); the bill's
usage type holds the model without a version suffix. A ledger id that is not
billed under its own name is compared under the first of its shorter forms
that is. The shorter forms are those the pricing catalog uses
(`id_aliases` in `metering/pricing/identity.py`): a trailing `:N` or `:N:tag`,
then `-vN`, then `-YYYYMMDD`, then a release counter after a size (`…120b-1`),
one removed at a time. A number that is part of the model's name (`…-4-7`) is
never removed. Two ledger ids that shorten to one billed name are added under
it. The report lists the ledger ids under that model as `ledger_models`. An id with no billed
form keeps its name and has no billed side: its drift is not published, and in
`ALL` its ledger tokens count as metered with nothing billed against them.

Not measured: the usage type of a model called through a geographic
cross-Region profile (`us.`, `eu.`, …). If its tier is lower-case words it is
compared like the others; if not, it appears under `not_recognised`.

The comparison is not limited to this deployment. Anything else in the same
account and Region that calls the same endpoint is billed under the same usage
types and shows as drift, a second deployment of this sample included. A
cost-allocation tag would separate them, but it has to be activated in the
payer account, which a stack cannot do, so the reconciler uses none. Not
measured: the linked-account filter in an account that belongs to no
organization.

Before this scope, the query had no account or Region limit and read one page:
drift recorded then, in a payer account or with the models used in several
Regions, was measured against more usage than this deployment's.

Before the comparison took every tier, only usage types ending in one word
(`-standard`) were billed usage. Drift recorded then left global cross-Region
usage out: a model called only through a global profile published no drift,
and `ALL` compared all metered tokens with part of the bill.

## Enable and validate

```bash
./deploy.sh --metering --profile YOUR_PROFILE --region us-east-1
```

After deployment:

1. record the `ConsoleUrl`, `AdminApiUrl`, and alerts-topic outputs;
2. add the operator to a recognized Cognito admin group and sign in;
3. refresh pricing and inspect `PRICING#_COVERAGE` on **Model pricing**;
4. set an explicit DEFAULT policy only after confirming priced coverage;
5. activate and validate project cost-allocation tags if team attribution is
   required;
6. subscribe a verified endpoint to the alert topic;
7. verify block/capture/served canary metrics after their schedules run, and
   that the three `-canary-silent` alarms have returned to `OK` (a served
   canary that reports Failure names the lane in its log:
   [the served canary](#the-served-canary)); and
8. test each enabled lane with non-sensitive prompts while inspecting ledger
   rows and reservations.

Keep `--metering` on every full deploy that should retain the integration
(and `--self-signup` and `--waf` where the deployment uses them).
Omitting it is how the module is taken out, but on a deployment that has the
Metering stack that deploy does not complete by itself, and it never deletes
the stack: [De-wire the module](#de-wire-the-module) has the three steps.

## Common operations

### Review module health

Use **Module health** in the console for alarms, metrics, and SNS subscriptions.
Also inspect:

- debit DLQ depth;
- pricing refresh status and coverage timestamp/error;
- unpriced invocation/admission metrics;
- OPEN estimate age/count;
- block, capture and served canary datapoints; and
- reconciliation scope before interpreting drift.

### Redrive debit failures

Failed events land in the metering debit DLQ. Settlement is idempotent per
usage event, but redrive only after fixing the failure and reviewing the
event shape. Verify `DuplicateSettles` and user counters after replay.

After a pricing outage (the catalog rows could not be read), the queue holds
the usage events of that period, none of them settled. Nothing consumes the
queue, and each message's body is the usage event itself, so a redrive hands
each body back to the debit function. Once a read of the table succeeds again,
run this with the deployment's resource prefix; it takes one message at a
time, invokes the function with it, and deletes the message only after the
invocation was accepted (202):

```bash
QUEUE_URL=$(aws sqs get-queue-url --queue-name <prefix>open-webui-metering-debit-dlq \
  --query QueueUrl --output text)
while :; do
  MSG=$(aws sqs receive-message --queue-url "$QUEUE_URL" --visibility-timeout 120 \
    --wait-time-seconds 5 --query 'Messages[0].[ReceiptHandle,Body]' --output text)
  if [ -z "$MSG" ] || [ "$MSG" = "None" ]; then break; fi
  HANDLE=${MSG%%$'\t'*}
  BODY=${MSG#*$'\t'}
  STATUS=$(aws lambda invoke --function-name <prefix>open-webui-metering-debit \
    --invocation-type Event --cli-binary-format raw-in-base64-out \
    --payload "$BODY" --query StatusCode --output text /dev/null)
  if [ "$STATUS" != 202 ]; then echo "invoke answered $STATUS; message kept"; break; fi
  aws sqs delete-message --queue-url "$QUEUE_URL" --receipt-handle "$HANDLE"
done
```

An event that fails again comes back to the queue after the function's
retries, so the redrive is finished when the queue stays empty: the DLQ alarm
returns to OK, the users' counters show the usage of the period, and
`DuplicateSettles` counts the events that had settled already, and the
`message` sums that a later event of their message had covered. Such an event (a
message sent twice, or an invocation that failed after its transaction was
written) changes nothing when it is redriven: no ledger row, counter or
estimate is written. The queue keeps a message for 14 days.

By then the sweeper has usually closed the reservations of those requests. In
the default `refund` mode the redriven usage is the only debit. In `settle`
mode the sweeper has already debited the estimate, so compare the swept ledger
rows of the period (`source` `SWEEPER`) with the queue before replaying, or the
same request is charged twice.

### Send a dropped usage event again

A usage event the filter could not deliver (filter 1.1.0 and later) is one
line in the Open WebUI log group, `/ecs/<prefix>open-webui`, that holds the
word `METERING_USAGE_DROP` and then one JSON object (in Open WebUI's default
text log format; with `LOG_FORMAT=json` the object is inside the record's
message, escaped, and the script below skips it). Alarm on it with a metric
filter on that word if you want to be told. To settle those requests,
send each line's `detail` to the metering bus with the source and type the
filter uses. Run this with the deployment's resource prefix and the bus name
the Compute stack gave the task (`METERING_BUS`), from a principal allowed
`logs:FilterLogEvents` on the group and `events:PutEvents` on the bus;
`START` is the first moment to read, in epoch milliseconds:

```bash
aws logs filter-log-events --log-group-name /ecs/<prefix>open-webui \
  --start-time "$START" --filter-pattern '"METERING_USAGE_DROP"' \
  --query 'events[].message' --output json > dropped.json
python3 - "$METERING_BUS" <<'REPLAY'
import json, subprocess, sys
bus = sys.argv[1]
details = []
for line in json.load(open("dropped.json")):
    try:  # the object after the word, whatever the log format puts after it
        text = line.split("METERING_USAGE_DROP ", 1)[1]
        details.append(json.JSONDecoder().raw_decode(text)[0]["detail"])
    except (IndexError, KeyError, TypeError, ValueError):
        print("skipped, send it by hand:", line, file=sys.stderr)
for start in range(0, len(details), 10):
    entries = [{
        "EventBusName": bus,
        "Source": "openwebui.metering",
        "DetailType": "usage",
        "Detail": json.dumps(detail),
    } for detail in details[start:start + 10]]
    answer = json.loads(subprocess.run(
        ["aws", "events", "put-events", "--entries", json.dumps(entries), "--output", "json"],
        check=True, capture_output=True, text=True).stdout)
    print(f"sent {len(entries)}, refused {answer['FailedEntryCount']}")
    if answer["FailedEntryCount"]:
        sys.exit("stopped: read the answer's ErrorCode, then run again")
REPLAY
```

Running it twice, or for a line whose event had arrived after all, changes
nothing: the debit function settles one event once (`DuplicateSettles` counts
the rest), and the event time in `detail` is the one the first send carried,
so the ledger row lands on that day. A line of filter 1.2.0 or later carries its
`usage_scope` and is settled as the event would have been (a line of 1.3.0
with its cache writes, [priced as such](#how-each-token-count-is-priced)): a `message` sum
whose message has since been continued and settled is already inside that
later charge, and adds nothing. A line of filter 1.1.0 has no `usage_scope`
and is settled whole. A line whose `model` is a workspace
model's id was written by a filter before 1.6.0 (from 1.6.0 only where the
filter was not given the model's record) and is settled as an unpriced
record: to charge it, set the line's `model` to the workspace model's base
model before you send it, with the workspace model's id as
`workspace_model`. A line whose `model` is a router's id
(a filter from 1.5.0 writes one only where it was not told which model was called,
an earlier filter for every reply through a router) is settled as an
unpriced record. As with a redrive, in the default
`refund` mode the sweeper has refunded the reservation and the replayed usage
is the only debit; in `settle` mode the sweeper has already debited the
estimate, so compare the swept rows of the period first.

### Roll back enforcement

Redeploy with `--metering --metering-mode observe`. This preserves resources
and accounting. Every decision ENFORCE refuses on is then logged, counted with
`Mode=OBSERVE`, and forwarded.

### Disable capture only

Deactivating the seeded metering function in Open WebUI stops new filter events
but leaves admission active. The capture canary remains green because it begins
at EventBridge; watch for missing real ledger activity and later reconciliation
signals.

### The table outlives the stack

The metering table holds the usage ledger, quota policies, the admin audit
trail, and price overrides. It is retained: deleting the Metering stack, or an
update that would replace the table, leaves the table in the account under its
name (`open-webui-metering`, with the environment prefix when one is set), with
its data, its stream, and point-in-time recovery still enabled. Point-in-time
recovery reaches back 35 days. It keeps billing for storage until you delete
it yourself.

The table also has deletion protection on: DynamoDB refuses to delete it
until you turn that off on the table
(`aws dynamodb update-table --table-name <name> --no-deletion-protection-enabled`).

The rollback of a failed first creation of the stack keeps the table too,
still empty. Delete that empty table (deletion protection off first) before
you deploy again, or the retry stops on a table whose name exists.

A deployment whose table was created before these settings gets them on its
next deploy, as an update in place; the table and its data are not touched.

Because the name is fixed, a Metering stack created later in the same account
and Region does not adopt a retained table. Take an on-demand backup of the
retained table before you deploy metering again.
CloudFormation refuses to
create a table whose name exists and rolls the stack creation back; it is
documented to delete on rollback only what that operation created, which the
retained table is not. Then decide what becomes of the old table:

- **Keep the data:** bring the table under the new stack with a CloudFormation
  resource import, then deploy. `cdk import` does this (see
  [Import existing resources into a stack](https://docs.aws.amazon.com/cdk/v2/guide/cli.html#cli-import)):
  on a stack that does not exist yet it offers every importable resource of
  the template, so import the table alone and decline the rest. The sample
  neither automates nor tests this path; run drift detection on the stack
  afterwards.
- **Start empty:** export or back up what you need, turn the table's deletion
  protection off, delete the table, then deploy.

### De-wire the module

On a deployment that never had the Metering stack, a full deploy without
`--metering` (and without `METERING=on` in `.env`) is all there is to it.

A deployment made with `--metering` has the Metering stack, and there the
module is taken out in three steps, in this order. The order is needed because
the stacks hold each other through CloudFormation exports. The Metering stack
reads two values that the other stacks export only for it: the user pool's ARN
from the Auth stack and the canaries' app client from the Gateway stack. The
Compute stack reads the event bus and the table from the Metering stack.
CloudFormation deletes neither an export that a deployed stack reads nor a
stack that publishes one.

Take `METERING=on` out of `.env` first: `deploy.sh` stops at step 1 while
the line is there, because the deploy of step 3 would read it. Both deploys
keep every other option the deployment uses. The last deploy printed them as
its "Redeploy" command: use that command without `--metering` and
`--metering-mode` (`--profile`, `--region`, `--environment`, `--cpu`,
`--memory`, `--self-signup`, `--waf` and `--no-gateway-group-check` stay; a
deploy without `--waf` takes the web ACL off). The commands below show a
deployment that uses none of them.

1. **Deploy with `--metering-detach`** (`-c metering=detach` for a plain
   `cdk deploy`):

   ```bash
   ./deploy.sh --metering-detach
   ```

   Every stack is deployed as it is without metering: the Gateway stack gets
   the base interceptor back and loses the canaries' group, and the Compute
   stack's new task definition has no metering assets or environment. This
   step also archives the Mantle Projects of the configured groups
   ([Team attribution](#team-attribution)); a later deploy with `--metering`
   creates new ones. The only difference from a deploy without metering is
   that the Auth and Gateway stacks keep the two exports the Metering stack
   reads (and the canaries' app client, which the gateway no longer admits),
   so both updates complete. The Metering stack is not touched. When the step
   ends nothing reads it any more.

2. **Delete the Metering stack.** For a named environment, change the
   `stack=` line to `OpenWebUI-Dev-Metering` or `OpenWebUI-Prod-Metering`;
   the messages quoted below then name that environment's stacks:

   ```bash
   PROFILE=YOUR_PROFILE
   REGION=YOUR_DEPLOYMENT_REGION
   ACCOUNT=$(aws sts get-caller-identity \
     --profile "$PROFILE" --query Account --output text)
   stack=OpenWebUI-Metering
   aws cloudformation describe-stacks \
     --profile "$PROFILE" --region "$REGION" --stack-name "$stack" \
     --query 'Stacks[0].[StackName,StackStatus,StackStatusReason]' \
     --output text &&
   printf 'Type %s to delete it from account %s in %s: ' "$stack" "$ACCOUNT" "$REGION" &&
   read -r answer &&
   [ "$answer" = "$stack" ] &&
   aws cloudformation delete-stack \
     --profile "$PROFILE" --region "$REGION" --stack-name "$stack" &&
   aws cloudformation wait stack-delete-complete \
     --profile "$PROFILE" --region "$REGION" --stack-name "$stack"
   ```

   The stack is deleted only when you type its name. Deleting the Metering
   stack does not delete the metering table (above), which keeps billing for
   what it stores. A stack with termination protection on refuses the
   deletion, and a deletion that fails is read as the deployment guide's
   [cleanup](AWS_DEPLOYMENT_GUIDE.md#cleanup) says, which also names the
   permissions these commands need. One that ends in `DELETE_FAILED` on the
   admin API's permissions is under "Measured" below.

   A deletion that CloudFormation cancels leaves the stack as it was, and
   the `wait` then ends with an error at once (a stack last updated) or polls
   for up to an hour (a stack never updated since it was created): stop it
   and run the `describe-stacks` command again. "Delete canceled. Cannot delete export …
   as it is in use by OpenWebUI-Compute" means step 1 did not complete:
   CloudFormation cancelled the deletion and the stack is as it was. The
   stack keeps that sentence from a deletion tried before step 1, so the
   block may print it before it asks for the name; it counts only when it is
   read after the attempt.

3. **Deploy without either option:**

   ```bash
   ./deploy.sh
   ```

   The Auth and Gateway stacks drop the two exports and the canaries' app
   client. Nothing else changes. Run before step 2, this deploy changes
   nothing: the Auth stack's update rolls back with "Delete canceled. Cannot
   delete export … as it is in use by OpenWebUI-Metering" and `cdk deploy`
   stops there.

Between step 1 and step 2 the Metering stack still stands and still bills.
Its canaries fail at every run, because step 1 deleted the group they put
their user in and the gateway no longer admits their app client, so their
alarms ([Assurance and failure posture](#assurance-and-failure-posture)) go
to `ALARM` and notify until the stack is deleted: do step 2 right after
step 1. The [served check](AWS_DEPLOYMENT_GUIDE.md#the-served-check)
(`servedCheck=on`), where the deployment has it, is admitted by the gateway
in every step and keeps reporting. Inside step 1 the Gateway
stack is updated before the Compute stack, so until the new tasks are running
the old ones still carry the metering environment while the gateway no longer
enforces a quota.

If step 1 rolls back at the Gateway stack with "Cannot delete export … as it
is in use by OpenWebUI-Metering", the Metering stack was last deployed from an
earlier version of the sample that read more from the Gateway stack: deploy
this version once with `--metering`, then start again.

**What the three steps leave.** The metering table stays
([The table outlives the stack](#the-table-outlives-the-stack)), and the
Mantle Projects that step 1 archived stay archived
([Team attribution](#team-attribution)). Three more things stay, because no
stack owns them:

- **The canaries' three users**, in the user pool:
  `metering-block-canary@example.invalid`,
  `metering-capture-canary@example.invalid` and
  `metering-served-canary@example.invalid`. Each canary made its own with
  calls to Cognito, so CloudFormation deletes none of them. After step 1 they
  are in no group (the group `metering-canary` is deleted, and their
  membership with it); after step 2 nothing holds their password, which was
  in a secret of the Metering stack. They count as users of the pool and do
  nothing else. Delete them after step 2 (before it, a canary's next run
  makes its user again), with the pool's ID from the Auth stack's
  `UserPoolId` output and a principal allowed `cognito-idp:AdminDeleteUser`
  on the pool:

  ```bash
  for mode in block capture served; do
    aws cognito-idp admin-delete-user \
      --profile YOUR_PROFILE --region YOUR_DEPLOYMENT_REGION \
      --user-pool-id YOUR_USER_POOL_ID \
      --username "metering-$mode-canary@example.invalid"
  done
  ```

  "User does not exist" for one of the three means that canary never ran;
  the loop goes on to the next. Deleting them is tidying, not a condition of
  a later deploy with `--metering`. That deploy generates a new password, and
  each canary sets its user's password from the new secret at every run,
  for a user it finds in the pool as for one it creates: with the old users
  still in the pool, each canary's first run gives its user the new password
  and signs in with it.
- **The filter `Usage Metering`** (function ID `metering`) in Open WebUI's
  database, active and global, as the seeder wrote it. The tasks that step 1
  starts no longer run the seeder and no longer have `METERING_BUS` and
  `METERING_TABLE` in their environment. The filter reads both names from
  there, so it stays loaded, sends no usage event and reads no counter. The
  exception is a filter whose valves hold a name of their own
  (`METERING_BUS`, `METERING_TABLE`), which the database keeps. From step 1
  the task's role may write to no metering bus and read no metering table,
  so such a filter logs each reply's usage event as dropped
  (`METERING_USAGE_DROP`) and each failed read of the counter as a warning
  (`metering_filter: inlet failed`); the chat goes on. Delete the filter in
  **Admin Panel → Functions**. Delete it there, not only switch it off: a
  later deploy with `--metering` creates the filter, active, when it is
  missing, and changes only the code of one that exists, so a filter left
  switched off stays off and the module records no usage of the application
  until an administrator switches it on.
- **The log groups of the functions the steps delete**
  (`/aws/lambda/<function name>`): those of the Metering stack, and those of
  the three functions step 1 takes out of the Gateway stack (the metering
  interceptor, `open-webui-gw-metering-interceptor`, the Projects provisioner
  and its provider). They are not stack resources, so they stay, with the 30
  days of retention the stacks set on them
  ([Application and Lambda logs](AWS_DEPLOYMENT_GUIDE.md#application-and-lambda-logs)),
  until you delete them.

**Measured.** The three steps were run once, in this order, on a deployment
of the application that had the module on and the
[served check](AWS_DEPLOYMENT_GUIDE.md#the-served-check) on all three lanes
(2026-12-15 and 16):

| Step | What happened |
|---|---|
| 1 | The Gateway stack and then the Compute stack were updated, two minutes apart, and nothing failed. The new tasks carry no `METERING_*` name. Each of the three canaries failed at every hourly run from its next one ("Group not found") and the three alarms went to `ALARM` within the hour, as said above. |
| 2 | The first deletion ended in `DELETE_FAILED` after three and a half minutes. 144 resources were deleted and 16 were refused: the admin API's `AWS::Lambda::Permission` resources on the admin function. CloudFormation asked for all 16 to be removed in the same half second, and each was refused with "The function could not be updated due to a concurrent update operation" (status code 409). Nine more were not reached and stayed in the stack: the admin API, the admin function and the price refresher with their roles and policies, the alerts topic and the table. The stack's two exports were already gone. A second deletion that kept those 16 (`--retain-resources`) ended in `DELETE_COMPLETE` in one minute. It deleted the admin function, and a function's permissions go with it, so nothing of the 16 is left. |
| 3 | The Auth stack lost the export of the user pool's ARN and nothing else. The Gateway stack's change set removed the canaries' app client and changed CDK's own metadata resource, nothing else. The Network, Data and Compute stacks had no changes. |

**Where step 2 ends in `DELETE_FAILED` on those permissions**, the stack is
still there: do step 3 only when it is gone. Run step 2's block again. In
the measured run of the deployment guide's
[cleanup](AWS_DEPLOYMENT_GUIDE.md#cleanup), with one permission refused, the
second ask deleted the stack; whether a plain second ask goes through with
16 refused is not measured. Where it fails again the same way, read what was
not deleted with the cleanup's `describe-stack-events` command, in the same
shell (it uses the block's `PROFILE`, `REGION` and `stack`). The read lists
every attempt, newest first. Its first row with the stack's own name is the
last attempt's, and its reason names the resources that attempt did not
delete ("The following resource(s) failed to delete: […]"). Run the block
once more with `--retain-resources` and those logical IDs, separated by
spaces, put before the `&&` that ends its `delete-stack` command.
CloudFormation takes the option only for a stack in `DELETE_FAILED`. Here
the second ask was already the one with `--retain-resources`, with the 16 of
the first attempt: a plain one was not tried in between.

**How a chat was answered between the steps is not measured by a chat.** No
person's request was sent for the measurement. The served check answered on
all three lanes at each of its 12 hourly runs from before step 1 until after
step 3, and the deployment's monitoring of the application's 5xx responses,
latency and healthy hosts stayed quiet throughout.

**What the steps left, as far as it was read.** The table: active, with
deletion protection and point-in-time recovery on and its time-to-live
attribute set, holding its items, with no write since before step 2. The log
groups: the Metering stack's nine function log groups and the metering
interceptor's, each with 30 days of retention. Not read after the steps: the
canaries' three users, the filter `Usage Metering`, the archived Mantle
Projects, and the log groups of the Projects provisioner and its provider.
What is said of those above is from the templates and the code of the
canaries, the seeder and the filter.

## Known limits

- Per-user USD/RPM policy only; no enforced token or group quota.
- Next-request enforcement: the counter can pass the hard limit by one
  request's estimate. Every admitted request reserves its own, a repeated
  body included.
- A gateway retry of the interceptor cannot be told from a repeated request,
  so it leaves a second estimate, carried until the sweeper closes one
  ([how long](#what-happens-before-a-request)): refunded by default, debited in `settle` mode.
- Input estimate uses serialized bytes rather than provider tokenization.
- All-lane persisted usage is not guaranteed by the interceptor.
- Direct gateway traffic normally refunds after 15 minutes.
- Estimate matching is oldest same-subject/same-model, within a bounded number
  of index pages.
- Two usage events with one response ID are one debit, the first, even when
  their token counts differ (`DuplicateSettleMismatch`). Without a response ID,
  two events with the same key and the same token counts are one debit. Neither
  holds for a `message` sum, which is charged for what it adds to its record.
- What a usage event holds depends on the Open WebUI release
  ([What the usage of a message holds](#what-the-usage-of-a-message-holds)):
  before 0.10.0 a turn with tool calls is charged for its last model call
  only; before 0.12.5 a continued reply is a debit of its own and two
  continuations with equal counts are one debit.
- A reply continued under another model than it began with is charged for its
  earlier calls again, at the new model's rate.
- A reply the user stops sends no usage event; its estimate is closed by the
  sweeper. From Open WebUI 0.12.5 its finished calls are charged if the reply
  is continued.
- A turn with tool calls leaves all but one of its estimates to the sweeper.
- A signed-in user can add usage events under their own identity: Open WebUI's
  `POST /api/chat/completed` runs the outlet on a body the client wrote. Such
  an event is a charge to that user. It cannot lower a charge: the record of
  a message sum is per subject and model, and no event reduces what a counter
  says was used. Like any usage event of that user and model it closes their
  oldest open estimate. Usage that finds no estimate is charged all the same,
  and in `settle` mode the sweeper does not debit an estimate closed this way.
- Missing rates settle at $0 and do not block.
- Requests on the three lanes are asked for, and every call is priced, at
  the standard service tier; the module does not price a call at another
  tier. The values of `service_tier`
  and the role's condition key were measured on two models (one per dialect),
  not on a model that takes `ultrafast` or on reserved capacity.
- Group rollup can double-add when a counter write is applied but answered
  with an error, or when an invocation ends without an answer (a timeout); a
  batch whose write fails part-way is retried from its first failed record.
  A ledger row it cannot read is logged and left out of the group counter.
- Reconciliation is D-2 and covers the stack's account and Region, not the
  deployment: it is not an invoice subsystem, and usage of the endpoint under
  another Region is reported, not compared
  ([what it compares](#what-the-reconciliation-compares)).
- The Claude pipe does not ask for prompt caching, and three points of
  [how cache counts are reported](#how-each-token-count-is-priced) are not
  measured on a deployment.
- Policy expiry is manual.
- No browser test in this repository proves all-lane quota-error presentation.
- The base sample's metering-off isolation is implemented through conditional
  CDK wiring, but no committed synth-diff test currently gates byte identity.

## Implementation map

| Area | Source |
|---|---|
| Admission and request mutation | [`gateway/metering-interceptor/`](../gateway/metering-interceptor/) |
| Usage capture and seeding | [`pipe/metering_filter.py`](../pipe/metering_filter.py), [`pipe/metering_seed.py`](../pipe/metering_seed.py) |
| Settlement | [`metering/debit/`](../metering/debit/) |
| Pricing and coverage | [`metering/pricing/`](../metering/pricing/), [`metering/pricing-refresher/`](../metering/pricing-refresher/) |
| Recovery and derived data | [`metering/sweeper/`](../metering/sweeper/), [`metering/rollup/`](../metering/rollup/), [`metering/reconciler/`](../metering/reconciler/) |
| Assurance | [`metering/canary/`](../metering/canary/) |
| API and UI | [`metering/admin-api/`](../metering/admin-api/), [`console/`](../console/) |
| Infrastructure | [`infra/lib/metering-stack.ts`](../infra/lib/metering-stack.ts), [`infra/lib/metering-console.ts`](../infra/lib/metering-console.ts) |

The dated design investigations and rejected alternatives are indexed under
[`plans/`](plans/README.md). They are historical evidence, not current operator
guidance.
