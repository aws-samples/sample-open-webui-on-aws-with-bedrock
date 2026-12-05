# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering reconciler — nightly ledger-vs-invoice drift check (design M3).

Runs at ~06:00 UTC comparing day D-2 (Cost Explorer needs ~24h; D-2 avoids
false drift on slow days):

  metered = Σ settled ledger tokens by (model, direction) for day D
  billed  = CE GetCostAndUsage(DAILY, USAGE_TYPE) mantle usage types × 1000
            (unit live-confirmed: 1K tokens/unit), every page, filtered to
            this function's account and the gateway's Region — query includes both
            "Amazon Bedrock" and any Anthropic legal-entity service names,
            because Claude-on-Bedrock can invoice under the marketplace entity.

Compared, summed under the model: the input and output usage types of the
endpoint, `…-mantle-input-tokens-<tier>` and `…-mantle-output-tokens-<tier>`,
whatever the tier's words (`standard`, `global-standard`, …). A model billed
under two tiers on one day has one billed side.

Left out, and named in the report with their quantities (`left_out`), never
dropped without a trace:

  cache           `…-mantle-cache-read-tokens-…` and `…-mantle-cache-write-tokens-…`.
                  A ledger row holds one cached count (`tokens_cached`), not
                  reads and writes apart, so there is nothing to compare each
                  with; a deployment whose requests use a prompt cache shows
                  drift from it (docs/METERING.md, "What the reconciliation
                  compares").
  not_recognised  any other usage type that holds `-mantle-`.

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

# Compared: input and output tokens of the endpoint, any tier of one or more words.
USAGE_RE = re.compile(
    r"^[A-Z0-9]+-(?P<model>.+)-mantle-(?P<direction>input|output)-tokens-(?P<tier>[a-z]+(?:-[a-z]+)*)$")
# Known and left out: cache reads and writes (a write may name its lifetime: `-1h-`).
CACHE_RE = re.compile(r"^[A-Z0-9]+-.+-mantle-cache-(?:read|write)-tokens-[a-z0-9]+(?:-[a-z0-9]+)*$")
ENDPOINT_MARK = "-mantle-"


def _ledger_sums(day: str) -> dict:
    sums: dict = {}
    kwargs = {
        "TableName": TABLE,
        "KeyConditionExpression": "pk = :pk",
        "ExpressionAttributeValues": {":pk": {"S": f"LEDGER#{day}"}},
    }
    unsettled_usd = 0.0
    while True:
        page = ddb.query(**kwargs)
        for it in page.get("Items", []):
            state = it.get("state", {}).get("S", "")
            model = it.get("model", {}).get("S", "unknown")
            if state in ("SETTLED", "SETTLED_AT_ESTIMATE"):
                agg = sums.setdefault(model, {"input": 0, "output": 0})
                agg["input"] += int(it.get("tokens_in", {}).get("N", "0"))
                agg["output"] += int(it.get("tokens_out", {}).get("N", "0"))
            else:
                unsettled_usd += float(it.get("usd", {}).get("N", "0"))
        lek = page.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return {"models": sums, "unsettled_usd": unsettled_usd}


def _account_of(context) -> str:
    """The account this function runs in, from its own ARN (no extra call)."""
    return context.invoked_function_arn.split(":")[4]


def _billed_sums(day: str, account: str) -> dict:
    end = (datetime.date.fromisoformat(day) + datetime.timedelta(days=1)).isoformat()
    kwargs = {
        "TimePeriod": {"Start": day, "End": end},
        "Granularity": "DAILY",
        "Metrics": ["UsageQuantity"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
        # Only what this deployment can have caused: its own account (a payer
        # account's credentials see every member's usage) and the Region the
        # gateway calls. Cost Explorer fills REGION for the mantle usage types
        # (docs/METERING.md, "What the reconciliation compares").
        # No SERVICE filter: Anthropic-entity line items must not silently
        # exit the comparison (FinOps review #1). The usage-type regex is the
        # mantle selector.
        "Filter": {
            "And": [
                {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [account]}},
                {"Dimensions": {"Key": "REGION", "Values": [REGION]}},
            ]
        },
    }
    billed: dict = {}
    left_out: dict = {"cache": {}, "not_recognised": {}}
    while True:
        resp = ce.get_cost_and_usage(**kwargs)
        for r in resp.get("ResultsByTime", []):
            for g in r.get("Groups", []):
                usage_type = g["Keys"][0]
                amount = float(g["Metrics"]["UsageQuantity"]["Amount"])
                m = USAGE_RE.match(usage_type)
                if m:
                    agg = billed.setdefault(m["model"], {"input": 0, "output": 0})
                    agg[m["direction"]] += round(amount * 1000)
                elif ENDPOINT_MARK in usage_type:
                    # The endpoint's, and not compared: reported, as Cost
                    # Explorer counts it (thousands of tokens for a token type).
                    kind = "cache" if CACHE_RE.match(usage_type) else "not_recognised"
                    left_out[kind][usage_type] = left_out[kind].get(usage_type, 0.0) + amount
        token = resp.get("NextPageToken")
        if not token:
            break
        kwargs["NextPageToken"] = token
    for kind in left_out:
        left_out[kind] = {k: round(v, 6) for k, v in sorted(left_out[kind].items())}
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
        agg = metered.setdefault(name, {"input": 0, "output": 0})
        agg["input"] += sums["input"]
        agg["output"] += sums["output"]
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
        m = metered.get(model, {"input": 0, "output": 0})
        b = billed.get(model, {"input": 0, "output": 0})
        mt, bt = m["input"] + m["output"], b["input"] + b["output"]
        total_metered += mt
        total_billed += bt
        drift = None if bt == 0 else round(100.0 * (bt - mt) / bt, 2)
        report["models"][model] = {"metered": mt, "billed": bt, "drift_pct": drift}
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
    _metric("UnsettledEstimateUSD", report["unsettled_usd"])
    log.info(json.dumps(report))
    return report
