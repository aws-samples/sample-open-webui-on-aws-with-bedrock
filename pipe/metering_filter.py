# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
title: Usage Metering
id: metering
description: Captures per-message token usage to the metering EventBridge bus and shows soft-quota warnings. Part of the opt-in metering module (docs/METERING.md); enforcement lives at the gateway, not here.
version: 1.6.0
license: MIT-0
"""

# Global filter function seeded by pipe/metering_seed.py when the metering
# module is enabled. Two jobs. Neither holds Open WebUI's event loop: every
# AWS call runs in a worker thread, on a client with short timeouts.
#
#   outlet() — the METERING capture point. Open WebUI hands the completed
#     message list (including the normalized per-message `usage` the app
#     persisted from the stream) to outlet filters after every chat turn, for
#     every model — native connections and pipes alike. We forward one compact
#     usage event per assistant message to the metering EventBridge bus. The
#     debit Lambda (infra) settles it against the interceptor's admission
#     estimate, keyed by the same idempotency scheme (design §4.1/§4.2).
#     The outlet builds the event and returns; a task of its own sends it,
#     retries a failure with backoff inside USAGE_EVENT_ATTEMPTS and
#     USAGE_EVENT_DEADLINE_SECONDS, and logs an event that is still refused
#     on one line (DROP_MARKER, then JSON) that docs/METERING.md shows how to
#     send again. The line holds ids, group names, the model and token counts:
#     no prompt, no reply, no email address.
#     The counts are Open WebUI's sums over the model calls (`input_tokens`,
#     `output_tokens`), not the last call's (`prompt_tokens`,
#     `completion_tokens`), and `usage_scope` says what they sum: every call
#     made under the message id (Open WebUI 0.12.5 and later, where a
#     continued reply starts from the message's stored usage) or this turn's
#     calls alone (before). The debit function charges a `message` sum less
#     what it already charged for the message.
#     `input_tokens` is the whole input. `cached_tokens` (read from a cache)
#     and `cache_write_tokens` (written to one) are parts of it, each priced
#     by the debit function at its own rate. A usage that reports them beside
#     the input (the Anthropic names) is sent with them added to it.
#     A reply through a router model (Open WebUI's own: a model that passes
#     each chat to one of several) is sent under the model the router chose,
#     the model that was called: its price, its estimate. Open WebUI hands
#     the outlet the router's id and record, with the id of the model that
#     was called in its metadata; the inlet keeps the choice and the chosen
#     model's base model for the outlet of the same turn (ROUTER_OWNER and
#     what follows it, below).
#     A reply whose model neither names is sent under the router's id,
#     which has no price: a row at USD 0 and the unpriced-model alarm, with
#     one log line, not an event left out.
#     A reply through a workspace model (Workspace > Models: a name, a prompt
#     and settings on top of a base model) is sent under its base model, the
#     model the connection was called with: its price, its estimate. The
#     workspace model's own id, a name its maker chose, goes beside it as
#     `workspace_model`. The base is read from the record Open WebUI hands
#     the outlet (`__model__`, `info.base_model_id`); for a workspace model a
#     router chose, from what the inlet kept. Where the base is not known the
#     event goes under the workspace model's id, with no price.
#
#   inlet() — the SOFT-WARN UX. Reads a cached quota snapshot from DynamoDB
#     (own counter row only) and emits a toast at >= the warn threshold.
#     WARN-ONLY BY DESIGN: the inlet never raises — the gateway interceptor is
#     the sole enforcement wall (a raise here from a stale snapshot would
#     outlive operator resets; see 02-DESIGN §4.2 E3).
#     It also keeps a router's choice for the outlet (above), before the
#     warning and whatever becomes of it.
#
# Failure contract: metering must never break chat. Every code path swallows
# its own exceptions and logs one line.

__filter_version__ = "1.6.0"

import asyncio
import json
import logging
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)

from pydantic import BaseModel, Field

try:
    import boto3
    from botocore.config import Config as _BotoConfig
except Exception:  # pragma: no cover - boto3 ships in the official image
    boto3 = None

EVENT_SOURCE = "openwebui.metering"
EVENT_DETAIL_TYPE = "usage"

# First word of the one log line written for a usage event that was not
# delivered. docs/METERING.md ("Send a dropped usage event again") reads it.
DROP_MARKER = "METERING_USAGE_DROP"

# One network attempt per call: the retry policy is this file's, so the time a
# call can take is these two numbers and nothing botocore adds.
CONNECT_TIMEOUT_SECONDS = 2
READ_TIMEOUT_SECONDS = 5
BACKOFF_BASE_SECONDS = 0.5
BACKOFF_CAP_SECONDS = 8.0
# Deliveries in flight at once. Each lives at most the deadline plus one call,
# so this is reached only when the bus refuses for that long under load; an
# event past it is logged as dropped at once instead of queued without end.
MAX_PENDING_DELIVERIES = 200
# The filter's own worker threads, not asyncio's default pool, which Open WebUI
# uses too: a bus that hangs must not take the application's threads, nor the
# inlet's read wait behind the outlet's sends.
EVENT_WORKERS = 4
SNAPSHOT_WORKERS = 2
# After a failed snapshot read, do not read again for this long: a table that
# does not answer must not cost every chat turn the read timeout.
SNAPSHOT_RETRY_SECONDS = 60


# Open WebUI 0.12.5 is the first release whose stream handler starts a continued
# reply from the usage the message already holds (utils/middleware.py,
# `usage = normalize_usage((message or {}).get('usage') or {}) if
# existing_output else None`): from it the usage of a message is the sum of
# every model call made under its id. Before it the sum is of one turn's calls.
MESSAGE_SCOPE_FROM = (0, 12, 5)
SCOPE_MESSAGE = "message"
SCOPE_TURN = "turn"


def _open_webui_version():
    from open_webui.env import VERSION

    return VERSION


def _scope_of(version) -> str:
    """`turn` for a release before MESSAGE_SCOPE_FROM, else `message`. Raises
    on a version that does not start with three numbers."""
    found = re.match(r"v?(\d+)\.(\d+)\.(\d+)", str(version).strip())
    if not found:
        raise ValueError("not a three-part version")
    numbers = tuple(int(n) for n in found.groups())
    return SCOPE_MESSAGE if numbers >= MESSAGE_SCOPE_FROM else SCOPE_TURN


def _count(usage: dict, summed: str, alias: str) -> int:
    """The summed count; the alias only where the sum is absent. After a turn
    of several model calls the alias holds the last call's count."""
    value = usage.get(summed)
    if value is None:
        value = usage.get(alias)
    return int(value or 0)


