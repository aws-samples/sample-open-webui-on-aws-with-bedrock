# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering sweeper Lambda — resolves orphaned admission estimates.

Runs on a schedule (every 5 minutes). Any interceptor estimate still OPEN
after MAX_STREAM_SECONDS (default 900 = 15 min) can no longer settle — the
stream died client-side, the usage event was lost, or the caller never
produced one (direct-to-gateway callers with no capture point).

Default resolution: REFUND — subtract the estimate from the counter and mark
the estimate REFUNDED (design §4.2: a lost usage event must not permanently
consume quota; the refunded volume is itself the abort/direct-caller
measurement). Strict mode (SWEEPER_MODE=settle) converts the estimate to a
settled ledger row instead — spend-conservative deployments over-charge
rather than under-count.

The scan uses the ESTIMATES GSI (state = OPEN) and is fine at sample scale;
the OPEN set is bounded by max-stream-duration × request rate.

An estimate is closed only while it is still OPEN. One that a settlement (or
a counter reset) closed first is skipped. One whose transaction DynamoDB
cancelled because another write held the estimate or its counter stays OPEN
and is taken by the next run. SweptEstimates and SweptEstimateUSD count only
what this function closed.

An estimate whose transaction is cancelled for any other cause cannot be
closed by this function. It is logged as an error and stays OPEN, the run goes
on to the estimates behind it, and once the pages are finished and the metrics
and the summary line are out the run fails, so the function's Errors metric
(and the alarm on it) shows that such an estimate exists. A write error that
is not a cancellation (throttling, the table or the role refusing) ends the
run where it is, after the metrics and the summary line for what it had
closed ("complete": false); the next scheduled run starts over.
"""

import datetime
import json
import logging
import os
import time

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

TABLE = os.environ["TABLE"]
MAX_STREAM_SECONDS = int(os.environ.get("MAX_STREAM_SECONDS", "900"))
MODE = os.environ.get("SWEEPER_MODE", "refund")  # refund | settle

ddb = boto3.client("dynamodb")
cw = boto3.client("cloudwatch")


def _metric(name: str, value: float, unit: str = "Count"):
    try:
        cw.put_metric_data(
            Namespace="Metering",
            MetricData=[{"MetricName": name, "Value": value, "Unit": unit}],
        )
    except Exception as e:  # noqa: BLE001
        log.warning(f"metric {name} failed: {e}")


# What _resolve did with one estimate.
SWEPT = "swept"  # closed by this function
SETTLED = "settled"  # no longer OPEN: a settlement or a reset closed it first
CONFLICT = "conflict"  # another write held one of its rows: still OPEN, for the next run
FAILED = "failed"  # cancelled for a cause that is neither: still OPEN, and the run fails at its end


class EstimatesNotClosed(RuntimeError):
    """Raised at the end of a run that met estimates it could not close."""


def _resolve(est: dict, now: int) -> tuple[str, float, list[str]]:
    """Close one estimate. Returns what happened, the amount closed (0 unless
    SWEPT) and, for FAILED, the codes of the cancellation's reasons (one per
    item of the transaction, empty when DynamoDB gave none)."""
    key = est["pk"]["S"]  # EST#<idem-key>
    sub = est.get("sub", {}).get("S", "unknown")
    # The estimate's own time dates what is written for it: the ledger row's
    # day and sort key (as the debit function takes both from the event's
    # time) and, for an estimate without a window, the month of its counter.
    # An estimate made just before a month ends and swept after it then has
    # its ledger row, its user counter and (through the rollup, which reads
    # the month off the ledger row's day) its group counter in the same month.
    # Without created_at it is the time of the sweep.
    at = int(float(est["created_at"]["N"])) if "created_at" in est else now
    made = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
    window = est.get("window", {}).get("S", made.strftime("%Y-%m"))
    usd = float(est.get("usd", {}).get("N", "0"))
    counter_key = {"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}}

    if MODE == "settle":
        day = made.strftime("%Y-%m-%d")
        tx = [
            {
                "Update": {
                    "TableName": TABLE,
                    "Key": {"pk": {"S": key}, "sk": {"S": "EST"}},
                    "UpdateExpression": "SET #s = :swept",
                    "ConditionExpression": "#s = :open",
                    "ExpressionAttributeNames": {"#s": "state"},
                    "ExpressionAttributeValues": {":swept": {"S": "SETTLED_AT_ESTIMATE"}, ":open": {"S": "OPEN"}},
                }
            },
            {
                "Update": {
                    "TableName": TABLE,
                    "Key": counter_key,
                    # move the estimate into used_usd (net total unchanged);
                    # w stamp keeps the counter in the by-window GSI (console D4)
                    "UpdateExpression": "ADD used_usd :u, est_usd :neg SET updated_at = :now, w = :w",
                    "ExpressionAttributeValues": {
                        ":u": {"N": str(usd)},
                        ":neg": {"N": str(-usd)},
                        ":now": {"N": str(now)},
                        ":w": {"S": window},
                    },
                }
            },
            {
                "Put": {
                    "TableName": TABLE,
                    "Item": {
                        "pk": {"S": f"LEDGER#{day}"},
                        "sk": {"S": f"{at}#{key}"},
                        "idem": {"S": key.removeprefix('EST#')},
                        "sub": {"S": sub},
                        "billing_group": est.get("billing_group", {"S": "unassigned"}),
                        "model": est.get("model", {"S": "unknown"}),
                        "lane": est.get("lane", {"S": "unknown"}),
                        "tier": {"S": "standard"},
                        "tokens_in": est.get("tokens_in", {"N": "0"}),
                        "tokens_out": est.get("tokens_out", {"N": "0"}),
                        "usd": {"N": str(usd)},
                        "state": {"S": "SETTLED_AT_ESTIMATE"},
                        "source": {"S": "SWEEPER"},
                        "ttl": {"N": str(now + 15 * 30 * 24 * 3600)},
                    },
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            },
        ]
    else:  # refund
        tx = [
            {
                "Update": {
                    "TableName": TABLE,
                    "Key": {"pk": {"S": key}, "sk": {"S": "EST"}},
                    "UpdateExpression": "SET #s = :refunded",
                    "ConditionExpression": "#s = :open",
                    "ExpressionAttributeNames": {"#s": "state"},
                    "ExpressionAttributeValues": {":refunded": {"S": "REFUNDED"}, ":open": {"S": "OPEN"}},
                }
            },
            {
                "Update": {
                    "TableName": TABLE,
                    "Key": counter_key,
                    "UpdateExpression": "ADD est_usd :neg SET updated_at = :now, w = :w",
                    "ExpressionAttributeValues": {":neg": {"N": str(-usd)}, ":now": {"N": str(now)}, ":w": {"S": window}},
                }
            },
        ]
    try:
        ddb.transact_write_items(TransactItems=tx)
        return SWEPT, usd, []
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        # one reason per item of the transaction, in its order: the estimate first
        codes = [r.get("Code") or "None" for r in e.response.get("CancellationReasons") or []]
        if codes and codes[0] == "ConditionalCheckFailed":
            # a settle raced us and won — correct outcome, nothing to do
            log.info(f"estimate {key} settled concurrently; skipped")
            return SETTLED, 0.0, []
        if "TransactionConflict" in codes and not set(codes) - {"None", "TransactionConflict"}:
            # an admission, a settlement or a reset was writing the estimate
            # or its counter: nothing says the estimate is closed
            log.info(f"estimate {key} not swept: conflict with another write; left for the next run")
            return CONFLICT, 0.0, []
        # Cancelled for a cause that is neither. Nothing was written (a
        # transaction is all or nothing), and the cause may last as long as
        # the estimate does: the caller goes on to the ones behind it.
        log.error(f"estimate {key} not closed: transaction cancelled, reasons [{', '.join(codes) or 'none given'}]; "
                  "it stays OPEN")
        return FAILED, 0.0, codes


def _report(resolved: int, resolved_usd: float, settled: int, conflicts: int, failed: int, complete: bool):
    """The metrics and the summary line of one run, once. complete is false
    for a run that an error ended before its last page."""
    if resolved:
        _metric("SweptEstimates", resolved)
        _metric("SweptEstimateUSD", resolved_usd, "None")
    log.info(json.dumps({"resolved": resolved, "usd": round(resolved_usd, 6), "mode": MODE,
                         "settled_concurrently": settled, "conflicts": conflicts, "failed": failed,
                         "complete": complete}))


def handler(event, context):
    now = int(time.time())
    cutoff = now - MAX_STREAM_SECONDS
    resolved, resolved_usd, settled, conflicts, failed = 0, 0.0, 0, 0, 0
    first_failed = ""
    complete = False
    kwargs = {
        "TableName": TABLE,
        "IndexName": "estimates",
        "KeyConditionExpression": "#s = :open AND created_at < :cutoff",
        "ExpressionAttributeNames": {"#s": "state"},
        "ExpressionAttributeValues": {":open": {"S": "OPEN"}, ":cutoff": {"N": str(cutoff)}},
        "Limit": 200,
    }
    try:
        while True:
            page = ddb.query(**kwargs)
            for est in page.get("Items", []):
                outcome, usd, codes = _resolve(est, now)
                if outcome == SWEPT:
                    resolved += 1
                    resolved_usd += usd
                elif outcome == SETTLED:
                    settled += 1
                elif outcome == CONFLICT:
                    conflicts += 1
                else:
                    failed += 1
                    if failed == 1:
                        first_failed = f"{est['pk']['S']} [{', '.join(codes) or 'none given'}]"
            lek = page.get("LastEvaluatedKey")
            if not lek:
                complete = True
                break
            kwargs["ExclusiveStartKey"] = lek
    finally:
        # Also on the way out with an error (a read or a write the store or
        # the role refused): what this run closed is closed, and is reported.
        _report(resolved, resolved_usd, settled, conflicts, failed, complete)
    if failed:
        # The run did all it could and still fails: an estimate that cannot be
        # closed holds its amount on a user's counter until it expires.
        raise EstimatesNotClosed(
            f"{failed} estimate(s) could not be closed and stay OPEN; the first: {first_failed}")
