# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering rollup Lambda — builds group counters from the table's DynamoDB Stream.

Group rollups are deliberately OUTSIDE the settle transaction (design §4.2 E2):
a hot GROUP# item inside TransactWriteItems would serialize every settle in a
large team onto one partition key at peak. Ceiling checks tolerate seconds of
lag, so rollups build asynchronously here instead.

Input: INSERT events for LEDGER# rows (stream filtered by the CDK event source).
Effect: ADD usd/tokens to GROUP#<billing_group>#<window> counters. A row
marked `synthetic` (the capture canary's event, which no model call stands
behind) is left out: its tokens and its request are no group's usage.
Idempotency: stream delivery is at-least-once. Records are applied in stream
order, one write per run of consecutive records of the same group and month,
so what has been applied is always a prefix of the batch. When a write fails,
the handler returns the first record of that write as the first failed one
(the event source mapping reports batch item failures) and Lambda retries from
it: the records before it are not delivered again. A record that cannot be
read is logged and left out, not reported: it would fail every retry and take
the records after it with it. What remains, and is added twice: a write that
was applied but answered with an error; an invocation that ends without
returning (a timeout); and a ledger row inserted twice with one idempotency
key, when a failed write lies between the two (they are one row only within
one invocation). Group ceilings are soft and advisory; exact chargeback always
comes from the ledger, never these counters.
"""

import logging
import os
import time

import boto3

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLE = os.environ["TABLE"]
ddb = boto3.client("dynamodb")


def _flush(run: dict) -> None:
    group, window = run["key"]
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": f"GROUP#{group}#{window}"}, "sk": {"S": "COUNTER"}},
        # w stamp projects group counters into the by-window GSI (console D4)
        UpdateExpression="ADD used_usd :u, used_in :i, used_out :o, req_count :n SET updated_at = :now, w = :w",
        ExpressionAttributeValues={
            ":u": {"N": str(round(run["usd"], 8))},
            ":i": {"N": str(run["tin"])},
            ":o": {"N": str(run["tout"])},
            ":n": {"N": str(run["n"])},
            ":now": {"N": str(int(time.time()))},
            ":w": {"S": window},
        },
    )


def _failed(rec: dict) -> dict:
    return {"batchItemFailures": [{"itemIdentifier": rec["dynamodb"]["SequenceNumber"]}]}


def handler(event, context):
    seen: set[str] = set()
    run: dict | None = None  # consecutive records of one (group, window), not yet written
    rows = writes = unread = 0
    for rec in event.get("Records", []):
        try:
            if rec.get("eventName") != "INSERT":
                continue
            img = (rec.get("dynamodb") or {}).get("NewImage") or {}
            pk = img.get("pk", {}).get("S", "")
            if not pk.startswith("LEDGER#"):
                continue
            idem = img.get("idem", {}).get("S", "")
            if idem in seen:
                continue
            state = img.get("state", {}).get("S", "")
            if state not in ("SETTLED", "SETTLED_AT_ESTIMATE") or img.get("synthetic", {}).get("BOOL"):
                # not settled, or settled with no model call behind it (the
                # capture canary's event): no group's usage
                seen.add(idem)
                continue
            key = (img.get("billing_group", {}).get("S", "unassigned"), pk.removeprefix("LEDGER#")[:7])
            usd = float(img.get("usd", {}).get("N", "0"))
            tin = int(img.get("tokens_in", {}).get("N", "0"))
            tout = int(img.get("tokens_out", {}).get("N", "0"))
        except Exception:  # noqa: BLE001
            # A record that cannot be read never will be: reporting it would
            # retry it until the attempts run out and drop the records after
            # it with it. It is left out and named; the ledger still has it.
            log.exception("ledger record left out of the group counters: %s",
                          (rec.get("dynamodb") or {}).get("SequenceNumber") if isinstance(rec, dict) else None)
            unread += 1
            continue
        if run and run["key"] != key:
            try:
                _flush(run)
            except Exception:  # noqa: BLE001
                log.exception("group counter write failed")
                return _failed(run["first"])
            writes += 1
            run = None
        if run is None:
            run = {"key": key, "first": rec, "usd": 0.0, "tin": 0, "tout": 0, "n": 0}
        run["usd"] += usd
        run["tin"] += tin
        run["tout"] += tout
        run["n"] += 1
        seen.add(idem)
        rows += 1
    if run:
        try:
            _flush(run)
        except Exception:  # noqa: BLE001
            log.exception("group counter write failed")
            return _failed(run["first"])
        writes += 1
    if writes or unread:
        log.info(f"rolled up {rows} ledger rows in {writes} group counter writes; {unread} left out")
    return {"batchItemFailures": []}