# The cache counts of the OpenAI shapes, inside the input: Chat Completions
# reports them in `prompt_tokens_details`, Responses in `input_tokens_details`
# (which Open WebUI also copies to `prompt_tokens_details`).
_DETAIL_MAPS = ("prompt_tokens_details", "input_tokens_details")


def _detail_count(usage: dict, name: str) -> int:
    """The larger of the two maps' counts, never their sum: where both hold a
    count it is one count, copied."""
    found = 0
    for key in _DETAIL_MAPS:
        held = usage.get(key)
        if isinstance(held, dict):
            found = max(found, int(held.get(name) or 0))
    return found


def _input_counts(usage: dict) -> tuple[int, int, int]:
    """(whole input, read from a cache, written to a cache). The two cache
    counts are parts of the whole. The Anthropic names report them beside the
    input, so they are read only where neither map holds a cache count, and
    are then added to the input."""
    whole = max(0, _count(usage, "input_tokens", "prompt_tokens"))
    read = max(0, _detail_count(usage, "cached_tokens"))
    written = max(0, _detail_count(usage, "cache_write_tokens"))
    if not read and not written:
        read = max(0, int(usage.get("cache_read_input_tokens") or 0))
        written = max(0, int(usage.get("cache_creation_input_tokens") or 0))
        whole += read + written
    return whole, read, written


def _base_model_id(model) -> str:
    """The base model of a workspace model, from the record Open WebUI hands
    a filter as `__model__` (`info.base_model_id`, the row of the workspace
    model). "" for a model that has none and for anything that is no such
    record. Raises nothing."""
    info = model.get("info") if isinstance(model, dict) else None
    base = info.get("base_model_id") if isinstance(info, dict) else None
    return base if isinstance(base, str) and base.strip() else ""


