# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering reconciler — nightly ledger-vs-invoice drift check (design M3).

Runs at ~06:00 UTC comparing day D-2 (Cost Explorer needs ~24h; D-2 avoids
false drift on slow days):

  metered = Σ settled ledger tokens by (model, direction) for day D
  billed  = CE GetCostAndUsage(DAILY, by REGION and USAGE_TYPE) mantle usage
            types × 1000 (unit live-confirmed: 1K tokens/unit), every page,
            filtered to this function's account — query includes both
            "Amazon Bedrock" and any Anthropic legal-entity service names,
            because Claude-on-Bedrock can invoice under the marketplace entity.

Compared, summed under the model, the endpoint's usage types under the
gateway's Region, whatever the tier's words (`standard`, `global-standard`, …):

  input        `…-mantle-input-tokens-<tier>`, against the ledger's input
               without its cache counts (`tokens_in` less `tokens_cached` less
               `tokens_cache_write`)
  output       `…-mantle-output-tokens-<tier>`, against `tokens_out`
  cache_read   `…-mantle-cache-read-tokens-<tier>`, against `tokens_cached`
  cache_write  `…-mantle-cache-write-tokens-<tier>` and the same with a
               lifetime before the tier (`-1h-`, `-30m-`, `-5m-`), all summed,
               against `tokens_cache_write`

A model billed under two tiers on one day has one billed side. The model's
drift is that of the four directions together; the report also holds each
direction's two sides (`directions`). A ledger row written before the cache
counts were priced holds the reads it was told of and no writes.

