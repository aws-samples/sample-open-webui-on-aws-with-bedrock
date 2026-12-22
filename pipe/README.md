# Open WebUI runtime integrations

[Documentation home](../docs/README.md) · [Gateway guide](../docs/GATEWAY_INTEGRATION_GUIDE.md) ·
[Metering guide](../docs/METERING.md)

These AWS-authored files configure the separately licensed Open WebUI
application at runtime. They do not modify, fork, vendor, or rebuild upstream
source.

## Files

| File | Installed when | Responsibility |
|---|---|---|
| [`gateway_anthropic_pipe.py`](gateway_anthropic_pipe.py) | Always | Global Claude manifold pipe: direct task-role catalog discovery, per-user gateway invocation, OpenAI↔Anthropic Messages translation, streaming/tools/images/usage. |
| [`seed.py`](seed.py) | Always | Waits for required schema tables, then idempotently installs the Claude pipe and native `gw`/`gwr` connections, and adds `store: false` to Open WebUI's default request parameters where they do not name it (Amazon Bedrock keeps a Responses request for 30 days without it; see [the deployment guide](../docs/AWS_DEPLOYMENT_GUIDE.md#gwr-store)). Uses owner `system` when no admin exists. |
| [`metering_filter.py`](metering_filter.py) | `--metering` | Global inlet/outlet filter: soft-limit snapshot and fail-soft emission of persisted normalized usage to EventBridge. |
| [`metering_seed.py`](metering_seed.py) | `--metering` | Idempotently installs/refreshes the metering filter while preserving operator valve state. |

## Container-start behavior

`infra/lib/compute-stack.ts` packages these files as CDK S3 assets. The Fargate
command downloads the applicable assets, starts their seeders in the
background, and then runs the official image's `bash start.sh` unchanged.

The gateway seeder waits for schema readiness—not a first-admin login. It:

1. upserts the active/global Claude pipe;
2. inserts/reasserts native connection `gw` for Chat Completions;
3. inserts/reasserts native connection `gwr` for Responses;
4. adds `store: false` to the two sets of default request parameters where
   they do not name `store` (a value an administrator gave stays); and
5. leaves model visibility and pipe valve choices under normal Open WebUI
   administration.

`seed.py` reads Open WebUI's connection lists, adds to them and writes them
in one database transaction, under a PostgreSQL advisory transaction lock
(`CONNECTIONS_LOCK`). Tasks that start together therefore add each connection
once. A seeder added later that writes those lists must take that lock in the
same way. The key `store` of the default request parameters is written inside
the same transaction (`seed_store_default`).

Seeder failure is logged but does not intentionally stop application startup.
Validate the integrations separately from the container health check.

## Identity behavior

The native connections use `auth_type: system_oauth`. The Claude pipe reads the
signed-in user's OAuth access token from Open WebUI and presents it to the
AgentCore gateway. AgentCore validates that Cognito token; the gateway IAM role
makes the downstream Mantle call.

Claude discovery is different because the pipe-discovery hook has no user
context: it signs a read-only direct Mantle catalog request with the Fargate
task role. `SIGV4_FALLBACK` is off by default. Enabling it also uses the task
role for inference when no user token exists, bypassing per-user gateway
attribution. The task role the stack deploys holds `bedrock-mantle:ListModels`
on the account's projects in the deployment's Region and nothing else of
Mantle: the fallback is refused (403) until `bedrock-mantle:CreateInference`
is added to it, and discovery in another Region is refused too.

## Claude pipe valves

| Valve | Default | Meaning |
|---|---|---|
| `GATEWAY_INFERENCE_URL` | task environment | AgentCore `/inference` base URL. |
| `TARGET_PREFIX` | `bedrock/` | Gateway target qualifier. |
| `MANTLE_REGION` | task/AWS region | Direct discovery region. The task role may list models in the deployment's Region only. |
| `MODEL_FILTER` | empty | Exact-ID allowlist for discovered available `anthropic.*` models. |
| `MAX_TOKENS_DEFAULT` | `4096` | Messages default when the request omits `max_tokens`. |
| `SIGV4_FALLBACK` | `false` | Opt-in shared task-role inference when no user OAuth token exists. Needs `bedrock-mantle:CreateInference` added to the task role. |
| `EMIT_USAGE` | `true` | Emit final OpenAI-shaped usage data when provider usage is available. |

## Metering capture boundary

The metering filter consumes usage Open WebUI persisted on an assistant
message. Only streamed Chat Completions has `include_usage` forced by the
interceptor; the other lanes depend on provider/upstream normalization. A
capture failure preserves chat and can leave an OPEN estimate for the sweeper.
AWS calls run off the event loop; an event that fails is retried in a task of
its own and, if still refused, logged on one `METERING_USAGE_DROP` line that
[`../docs/METERING.md`](../docs/METERING.md#send-a-dropped-usage-event-again)
shows how to send again.
The event's input is whole, with the tokens read from a prompt cache and
those written to one as parts of it; the Claude pipe reports its usage in
that shape (cache counts inside the input, in `prompt_tokens_details`) and
does not itself ask for caching.
[`../docs/METERING.md`](../docs/METERING.md#how-each-token-count-is-priced)
says how each count is priced.
The capture canary starts at EventBridge and does not test this filter.

See [`../docs/METERING.md`](../docs/METERING.md) before changing capture or
settlement semantics.