# A router model, read and run at Open WebUI v0.14.0. Its record is
# `owned_by: "router"` (utils/models.py). utils/middleware.py
# process_chat_payload resolves it before the inlet filters run: the inlet is
# given the chosen model's id as `selected_model_id` in the metadata
# (`__metadata__`) and the chosen model's record as `__model__`. After the
# inlet filters it writes the id of the model it calls as `model_id` into the
# same metadata. outlet_filter_handler hands the outlet the router's id and
# record, with that metadata: `model_id` is there in a chat and in a call
# without one, `selected_model_id` only in a chat, and the chosen model's
# record, which names a workspace model's base model, never. So the outlet
# takes the id from its own metadata and the base model from what the inlet
# kept for the same turn; where its metadata names no other model than the
# router it stands on what the inlet kept alone. The inlet and the outlet of
# one turn run in one process, with the same chat and message id. These are
# names read from Open WebUI: nothing is imported from it and no table of it
# is read.
ROUTER_OWNER = "router"
ROUTER_CHOICE_KEY = "selected_model_id"
ROUTER_CALLED_KEY = "model_id"
# The base model of each model a router chose, by the chosen model's id, as
# the last inlet that was handed its record read it: "" for a model that has
# none. It serves a reply that has no turn to keep its choice under (a call
# that is not a chat's, with no message id): the inlet of the same call wrote
# it. Past this many ids the oldest goes, and a reading older than
# ROUTER_BASE_AGE_SECONDS is not used: the model may have another base by then.
ROUTER_BASES_KEPT = 4096
ROUTER_BASE_AGE_SECONDS = 3600
# Longest id sent as `workspace_model`: a name a person chose, not a price key.
WORKSPACE_MODEL_ID_MAX = 256
# Choices kept between an inlet and its outlet. A turn whose outlet does not
# come, or comes with no usage or with no bus to send to, leaves one behind;
# past this many the oldest goes, and a reply whose choice went is named by
# the outlet's metadata alone.
ROUTER_CHOICES_KEPT = 4096


def _is_router(model) -> bool:
    return isinstance(model, dict) and model.get("owned_by") == ROUTER_OWNER


def _turn_key(user, meta):
    """What an inlet and the outlet of the same turn both hold: the user, the
    chat and the reply's message id. None where there is no message id (a
    call that is not a chat's) or anything is not text. Raises nothing."""
    if not isinstance(meta, dict) or not isinstance(user, dict):
        return None
    key = (user.get("id"), meta.get("chat_id") or "", meta.get("message_id"))
    if not all(isinstance(part, str) for part in key) or not key[0] or not key[2]:
        return None
    return key


class _DeadlinePassed(Exception):
    """A send that waited for a worker thread until after its deadline."""


