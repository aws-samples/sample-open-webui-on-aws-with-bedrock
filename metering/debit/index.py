# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering debit Lambda — settles usage events against the quota counter.

Triggered by the metering EventBridge bus (detail-type "usage", emitted by the
seeded Open WebUI filter and, for estimates, by the gateway interceptor).

Settlement contract (design §4.2 E2):
  TransactWriteItems {
    Put idempotency row IF attribute_not_exists(pk)  ← first-writer-wins
    Put ledger row      IF attribute_not_exists(pk)
    Update user counter ADD used_usd/actual tokens, subtract the matching estimate
    Update the estimate   OPEN → SETTLED, IF it is still OPEN
  }
The estimate comes off the counter that holds it, the one of the month it was
admitted in. When that is not the month of the usage event (a reply that ends
after a month's last midnight), the transaction holds two counter updates: the
event's month gets the charge, the estimate's month loses the estimate.
The idempotency row (IDEM#<key> / IDEM) does not hold the event time, so a
redelivery of the same usage with another time is still one debit. For a key
that is not a provider response id it also holds the token counts (_settle).
The transaction makes the idempotency guard and the counter increment atomic:
a crash between them cannot drop or double-apply a debit. Group rollups are
NOT in the transaction (hot-partition risk) — the rollup Lambda builds them
from this table's DynamoDB Stream.

Idempotency key preference (design §4.1): provider response id →
(chat_id, message_id) → caller-supplied estimate key.

An event whose `usage_scope` is "message" carries the sum of every model call
made under its message id, not one call's counts. It is settled against a
record of what was already charged (DEBITED#<digest> / DEBITED) instead of an
idempotency row: the charge is the sum less the record (_settle_message_sum).

Environment: TABLE (single-table name), SNS_TOPIC (threshold alerts),
SOFT_DEFAULT/HARD_DEFAULT. Rates come from the DynamoDB pricing catalog
through the shared resolver — no bundled snapshot (Requirement 8.2).
"""

import datetime
import hashlib
import json
import logging
import os
import random
import sys
import time

import boto3
from botocore.exceptions import ClientError

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..")):  # Lambda task root / repo tree
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pricing.identity import parse_model_ref  # noqa: E402
from pricing.resolver import resolve_rate, unwrap_item  # noqa: E402

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLE = os.environ["TABLE"]
SNS_TOPIC = os.environ.get("SNS_TOPIC", "")
CANARY_SUBS = set(filter(None, os.environ.get("CANARY_SUBS", "").split(",")))
# Same precedence list the interceptor uses (config/metering-groups.json order)
# so estimate rows and settled ledger rows agree on billing_group.
GROUP_ORDER = json.loads(os.environ.get("GROUP_ORDER", "[]"))


def _billing_group(groups: list) -> str:
    for configured in GROUP_ORDER:
        if configured in groups:
            return configured
    return "unassigned"

ddb = boto3.client("dynamodb")
sns = boto3.client("sns") if SNS_TOPIC else None
cw = boto3.client("cloudwatch")

# ── Live pricing catalog (DynamoDB) ──────────────────────────────────────────
# Rate precedence is exactly: operator OVERRIDE row → AWS-PUBLISHED row →
# unpriced (Requirement 9.3), resolved by the shared pricing resolver so the
# admission estimate and this settle path can never disagree (Requirement 8.4).
# Catalog rows are cached per-container so the hot settle path stays cheap; the
# published tier is refreshed daily so a 5-min TTL is plenty fresh.
_CATALOG_TTL = int(os.environ.get("PRICING_CACHE_TTL", "300"))
_catalog_cache: dict = {}  # model key -> (fetched_ts, {"override": {...}|None, "published": {...}|None})


def _catalog_entry(model: str) -> dict:
    """OVERRIDE and PUBLISHED rows of one model, cached per container.

    Only a read that answered is cached: "no row" is an answer (the model
    settles unpriced), a read that failed is not. A failed read raises, the
    invocation fails, and the event is retried and then kept in the debit
    queue — it is never settled at 0 USD because the catalog was unreachable.
    """
    hit = _catalog_cache.get(model)
    if hit and time.time() - hit[0] < _CATALOG_TTL:
        return hit[1]
    entry = {"override": None, "published": None}
    resp = ddb.batch_get_item(
        RequestItems={
            TABLE: {
                "Keys": [
                    {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "OVERRIDE"}},
                    {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "PUBLISHED"}},
                ]
            }
        }
    )
    if resp.get("UnprocessedKeys"):
        # a throttled BatchGetItem answers 200 with the keys it did not read
        raise RuntimeError(f"pricing catalog read incomplete for {model}")
    for it in resp.get("Responses", {}).get(TABLE, []):
        sk = it.get("sk", {}).get("S", "")
        if sk == "OVERRIDE":
            entry["override"] = unwrap_item(it)
        elif sk == "PUBLISHED":
            entry["published"] = unwrap_item(it)
    _catalog_cache[model] = (time.time(), entry)
    return entry


# ── Open-estimate lookup ─────────────────────────────────────────────────────
# The estimates index is keyed by state, so every user's OPEN estimate shares
# one partition and the filter on (sub, model) runs after each page is read.
# Pages are followed until a match or the end of the partition; the bound keeps
# one settle inside the function timeout when the partition is very large.
_ESTIMATE_MAX_PAGES = max(1, int(os.environ.get("ESTIMATE_LOOKUP_MAX_PAGES", "10")))


def _find_open_estimate(sub: str, model: str) -> dict | None:
    """Oldest OPEN estimate of (sub, model), or None."""
    kwargs = {
        "TableName": TABLE,
        "IndexName": "estimates",
        "KeyConditionExpression": "#s = :open",
        "FilterExpression": "#sub = :sub AND #m = :model",
        "ExpressionAttributeNames": {"#s": "state", "#sub": "sub", "#m": "model"},
        "ExpressionAttributeValues": {
            ":open": {"S": "OPEN"},
            ":sub": {"S": sub},
            ":model": {"S": model},
        },
        "ScanIndexForward": True,  # oldest first
    }
    for _ in range(_ESTIMATE_MAX_PAGES):
        page = ddb.query(**kwargs)
        items = page.get("Items", [])
        if items:
            return items[0]
        last = page.get("LastEvaluatedKey")
        if not last:
            return None
        kwargs["ExclusiveStartKey"] = last
    log.warning(f"estimate lookup stopped after {_ESTIMATE_MAX_PAGES} pages without a match")
    _metric("EstimateLookupTruncated")
    return None


def _month_window(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m")


def _estimate_window(est: dict, default: str) -> str:
    """The month of the counter that holds an estimate: the `window` the
    interceptor wrote on it; for a row without one, the month of its
    `created_at` (as the sweeper); with neither, `default`."""
    window = est.get("window", {}).get("S")
    if window:
        return window
    if "created_at" in est:
        return _month_window(int(float(est["created_at"]["N"])))
    return default


def _idempotency_key(d: dict) -> str:
    if d.get("response_id"):
        return f"resp#{d['response_id']}"
    if d.get("chat_id") and d.get("message_id"):
        return f"msg#{d['chat_id']}#{d['message_id']}"
    if d.get("estimate_key"):
        return f"est#{d['estimate_key']}"
    return f"ts#{d.get('sub','?')}#{d.get('ts', int(time.time()))}"


def _metric(name: str, value: float = 1, unit: str = "Count", dims: dict | None = None):
    try:
        cw.put_metric_data(
            Namespace="Metering",
            MetricData=[{
                "MetricName": name,
                "Value": value,
                "Unit": unit,
                "Dimensions": [{"Name": k, "Value": v} for k, v in (dims or {}).items()],
            }],
        )
    except Exception as e:  # noqa: BLE001
        log.warning(f"metric {name} failed: {e}")


SCOPE_MESSAGE = "message"
# Rounds of read-record, write-if-unchanged before the invocation fails and the
# event is retried: each lost round means another event of the same message
# was settled in between.
_RECORD_MAX_ROUNDS = 5
_RECORD_COUNTS = ("tokens_in", "tokens_out", "tokens_cached")


def _settle(detail: dict):
    """One usage event. The filter's event of Open WebUI 0.12.5 and later
    (`usage_scope` "message", with chat and message ids) is a running sum; any
    other event (an older filter, an older Open WebUI, the canary, a logged
    drop sent again) holds counts of its own and is settled whole, once."""
    if detail.get("usage_scope") == SCOPE_MESSAGE and detail.get("chat_id") and detail.get("message_id"):
        _settle_message_sum(detail)
        return
    _charge(
        detail,
        int(detail.get("input_tokens", 0)),
        int(detail.get("output_tokens", 0)),
        int(detail.get("cached_tokens", 0)),
    )


def _settle_message_sum(detail: dict):
    """Charge what the event's sums hold beyond what is already charged.

    The record is per subject, chat, message, canonical model and its routing
    (the two things the event's model id says): it stands for tokens this
    subject was charged for this model, so no event under another identity or
    model can stand in for them. `POST /api/chat/completed` runs the filter on a
    body the client wrote, and the client chooses its next message id: a
    record per chat and message alone would let an event sent first, with
    large counts on a cheap or unpriced model, make the real reply free.
    The key is a digest: the ids are the client's, of any length and content.

    Per count the charge is max(0, sum - record) and the record becomes the
    larger of the two. Nothing to charge writes nothing and consumes no
    estimate: a redelivery, a redrive, or an event that arrives after a later
    one of the same message. The record is written in the debit's transaction
    on the condition that it is still what was read, so of two events settled
    at once one is refused, reads again and charges only what is left.
    """
    ref = parse_model_ref(detail.get("model", "unknown"))
    identity = [
        str(detail.get("sub", "unknown")), str(detail["chat_id"]), str(detail["message_id"]),
        ref.key, ref.routing,
    ]
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    record_key = {"pk": {"S": f"DEBITED#{digest}"}, "sk": {"S": "DEBITED"}}
    sums = {
        "tokens_in": int(detail.get("input_tokens", 0)),
        "tokens_out": int(detail.get("output_tokens", 0)),
        "tokens_cached": int(detail.get("cached_tokens", 0)),
    }
    for _ in range(_RECORD_MAX_ROUNDS):
        seen = ddb.get_item(TableName=TABLE, Key=record_key, ConsistentRead=True).get("Item")
        charged = {a: int((seen or {}).get(a, {}).get("N", "0")) for a in _RECORD_COUNTS}
        due = {a: max(0, sums[a] - charged[a]) for a in _RECORD_COUNTS}
        if due["tokens_in"] == 0 and due["tokens_out"] == 0:
            log.info(f"nothing left to charge for message sum {digest[:16]}")
            _metric("DuplicateSettles")
            return
        record = {
            "key": record_key,
            "digest": digest,
            "seen": charged if seen else None,
            "now": {a: max(sums[a], charged[a]) for a in _RECORD_COUNTS},
            "chat_id": str(detail["chat_id"]),
            "message_id": str(detail["message_id"]),
            "ttl": int((seen or {}).get("ttl", {}).get("N", "0")),
        }
        if _charge(detail, due["tokens_in"], due["tokens_out"], due["tokens_cached"], record):
            return
        _metric("MessageSumRaces")
    raise RuntimeError(f"message sum {digest[:16]} changed under {_RECORD_MAX_ROUNDS} settles; the event is retried")


def _charge(detail: dict, tin: int, tout: int, tcached: int, record: dict | None = None) -> bool:
    """Price the counts and write the debit in one transaction. With `record`
    (a message sum) returns False, having written nothing, when the record is
    no longer what the caller read; otherwise True."""
    sub = detail.get("sub", "unknown")
    ts = int(detail.get("ts", time.time()))
    window = _month_window(ts)
    # model ids arrive gateway-qualified ("bedrock/…"), pipe-prefixed
    # ("metering.…"), and possibly inference-profile-prefixed ("global.…") —
    # parse to the catalog key + the routing mode the request actually used
    # (Requirements 2.8, 7.1). Scope variants share one key (Requirement 2.9).
    ref = parse_model_ref(detail.get("model", "unknown"))
    model, routing = ref.key, ref.routing
    tier = detail.get("tier", "standard")
    context = detail.get("context", "default")

    entry = _catalog_entry(model)
    res_in = resolve_rate(entry, "input", tier=tier, routing=routing, context=context)
    res_out = resolve_rate(entry, "output", tier=tier, routing=routing, context=context)
    rin, rout = res_in.per_token(), res_out.per_token()
    unpriced = rin is None or rout is None
    usd = 0.0 if unpriced else round(tin * rin + tout * rout, 8)
    # pricing source drives the ledger's price_source (override|aws-published|unpriced)
    price_source = "unpriced" if unpriced else (
        res_in.source if res_in.source == res_out.source else res_in.source or res_out.source)
    # the version stamp is the offer version of the row that supplied the rate
    # (or the override stamp) — truthful provenance per row (Requirement 8.3)
    price_version = (res_in.version or res_out.version or "none") if not unpriced else "none"
    rate_fallback = bool(res_in.fallback or res_out.fallback)
    if unpriced:
        _metric("UnpricedModel", dims={"Model": model[:64]})
    else:
        if res_in.routing_fallback or res_out.routing_fallback:
            _metric("PricingRoutingFallback", dims={"Model": model[:64]})
        if res_in.tier_fallback or res_out.tier_fallback:
            _metric("PricingTierFallback", dims={"Model": model[:64]})

    # A message sum's ledger row is named by its record and the sums after
    # this debit: each debit of a record raises one of them.
    key = (
        f"sum#{record['digest']}#{record['now']['tokens_in']}#{record['now']['tokens_out']}"
        if record else _idempotency_key(detail)
    )
    day = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    billing_group = _billing_group(detail.get("groups") or [])
    counter_key = {"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}}

    # Settle consumes the caller's OPEN admission estimate. The interceptor's
    # estimate key is a gateway-side hash (sub + body + minute) the app-tier
    # capture can never reconstruct, so matching is by CONTENT, not key: the
    # oldest OPEN estimate for the same (sub, model), found by a filtered GSI
    # query paged to its first match (_find_open_estimate). The matched estimate is ALSO the authoritative
    # source for the gateway-observed lane and the fallback price of unpriced
    # models — the app-tier filter can't see either, so we look it up first and
    # let it fill those in below.
    est_usd = 0.0
    est_used = False
    est_pk = None
    est_lane = None
    est_group = None
    est_window = window
    try:
        est = _find_open_estimate(sub, model)
        if est:
            est_pk = est["pk"]["S"]
            est_usd = float(est.get("usd", {}).get("N", "0"))
            est_lane = est.get("lane", {}).get("S") or None
            est_group = est.get("billing_group", {}).get("S") or None
            est_window = _estimate_window(est, window)
            est_used = True
    except ClientError as e:
        log.warning(f"estimate lookup failed for {key}: {e}")

    # Lane precedence: authoritative gateway estimate → filter-emitted → unknown.
    lane = est_lane or detail.get("lane") or "unknown"
    # billing_group: prefer the estimate's (interceptor resolved it from the JWT
    # at request time), fall back to the group precedence over the event's groups.
    if est_group:
        billing_group = est_group

    # An unpriced model settles at $0 (no mantle SKU — design M3), which reads as
    # "free" in the console. Carry the interceptor's fallback estimate so the UI
    # can show "unpriced (~$X est.)" instead of a bare $0, and flag it explicitly.
    ledger_item = {
        "pk": {"S": f"LEDGER#{day}"},
        "sk": {"S": f"{ts}#{key}"},
        "idem": {"S": key},
        "sub": {"S": sub},
        "billing_group": {"S": billing_group},
        "groups": {"SS": list(set((detail.get("groups") or ["unassigned"])))},
        "model": {"S": model},
        "lane": {"S": lane},
        "tier": {"S": tier},
        "tokens_in": {"N": str(tin)},
        "tokens_out": {"N": str(tout)},
        "tokens_cached": {"N": str(tcached)},
        "rate_in": {"N": str(rin or 0)},
        "rate_out": {"N": str(rout or 0)},
        "price_map_version": {"S": price_version},
        "price_source": {"S": price_source},
        "routing": {"S": routing},
        "usd": {"N": str(usd)},
        "unpriced": {"BOOL": bool(unpriced)},
        "state": {"S": "SETTLED"},
        "source": {"S": detail.get("source", "FILTER")},
        "ttl": {"N": str(ts + 15 * 30 * 24 * 3600)},  # ~15 months
    }
    if rate_fallback:
        # tier/routing/context substitution occurred — auditable (Req 7.9)
        ledger_item["rate_fallback"] = {"BOOL": True}
        matched = res_in.matched_routing or res_out.matched_routing
        if matched and matched != routing:
            ledger_item["matched_routing"] = {"S": matched}
    if record:
        # the row's counts are what this debit charged; these are the message's
        # sums after it. The ids of the message are on the record, not here.
        ledger_item["usage_scope"] = {"S": SCOPE_MESSAGE}
        ledger_item["sum_in"] = {"N": str(record["now"]["tokens_in"])}
        ledger_item["sum_out"] = {"N": str(record["now"]["tokens_out"])}
    if unpriced and est_used and est_usd > 0:
        # non-authoritative gateway estimate, for display only (never summed into used_usd)
        ledger_item["usd_estimate"] = {"N": str(round(est_usd, 8))}

    # Counter model: total-in-force = used_usd + est_usd. Settlement moves the
    # matched estimate out of est_usd and the actual into used_usd. The w stamp
    # projects the counter into the by-window GSI (admin console reads, D4).
    # The actual goes to the month of the event; the estimate comes off the
    # counter the interceptor added it to, the month of its admission. They
    # are one counter except for a reply that ends in the month after its
    # request, or an event of a month's first minutes matched to an estimate
    # of the month before: then the estimate's counter has an update of its
    # own in the transaction, and the event's counter's est_usd, which never
    # held this estimate, is not written.
    est_elsewhere = est_used and est_window != window
    values = {
        ":d": {"N": str(round(usd, 8))},
        ":i": {"N": str(tin)},
        ":o": {"N": str(tout)},
        ":one": {"N": "1"},
        ":now": {"N": str(ts)},
        ":w": {"S": window},
    }
    # Idempotency is a row of its own, without the event time: the ledger's
    # sort key starts with that time, so it cannot tell a redelivery that
    # carries another time from a new debit. A provider response id names one
    # model call, so it is the whole key. Any other key (message ids, estimate
    # key, sub + time) can be shared by two calls — a reply continued on the
    # same message runs a new call under the same message id — so the row also
    # carries the event's token counts: the same event again is one debit, an
    # event with other counts is a debit of its own. The row has no sub, state
    # or w attribute, so no index and no ledger read ever sees it.
    idem_pk = f"IDEM#{key}" if key.startswith("resp#") else f"IDEM#{key}#{tin}#{tout}"
    idem_key = {"pk": {"S": idem_pk}, "sk": {"S": "IDEM"}}
    idem_put = {
        "Put": {
            "TableName": TABLE,
            "Item": {
                **idem_key,
                "ledger_pk": ledger_item["pk"],
                "ledger_sk": ledger_item["sk"],
                "ttl": ledger_item["ttl"],
            },
            "ConditionExpression": "attribute_not_exists(pk)",
        }
    }
    # The ledger put keeps its own condition: a row settled before the
    # idempotency row existed still refuses a redelivery with the same time.
    ledger_put = {
        "Put": {
            "TableName": TABLE,
            "Item": ledger_item,
            "ConditionExpression": "attribute_not_exists(pk)",
        }
    }

    def _counter_update(with_estimate: bool) -> dict:
        expr = "ADD used_usd :d, used_in :i, used_out :o, req_count :one SET updated_at = :now, w = :w"
        vals = dict(values)
        if with_estimate:
            expr += ", est_usd = if_not_exists(est_usd, :zero) - :e"
            vals[":e"] = {"N": str(est_usd)}
            vals[":zero"] = {"N": "0"}
        return {
            "Update": {
                "TableName": TABLE,
                "Key": counter_key,
                "UpdateExpression": expr,
                "ExpressionAttributeValues": vals,
            }
        }

    if record:
        # In place of the idempotency row: the record moves to the sums after
        # this debit, if it is still what the charge was computed from. Like
        # that row it has no sub, state or w attribute, and it expires with
        # the last ledger row written under it (an older event sent again
        # does not bring that forward).
        seen = record["seen"]
        record_values = {f":n{i}": {"N": str(record["now"][a])} for i, a in enumerate(_RECORD_COUNTS)}
        if seen:
            record_values.update({f":s{i}": {"N": str(seen[a])} for i, a in enumerate(_RECORD_COUNTS)})
        idem_put = {
            "Update": {
                "TableName": TABLE,
                "Key": record["key"],
                "UpdateExpression": "SET tokens_in = :n0, tokens_out = :n1, tokens_cached = :n2, "
                                    "chat_id = :chat, message_id = :message, updated_at = :now, #ttl = :ttl",
                "ConditionExpression": (
                    "tokens_in = :s0 AND tokens_out = :s1 AND tokens_cached = :s2" if seen
                    else "attribute_not_exists(pk)"
                ),
                "ExpressionAttributeNames": {"#ttl": "ttl"},
                "ExpressionAttributeValues": {
                    **record_values,
                    ":chat": {"S": record["chat_id"]},
                    ":message": {"S": record["message_id"]},
                    ":now": {"N": str(ts)},
                    ":ttl": {"N": str(max(record["ttl"], int(ledger_item["ttl"]["N"])))},
                },
            }
        }

    tx = [idem_put, ledger_put, _counter_update(est_used and not est_elsewhere)]
    if est_elsewhere:
        tx.append(
            {
                "Update": {
                    "TableName": TABLE,
                    "Key": {"pk": {"S": f"USE#{sub}#{est_window}"}, "sk": {"S": "COUNTER"}},
                    "UpdateExpression": "SET est_usd = if_not_exists(est_usd, :zero) - :e, updated_at = :now, w = :w",
                    "ExpressionAttributeValues": {
                        ":e": {"N": str(est_usd)},
                        ":zero": {"N": "0"},
                        ":now": {"N": str(ts)},
                        ":w": {"S": est_window},
                    },
                }
            }
        )
    if est_used and est_pk:
        tx.append(
            {
                "Update": {
                    "TableName": TABLE,
                    "Key": {"pk": {"S": est_pk}, "sk": {"S": "EST"}},
                    "UpdateExpression": "SET #s = :settled",
                    "ConditionExpression": "#s = :open",
                    "ExpressionAttributeNames": {"#s": "state"},
                    "ExpressionAttributeValues": {
                        ":settled": {"S": "SETTLED"},
                        ":open": {"S": "OPEN"},
                    },
                }
            }
        )
    try:
        ddb.transact_write_items(TransactItems=tx)
    except ClientError as e:
        if "TransactionCanceled" not in str(e) and "ConditionalCheckFailed" not in str(e):
            raise
        codes = [r.get("Code") for r in e.response.get("CancellationReasons") or []]
        if codes and "ConditionalCheckFailed" not in codes:
            # cancelled by a concurrent write or throttling, not by one of our
            # conditions: nothing was read wrong, so let the retry settle it whole
            raise
        if record:
            # Either the record moved (another event of the message was settled
            # since the read: the caller reads again) or the matched estimate
            # was swept or settled (the charge still lands, without it).
            def _record_moved() -> bool:
                item = ddb.get_item(TableName=TABLE, Key=record["key"], ConsistentRead=True).get("Item")
                now = {a: int(item[a]["N"]) for a in _RECORD_COUNTS} if item else None
                return now != record["seen"]

            if _record_moved():
                return False
            if not est_used:
                raise  # the record stands and there is no estimate: not a condition this code set
            log.info(f"estimate raced for {key}; settling without estimate consumption")
            try:
                ddb.transact_write_items(TransactItems=[idem_put, ledger_put, _counter_update(False)])
            except ClientError as e2:
                reasons = [r.get("Code") for r in e2.response.get("CancellationReasons") or []]
                if "ConditionalCheckFailed" in reasons and _record_moved():
                    return False
                raise
        else:
            # Two distinct condition failures:
            #  (a) the idempotency row (or, for a debit older than that row, the
            #      ledger row) exists → duplicate event (EventBridge at-least-once,
            #      or a redrive of the queue) — done, nothing is written;
            #  (b) the matched estimate was concurrently swept/settled → retry once
            #      WITHOUT the estimate branch (the actual still must land).
            idem = ddb.get_item(TableName=TABLE, Key=idem_key, ConsistentRead=True).get("Item")
            settled_key = (
                {"pk": idem["ledger_pk"], "sk": idem["ledger_sk"]} if idem
                else {"pk": ledger_item["pk"], "sk": ledger_item["sk"]}
            )
            settled = ddb.get_item(TableName=TABLE, Key=settled_key, ConsistentRead=True).get("Item")
            if idem or settled:
                log.info(f"duplicate settle skipped for {key}")
                _metric("DuplicateSettles")
                if settled and any(settled.get(a) != ledger_item[a] for a in ("tokens_in", "tokens_out")):
                    # same response id (or same key in the same second), other
                    # usage: not a redelivery of what was settled. Still one debit
                    # (the first), but visible to the operator.
                    log.warning(f"duplicate settle for {key} carries different token counts; first debit kept")
                    _metric("DuplicateSettleMismatch")
                return True
            log.info(f"estimate raced for {key}; settling without estimate consumption")
            ddb.transact_write_items(TransactItems=[idem_put, ledger_put, _counter_update(False)])

    if sub not in CANARY_SUBS:
        _metric("SettledUSD", usd, "None")
        _metric("SettledCalls")
    _threshold_check(sub, window)
    return True


def _resolve_limits(sub: str) -> tuple[float, float]:
    """Policy precedence: USER# override → DEFAULT → env defaults."""
    for scope in (f"USER#{sub}", "DEFAULT"):
        item = ddb.get_item(
            TableName=TABLE, Key={"pk": {"S": f"POLICY#{scope}"}, "sk": {"S": "POLICY"}}
        ).get("Item")
        if item:
            hard = float(item.get("hard_limit_usd", {}).get("N", "0"))
            soft = float(item.get("soft_limit_usd", {}).get("N", str(hard * 0.8)))
            return hard, soft
    return float(os.environ.get("HARD_DEFAULT_USD", "5")), float(os.environ.get("SOFT_DEFAULT_USD", "4"))


# Tries of the threshold stamp: the first, and one more each time DynamoDB
# refuses it because a transaction (an admission, another settlement, the
# sweeper, a reset) holds the counter. Before each further try it waits a
# random time up to STAMP_BACKOFF_S, doubled each time (0.16 s before the
# last), as the interceptor does for its own writes.
STAMP_ATTEMPTS = 5
STAMP_BACKOFF_S = 0.02


def _stamp_counter(**update):
    """The plain write to the counter. A write refused for a transaction's
    hold is tried again; any other error, and the conflict of the last try,
    is raised."""
    for attempt in range(STAMP_ATTEMPTS):
        try:
            ddb.update_item(**update)
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "TransactionConflictException" or attempt + 1 == STAMP_ATTEMPTS:
                raise
        time.sleep(random.uniform(0, STAMP_BACKOFF_S * 2 ** attempt))  # nosec B311 — jitter, not a secret


def _threshold_check(sub: str, window: str):
    """Post-settle: stamp resolved limits onto the counter (the inlet's
    single-GetItem soft-warn snapshot reads them there) + 80/100% alerts."""
    try:
        hard, soft = _resolve_limits(sub)
        item = ddb.get_item(
            TableName=TABLE,
            Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        ).get("Item") or {}
        used = float(item.get("used_usd", {}).get("N", "0")) + max(0.0, float(item.get("est_usd", {}).get("N", "0")))
        stamped_hard = float(item.get("hard_limit_usd", {}).get("N", "-1"))
        already = item.get("alerted", {}).get("S", "")
        level = "" if hard <= 0 else ("100" if used >= hard else ("80" if used >= 0.8 * hard else ""))

        if abs(stamped_hard - hard) > 1e-9 or (level and level != already):
            expr = "SET hard_limit_usd = :h, soft_limit_usd = :s"
            vals = {":h": {"N": str(hard)}, ":s": {"N": str(soft)}}
            if level and level != already:
                expr += ", alerted = :l"
                vals[":l"] = {"S": level}
            _stamp_counter(
                TableName=TABLE,
                Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
                UpdateExpression=expr,
                ExpressionAttributeValues=vals,
            )
        if sns and level and level != already:
            sns.publish(
                TopicArn=SNS_TOPIC,
                Subject=f"Metering: user at {level}% of quota",
                Message=json.dumps({"sub": sub, "window": window, "used_usd": used, "hard_limit_usd": hard}),
            )
    except Exception as e:  # noqa: BLE001
        busy = isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "TransactionConflictException"
        # the settlement stands either way; the stamp and the alert are
        # written by the next settlement of this user
        log.warning(f"threshold check {'found the counter busy' if busy else 'failed'} for {sub}: {e}")


def handler(event, context):
    detail = event.get("detail") or {}
    if not detail:
        log.warning("no detail on event; skipping")
        return
    _settle(detail)