Left out, and named in the report with their quantities (`left_out`), never
dropped without a trace:

  not_recognised  any other usage type under the gateway's Region that holds
                  `-mantle-`.
  other_region    every usage type that holds `-mantle-` under any other
                  Region, by Region, whatever its form. Not compared: a model
                  metered above its billed side on a day when this holds that
                  model was called in that Region (docs/METERING.md, "What the
                  reconciliation compares").

A ledger row marked `synthetic` (the capture canary's hourly event, settled
with no model call behind it) is on neither side: the report counts such rows
and their tokens apart (`synthetic`).

The ledger's model is the id the request named, without its routing scope; the
bill's is the model without a version suffix. A ledger id that is not billed
under its own name is compared under the first of its aliases
(pricing.identity.id_aliases: the version suffixes peeled one at a time) that
is.

Drift recorded while the tier was one word (`-standard` only) left global
cross-Region usage out. Not measured: the usage type of a geographic profile
(`us.`, `eu.`, …); a form this pattern does not take shows as not_recognised.

Publishes Metering/ReconciliationDriftPct per model and an aggregate; the
alarm thresholds live in the stack (page >5%, floor 100K tokens/day — below
the floor drift is statistically meaningless; a single aborted stream shows
as double-digit %). The unsettled-estimate baseline (aborts, direct callers,
OWUI-internal calls) is reported separately, not mixed into drift.
"""

import datetime
import json
import logging
import os
import re
import sys

import boto3

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..")):  # Lambda task root / repo tree
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pricing.identity import id_aliases  # noqa: E402

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLE = os.environ["TABLE"]
REGION = os.environ.get("MANTLE_REGION", os.environ.get("AWS_REGION", "us-east-1"))
FLOOR_TOKENS = int(os.environ.get("FLOOR_TOKENS", "100000"))

ddb = boto3.client("dynamodb")
ce = boto3.client("ce", region_name="us-east-1")
cw = boto3.client("cloudwatch")

DIRECTIONS = ("input", "output", "cache_read", "cache_write")
# Compared: input and output tokens of the endpoint, any tier of one or more
# words, and its cache reads and cache writes. A write may name its lifetime
# before the tier: the two measured, and the one the price list names.
USAGE_RE = re.compile(
    r"^[A-Z0-9]+-(?P<model>.+)-mantle-"
    r"(?:(?P<direction>input|output|cache-read)-tokens|(?P<write>cache-write)-tokens(?:-(?:1h|30m|5m))?)"
    r"-(?P<tier>[a-z]+(?:-[a-z]+)*)$")
ENDPOINT_MARK = "-mantle-"


def _no_tokens() -> dict:
    return {d: 0 for d in DIRECTIONS}


def _ledger_sums(day: str) -> dict:
    sums: dict = {}
    kwargs = {
        "TableName": TABLE,
        "KeyConditionExpression": "pk = :pk",
        "ExpressionAttributeValues": {":pk": {"S": f"LEDGER#{day}"}},
    }
    unsettled_usd = 0.0
    synthetic = {"rows": 0, "tokens": 0}
    while True:
        page = ddb.query(**kwargs)
        for it in page.get("Items", []):
            state = it.get("state", {}).get("S", "")
            model = it.get("model", {}).get("S", "unknown")
            if it.get("synthetic", {}).get("BOOL"):
                # the capture canary's event: settled, and no model was
                # called, so the bill cannot hold it. Counted apart.
                synthetic["rows"] += 1
                synthetic["tokens"] += (
                    int(it.get("tokens_in", {}).get("N", "0")) + int(it.get("tokens_out", {}).get("N", "0"))
                )
            elif state in ("SETTLED", "SETTLED_AT_ESTIMATE"):
                agg = sums.setdefault(model, _no_tokens())
                # tokens_in is the whole input; the two cache counts are parts
                # of it (never more than it, whatever a row says)
                whole = int(it.get("tokens_in", {}).get("N", "0"))
                read = min(whole, max(0, int(it.get("tokens_cached", {}).get("N", "0"))))
                written = min(whole - read, max(0, int(it.get("tokens_cache_write", {}).get("N", "0"))))
                agg["input"] += whole - read - written
                agg["cache_read"] += read
                agg["cache_write"] += written
                agg["output"] += int(it.get("tokens_out", {}).get("N", "0"))
            else:
                unsettled_usd += float(it.get("usd", {}).get("N", "0"))
        lek = page.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return {"models": sums, "unsettled_usd": unsettled_usd, "synthetic": synthetic}


def _account_of(context) -> str:
    """The account this function runs in, from its own ARN (no extra call)."""
    return context.invoked_function_arn.split(":")[4]


def _billed_sums(day: str, account: str) -> dict:
    end = (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat()
    kwargs = {
        "TimePeriod": {"Start": day, "End": end},
        "Granularity": "DAILY",
        "Metrics": ["UsageQuantity"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "REGION"}, {"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
        # Only what this deployment can have caused: its own account (a payer
        # account's credentials see every member's usage). Cost Explorer fills
        # REGION for the mantle usage types; what is under the Region the
        # gateway calls is compared, what is under another is reported
        # (docs/METERING.md, "What the reconciliation compares").
        # No SERVICE filter: Anthropic-entity line items must not silently
        # exit the comparison (FinOps review #1). The usage-type regex is the
        # mantle selector.
        "Filter": {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [account]}},
    }
    billed: dict = {}
    not_recognised: dict = {}
    other_region: dict = {}
    while True:
        resp = ce.get_cost_and_usage(**kwargs)
        for r in resp.get("ResultsByTime", []):
            for g in r.get("Groups", []):
                region, usage_type = g["Keys"]
                if ENDPOINT_MARK not in usage_type:
                    continue
                amount = float(g["Metrics"]["UsageQuantity"]["Amount"])
                # Not compared is reported as Cost Explorer counts it
                # (thousands of tokens for a token type).
                if region != REGION:
                    under = other_region.setdefault(region, {})
                    under[usage_type] = under.get(usage_type, 0.0) + amount
                    continue
                m = USAGE_RE.match(usage_type)
                if m:
                    direction = "cache_write" if m["write"] else m["direction"].replace("-", "_")
                    billed.setdefault(m["model"], _no_tokens())[direction] += round(amount * 1000)
                else:
                    not_recognised[usage_type] = not_recognised.get(usage_type, 0.0) + amount
        token = resp.get("NextPageToken")
        if not token:
            break
        kwargs["NextPageToken"] = token

    def _in_order(quantities: dict) -> dict:
        return {k: round(v, 6) for k, v in sorted(quantities.items())}

    left_out = {
        "not_recognised": _in_order(not_recognised),
        "other_region": {region: _in_order(under) for region, under in sorted(other_region.items())},
    }
    return {"models": billed, "left_out": left_out}


def _metered_under_billed_names(ledger_models: dict, billed: dict) -> tuple[dict, dict]:
    """The ledger's sums under the names the bill uses.

    A ledger model billed under its own name keeps it. One that is not takes
    the first of its aliases that is billed (a version suffix peeled), and
    its tokens are added to that model's. One with no billed alias keeps its
    name and has no billed side. Returns the sums and, for each name that
    took in another, the ledger ids under it.
    """
    metered: dict = {}
    joined: dict = {}
    for model, sums in ledger_models.items():
        name = next((a for a in id_aliases(model) if a in billed), model)
        agg = metered.setdefault(name, _no_tokens())
        for direction in DIRECTIONS:
            agg[direction] += sums.get(direction, 0)
        joined.setdefault(name, []).append(model)
    return metered, {n: sorted(ids) for n, ids in joined.items() if ids != [n]}


def _metric(name: str, value: float, dims: dict | None = None, unit: str = "None"):
    cw.put_metric_data(
        Namespace="Metering",
        MetricData=[{
            "MetricName": name, "Value": value, "Unit": unit,
            "Dimensions": [{"Name": k, "Value": v} for k, v in (dims or {}).items()],
        }],
    )


def handler(event, context):
    day = (datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=2)).isoformat()
    ledger = _ledger_sums(day)
    account = _account_of(context)
    bill = _billed_sums(day, account)
    billed = bill["models"]
    metered, joined = _metered_under_billed_names(ledger["models"], billed)

    report = {"day": day, "account": account, "region": REGION, "models": {}, "unsettled_usd": round(ledger["unsettled_usd"], 6)}
    total_metered, total_billed = 0, 0
    for model in sorted(set(metered) | set(billed)):
        m = metered.get(model) or _no_tokens()
        b = billed.get(model) or _no_tokens()
        mt, bt = sum(m.values()), sum(b.values())
        total_metered += mt
        total_billed += bt
        drift = None if bt == 0 else round(100.0 * (bt - mt) / bt, 2)
        report["models"][model] = {
            "metered": mt, "billed": bt, "drift_pct": drift,
            # each direction that has a side: a cache count metered as plain
            # input (or the reverse) shows here and not in the model's drift
            "directions": {
                d: {"metered": m[d], "billed": b[d]} for d in DIRECTIONS if m[d] or b[d]
            },
        }
        if model in joined:
            report["models"][model]["ledger_models"] = joined[model]
        if bt >= FLOOR_TOKENS and drift is not None:
            _metric("ReconciliationDriftPct", abs(drift), {"Model": model[:64]}, "Percent")

    agg_drift = None if total_billed == 0 else round(100.0 * (total_billed - total_metered) / total_billed, 2)
    report["total"] = {"metered": total_metered, "billed": total_billed, "drift_pct": agg_drift}
    if total_billed >= FLOOR_TOKENS and agg_drift is not None:
        _metric("ReconciliationDriftPct", abs(agg_drift), {"Model": "ALL"}, "Percent")
    # Usage types of the endpoint that were not compared, by kind.
    report["left_out"] = bill["left_out"]
    # Ledger rows that were not compared: the capture canary's events.
    report["synthetic"] = ledger["synthetic"]
    _metric("UnsettledEstimateUSD", report["unsettled_usd"])
    log.info(json.dumps(report))
    return report