def _error_code(err: BaseException) -> str:
    """The service's error code when there is one, else the class name. Never
    the message: the drop line carries no free text."""
    if isinstance(err, _DeadlinePassed):
        return "Deadline"
    response = getattr(err, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        if code:
            return str(code)
    return err.__class__.__name__


def _retryable(err: BaseException) -> bool:
    """A refusal the service will repeat (4xx other than throttling: no
    grant, no such bus, a malformed entry) is not retried."""
    if isinstance(err, _DeadlinePassed):
        return False
    response = getattr(err, "response", None)
    if not isinstance(response, dict):
        return True  # connection, timeout, anything without an answer
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0
    code = str((response.get("Error") or {}).get("Code") or "")
    if status == 429 or "Throttl" in code or "TooManyRequests" in code:
        return True
    return not 400 <= int(status) < 500


class Filter:
    class Valves(BaseModel):
        priority: int = Field(default=100, description="Filter execution priority (runs after content filters).")
        METERING_BUS: str = Field(
            default=os.environ.get("METERING_BUS", ""),
            description="EventBridge bus name for usage events. Defaults to the METERING_BUS task env var set by the CDK metering stack.",
        )
        METERING_TABLE: str = Field(
            default=os.environ.get("METERING_TABLE", ""),
            description="DynamoDB table for the inlet's soft-warn quota snapshot (read-only, own row).",
        )
        AWS_REGION_NAME: str = Field(
            default=os.environ.get("METERING_REGION", os.environ.get("AWS_REGION", "us-east-1")),
            description="Region for the bus/table clients.",
        )
        WARN_SNOOZE_SECONDS: int = Field(
            default=3600,
            description="Do not repeat the soft-warn toast for the same user within this window.",
        )
        WARN_READ_TIMEOUT_SECONDS: float = Field(
            default=2.0,
            description="Longest the inlet waits for the quota snapshot before letting the chat turn go on without a warning.",
        )
        USAGE_EVENT_ATTEMPTS: int = Field(
            default=4,
            description="How many times a usage event is sent before it is logged as dropped.",
        )
        USAGE_EVENT_DEADLINE_SECONDS: float = Field(
            default=20.0,
            description="No new attempt to send a usage event starts later than this after the first. The chat turn never waits for it.",
        )

    def __init__(self):
        self.valves = self.Valves()
        self._events = None
        self._ddb = None
        self._warned_at: dict[str, float] = {}
        # A router's choice, from the inlet to the outlet of the same turn:
        # _turn_key -> (the chosen model's id, its base model's id, "" where
        # it has none, None where the inlet was not given its record).
        # Read and written on the event loop only.
        self._router_choices: dict[tuple, tuple] = {}
        # The base model of a model a router chose: its id -> (its base
        # model's id or "", time.monotonic() of the reading); ROUTER_BASES_KEPT.
        # The event loop only.
        self._router_bases: dict[str, tuple] = {}
        self._usage_scope = None  # read once, at the first usage event
        self._snapshot_retry_at = 0.0
        # Strong references: the event loop holds a task only weakly.
        self._deliveries: set = set()
        self._sleep = asyncio.sleep
        self._now = time.monotonic
        self._client_lock = threading.Lock()
        # Threads start with the first call, not here.
        self._event_pool = ThreadPoolExecutor(max_workers=EVENT_WORKERS, thread_name_prefix="metering-events")
        self._snapshot_pool = ThreadPoolExecutor(max_workers=SNAPSHOT_WORKERS, thread_name_prefix="metering-snapshot")

    # ------------------------------------------------------------------ #
    # lazy clients (filter loads at app boot; region/bus come from env)
    # ------------------------------------------------------------------ #

    # Called in worker threads only: making a client reads its service model
    # from disk. One at a time: boto3's default session is shared.

    def _client(self, service):
        return boto3.client(
            service,
            region_name=self.valves.AWS_REGION_NAME,
            config=_BotoConfig(
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                read_timeout=READ_TIMEOUT_SECONDS,
                retries={"total_max_attempts": 1, "mode": "standard"},
            ),
        )

    def _events_client(self):
        with self._client_lock:
            if self._events is None and boto3 is not None:
                self._events = self._client("events")
            return self._events

    def _ddb_client(self):
        with self._client_lock:
            if self._ddb is None and boto3 is not None:
                self._ddb = self._client("dynamodb")
            return self._ddb

    def _read_counter(self, sub: str, window: str):
        """Worker thread: the caller's own counter row, or None."""
        ddb = self._ddb_client()
        if ddb is None:
            return None
        resp = ddb.get_item(
            TableName=self.valves.METERING_TABLE,
            Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
            ProjectionExpression="used_usd, est_usd, soft_limit_usd, hard_limit_usd",
        )
        return resp.get("Item")

    def _put_events(self, entries: list, deadline: float) -> dict:
        """Worker thread: one PutEvents call, unless the wait for this thread
        already took the send past its deadline."""
        if self._now() > deadline:
            raise _DeadlinePassed()
        return self._events_client().put_events(Entries=entries)

    def _scope(self) -> str:
        """What the usage of a message sums on this Open WebUI. A version that
        cannot be read is `message`, the current releases' meaning, with one
        log line."""
        if self._usage_scope is None:
            try:
                self._usage_scope = _scope_of(_open_webui_version())
            except Exception as e:  # noqa: BLE001
                self._usage_scope = SCOPE_MESSAGE
                log.warning(
                    f"metering_filter: Open WebUI's version could not be read ({e.__class__.__name__}); "
                    f"usage is sent as the sum of a message's model calls (usage_scope={SCOPE_MESSAGE})"
                )
        return self._usage_scope

    def _emit_capture_failure(self, err: Exception, where: str):
        log.warning(f"metering_filter: {where} failed (chat unaffected): {err.__class__.__name__}: {err}")

    @staticmethod
    def _oauth_sub(user: dict) -> str:
        """The Cognito subject — the SAME identity the gateway interceptor
        counters key on. Open WebUI's UserModel carries it as
        oauth = {"<provider>": {"sub": "..."}} (observed in v0.10.x; no flat
        oauth_sub field as of that release — the nested walk plus the fallback
        below tolerate shape changes). Fall back to the app-internal user id
        (attribution still works, but won't join with interceptor-side
        counters)."""
        oauth = user.get("oauth") or {}
        if isinstance(oauth, dict):
            for entry in oauth.values():
                if isinstance(entry, dict) and entry.get("sub"):
                    return str(entry["sub"])
        return str(user.get("id") or "unknown")

    @staticmethod
    async def _group_names(user: dict) -> list:
        """The user's Open WebUI groups (synced from cognito:groups when OAuth
        group management is on). model_dump() has no groups field, so query
        the Groups table; failure just means 'unassigned'."""
        try:
            from open_webui.models.groups import Groups

            groups = await Groups.get_groups_by_member_id(user.get("id") or "")
            return [g.name for g in groups]
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------------ #
    # inlet — soft-warn toast only; NEVER raises
    # ------------------------------------------------------------------ #

    def _keep_router_choice(self, user, meta, model):
        """The model a router chose for this turn, kept for the outlet. Does
        nothing where the metadata names no choice, which in Open WebUI
        v0.14.0 is every turn that is not a router's. Raises nothing."""
        try:
            chosen = meta.get(ROUTER_CHOICE_KEY) if isinstance(meta, dict) else None
            if not isinstance(chosen, str) or not chosen:
                return
            # The record is the chosen model's only when it says so itself.
            its_record = isinstance(model, dict) and model.get("id") == chosen
            # None: this inlet was not given the chosen model's record.
            base = _base_model_id(model) if its_record else None
            if its_record:
                # By the model's id, for a call with no turn to keep it under.
                self._router_bases.pop(chosen, None)  # the newest reading is the last to go
                self._router_bases[chosen] = (base, time.monotonic())
                while len(self._router_bases) > ROUTER_BASES_KEPT:
                    del self._router_bases[next(iter(self._router_bases))]
            key = _turn_key(user, meta)
            if key is None:
                return
            self._router_choices.pop(key, None)  # a turn run again is the newest
            self._router_choices[key] = (chosen, base)
            while len(self._router_choices) > ROUTER_CHOICES_KEPT:
                del self._router_choices[next(iter(self._router_choices))]
        except Exception as e:  # noqa: BLE001
            self._emit_capture_failure(e, "inlet (router choice)")

    def _router_base(self, chosen):
        """The base model an inlet of this task last read for a model a
        router chose ("" where it has none). None where none did, or longer
        ago than ROUTER_BASE_AGE_SECONDS: a workspace model can be given
        another base model, and an old reading is not charged on."""
        reading = self._router_bases.get(chosen)
        if not reading or time.monotonic() - reading[1] > ROUTER_BASE_AGE_SECONDS:
            return None
        return reading[0]

    def _router_choice(self, user, meta, model):
        """For the outlet of a reply through a router: the id of the model
        that was called and its base model's: "" where it has none, None
        where no inlet of this task read the model's record, for the turn or
        under its id within ROUTER_BASE_AGE_SECONDS. None in place of the
        pair where neither the metadata nor the inlet says which model it
        was, and for a record that is no router's. What the inlet kept for
        the turn is taken out either way. Raises nothing."""
        try:
            key = _turn_key(user, meta)
            kept = self._router_choices.pop(key, None) if key is not None else None
            if not _is_router(model):
                return None
            called = meta.get(ROUTER_CALLED_KEY) if isinstance(meta, dict) else None
            if isinstance(called, str) and called and called != model.get("id"):
                # The metadata is this reply's own. What was kept adds the
                # base model only where it is of the same model.
                if kept and kept[0] == called and kept[1] is not None:
                    return kept
                return (called, self._router_base(called))
            if kept and kept[1] is None:
                return (kept[0], self._router_base(kept[0]))
            return kept
        except Exception as e:  # noqa: BLE001
            self._emit_capture_failure(e, "outlet (router choice)")
            return None

    async def inlet(
        self,
        body: dict,
        __user__: dict | None = None,
        __event_emitter__=None,
        __metadata__: dict | None = None,
        __model__: dict | None = None,
    ) -> dict:
        self._keep_router_choice(__user__, __metadata__, __model__)
        try:
            if not (self.valves.METERING_TABLE and __user__ and __event_emitter__):
                return body
            sub = self._oauth_sub(__user__ or {})
            if not sub or sub == "unknown":
                return body
            now = time.time()
            if now - self._warned_at.get(sub, 0) < self.valves.WARN_SNOOZE_SECONDS:
                return body
            if boto3 is None or now < self._snapshot_retry_at:
                return body
            window = time.strftime("%Y-%m")
            try:
                item = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(self._snapshot_pool, self._read_counter, sub, window),
                    timeout=self.valves.WARN_READ_TIMEOUT_SECONDS,
                )
            except Exception:
                self._snapshot_retry_at = now + SNAPSHOT_RETRY_SECONDS
                raise
            if not item:
                return body
            # A negative est_usd (left by an earlier version; docs/METERING.md,
            # Counter reset) counts as 0, as in the gateway's check on recorded
            # spend and the admin API's totals.
            est = max(0.0, float(item.get("est_usd", {}).get("N", "0")))
            used = float(item.get("used_usd", {}).get("N", "0")) + est
            soft = float(item.get("soft_limit_usd", {}).get("N", "0"))
            hard = float(item.get("hard_limit_usd", {}).get("N", "0"))
            if soft > 0 and used >= soft:
                pct = int(100 * used / hard) if hard > 0 else 100
                self._warned_at[sub] = now
                await __event_emitter__(
                    {
                        "type": "notification",
                        "data": {
                            "type": "warning",
                            "content": f"You've used {min(pct, 100)}% of your monthly AI policy. "
                            "Future requests may be blocked after recorded usage reaches 100%; "
                            "this is not a guaranteed billing ceiling.",
                        },
                    }
                )
        except Exception as e:  # noqa: BLE001 — warn UX must never break chat
            self._emit_capture_failure(e, "inlet")
        return body

    # ------------------------------------------------------------------ #
    # outlet — the capture point; forwards usage events, never raises
    # ------------------------------------------------------------------ #

    async def outlet(
        self,
        body: dict,
        __user__: dict | None = None,
        __metadata__: dict | None = None,
        __model__: dict | None = None,
    ) -> dict:
        try:
            bus = self.valves.METERING_BUS
            if not bus or boto3 is None:
                return body

            user = __user__ or {}
            meta = __metadata__ or {}
            group_names = await self._group_names(user)
            entries = []
            # outlet receives the FULL message list every turn — only the last
            # assistant message is this turn's completion (earlier ones were
            # already captured on their own turns; settle idempotency would
            # drop re-emits anyway, but don't send them at all).
            assistant_msgs = [m for m in body.get("messages", []) if m.get("role") == "assistant"]
            for msg in assistant_msgs[-1:]:
                usage = msg.get("usage") or {}
                if not usage:
                    continue
                model_id = body.get("model") or msg.get("model") or "unknown"
                record = __model__
                # Taken out by the outlet that has the reply's usage, not by one before it.
                choice = self._router_choice(__user__, __metadata__, __model__)
                if choice:
                    # The model that was called, and the record's one field the base is read from.
                    model_id, record = choice[0], {"info": {"base_model_id": choice[1]}}
                # A workspace model: the connection was called with its base
                # model, and the module's books hold the call under that id.
                workspace_model = ""
                base = _base_model_id(record)
                if base and base != model_id:
                    workspace_model, model_id = model_id, base
                whole, read, written = _input_counts(usage)
                detail = {
                    "sub": self._oauth_sub(user),
                    "user_id": user.get("id") or "unknown",
                    "groups": group_names,
                    "model": model_id,
                    # Lane the request took at the gateway. Open WebUI's chat
                    # turn is always the chat-completions lane; the debit Lambda
                    # will override this with the authoritative lane from the
                    # matched admission estimate when one is found (design §4.2).
                    # Emitting it here keeps filter-only / no-estimate rows
                    # (e.g. the capture canary) from showing "unknown".
                    "lane": "chat/completions",
                    "chat_id": body.get("chat_id") or meta.get("chat_id") or "",
                    "message_id": msg.get("id") or "",
                    # provider response id when the app surfaced one (idempotency key #1)
                    "response_id": (usage.get("id") or msg.get("info", {}).get("id") or "") if isinstance(msg.get("info"), dict) else usage.get("id") or "",
                    "input_tokens": whole,
                    "output_tokens": _count(usage, "output_tokens", "completion_tokens"),
                    "cached_tokens": read,
                    "cache_write_tokens": written,
                    "source": "FILTER",
                    "ts": int(time.time()),
                }
                if detail["input_tokens"] == 0 and detail["output_tokens"] == 0:
                    continue
                if choice and choice[1] is None:
                    log.warning(
                        "metering_filter: a reply through a router model whose chosen model's record "
                        "no inlet of this task kept; its usage is sent under the chosen model's id, "
                        "which has no price if that is a workspace model"
                    )
                if not choice and _is_router(__model__):
                    log.warning(
                        "metering_filter: a reply through a router model whose choice the outlet "
                        "was not given; its usage is sent under the router's id, which has no price"
                    )
                if workspace_model and isinstance(workspace_model, str):
                    # The model the person picked, or a router chose for them.
                    detail["workspace_model"] = workspace_model[:WORKSPACE_MODEL_ID_MAX]
                detail["usage_scope"] = self._scope()
                entries.append(
                    {
                        "Source": EVENT_SOURCE,
                        "DetailType": EVENT_DETAIL_TYPE,
                        "Detail": json.dumps(detail),
                        "EventBusName": bus,
                    }
                )
            if not entries:
                return body

            self._start_delivery(entries[:10])
        except Exception as e:  # noqa: BLE001 — capture must never break chat
            self._emit_capture_failure(e, "outlet")
        return body

    # ------------------------------------------------------------------ #
    # delivery — a task of its own; the chat turn does not wait for it
    # ------------------------------------------------------------------ #

    def _start_delivery(self, entries: list):
        if len(self._deliveries) >= MAX_PENDING_DELIVERIES:
            self._log_dropped(entries, "Backlog", 0)
            return
        coro = self._deliver(entries)
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except Exception as e:  # noqa: BLE001 — no task, so nothing else will log it
            coro.close()
            self._log_dropped(entries, _error_code(e), 0)
            return
        self._deliveries.add(task)
        task.add_done_callback(self._deliveries.discard)

    async def _deliver(self, entries: list):
        """Send the entries; retry what fails with backoff; log what is still
        refused when the attempts or the deadline end. Raises nothing but its
        own cancellation, and logs what it held before that."""
        pending = entries
        attempt = 0
        reason = "Unknown"
        try:
            attempts = max(1, int(self.valves.USAGE_EVENT_ATTEMPTS))
            deadline = self._now() + float(self.valves.USAGE_EVENT_DEADLINE_SECONDS)
            loop = asyncio.get_running_loop()
            while True:
                attempt += 1
                try:
                    resp = await loop.run_in_executor(self._event_pool, self._put_events, pending, deadline)
                    if not resp.get("FailedEntryCount"):
                        return
                    results = resp.get("Entries") or []
                    failed = [(e, r.get("ErrorCode")) for e, r in zip(pending, results) if r.get("ErrorCode")]
                    if failed:
                        pending = [e for e, _ in failed]
                        reason = str(failed[0][1])
                    else:  # a count with no entry to match it: all are suspect
                        reason = "FailedEntry"
                except Exception as e:  # noqa: BLE001
                    reason = _error_code(e)
                    if not _retryable(e):
                        break
                if attempt >= attempts:
                    break
                delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (attempt - 1)) * random.uniform(0.5, 1.0)
                if self._now() + delay >= deadline:
                    break
                await self._sleep(delay)
        except asyncio.CancelledError:
            # The server is stopping. The call in flight may have been
            # accepted; a replay of an accepted event settles nothing twice.
            self._log_dropped(pending, "Cancelled", attempt)
            raise
        except Exception as e:  # noqa: BLE001 — a bad valve, never the chat's problem
            reason = _error_code(e)
        self._log_dropped(pending, reason, attempt)

    @staticmethod
    def _log_dropped(entries: list, reason: str, attempts: int):
        """One line per event: the marker, then JSON whose `detail` is the
        event's detail as it was sent."""
        for entry in entries:
            try:
                line = json.dumps(
                    {"reason": reason, "attempts": attempts, "detail": json.loads(entry["Detail"])},
                    separators=(",", ":"),
                    sort_keys=True,
                )
                log.error(f"{DROP_MARKER} {line}")
            except Exception as e:  # noqa: BLE001
                log.error(f"metering_filter: a dropped usage event could not be logged: {e.__class__.__name__}")
