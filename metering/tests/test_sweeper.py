# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Sweeper tests: which estimates are asked for, what a refund and a strict
settlement write, a settle that won the race, and an error that is not one.
Offline: the clients are doubles."""

import importlib.util
import os
import pathlib

import pytest
from botocore.exceptions import ClientError

HERE = pathlib.Path(__file__).resolve().parent
NOW = 1_768_000_000  # 2026-01-09T23:06:40Z


class FakeDDB:
    def __init__(self, pages, errors=None):
        self.pages = list(pages)
        self.errors = dict(errors or {})  # EST pk -> exception
        self.queries = []
        self.txs = []

    def query(self, **kwargs):
        self.queries.append(dict(kwargs))
        return self.pages[len(self.queries) - 1]

    def transact_write_items(self, TransactItems):
        est = TransactItems[0]["Update"]["Key"]["pk"]["S"]
        if est in self.errors:
            raise self.errors[est]
        self.txs.append(TransactItems)


class FakeCW:
    def __init__(self, fail=False):
        self.fail = fail
        self.metrics = {}

    def put_metric_data(self, Namespace, MetricData):
        if self.fail:
            raise RuntimeError("cloudwatch is down")
        assert Namespace == "Metering"
        for m in MetricData:
            self.metrics[m["MetricName"]] = m["Value"]


def _load(monkeypatch, ddb, mode=None, cw=None):
    monkeypatch.setenv("TABLE", "t")
    monkeypatch.setenv("MAX_STREAM_SECONDS", "900")
    if mode:
        monkeypatch.setenv("SWEEPER_MODE", mode)
    else:
        monkeypatch.delenv("SWEEPER_MODE", raising=False)
    spec = importlib.util.spec_from_file_location("sweeper_index", HERE.parent / "sweeper" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ddb = ddb
    mod.cw = cw or FakeCW()
    monkeypatch.setattr(mod.time, "time", lambda: NOW)
    return mod


def _est(key, usd="0.25", sub="user-1", window="2025-12", **extra):
    item = {"pk": {"S": f"EST#{key}"}, "sk": {"S": "EST"}, "state": {"S": "OPEN"},
            "sub": {"S": sub}, "usd": {"N": usd}}
    if window:
        item["window"] = {"S": window}
    item.update(extra)
    return item


def _canceled():
    return ClientError({"Error": {"Code": "TransactionCanceledException",
                                  "Message": "Transaction cancelled [ConditionalCheckFailed, None]"}},
                       "TransactWriteItems")


def test_the_query_asks_for_open_estimates_older_than_the_stream_limit_on_every_page(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("a")], "LastEvaluatedKey": {"pk": {"S": "EST#a"}}},
                   {"Items": [_est("b")]}])
    mod = _load(monkeypatch, ddb)
    mod.handler({}, None)
    assert len(ddb.queries) == 2
    for q in ddb.queries:
        assert q["IndexName"] == "estimates"
        assert q["KeyConditionExpression"] == "#s = :open AND created_at < :cutoff"
        assert q["ExpressionAttributeNames"] == {"#s": "state"}
        assert q["ExpressionAttributeValues"] == {":open": {"S": "OPEN"}, ":cutoff": {"N": str(NOW - 900)}}
    assert "ExclusiveStartKey" not in ddb.queries[0]
    assert ddb.queries[1]["ExclusiveStartKey"] == {"pk": {"S": "EST#a"}}
    assert [tx[0]["Update"]["Key"]["pk"]["S"] for tx in ddb.txs] == ["EST#a", "EST#b"]


def test_refund_is_the_default_closes_the_estimate_and_takes_it_off_its_own_window(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("a", usd="0.25", window="2025-12")]}])
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    assert mod.MODE == "refund"
    mod.handler({}, None)
    (tx,) = ddb.txs
    assert len(tx) == 2
    est, counter = tx[0]["Update"], tx[1]["Update"]
    assert est["Key"] == {"pk": {"S": "EST#a"}, "sk": {"S": "EST"}}
    assert est["ConditionExpression"] == "#s = :open"  # only an estimate still OPEN
    assert est["ExpressionAttributeValues"] == {":refunded": {"S": "REFUNDED"}, ":open": {"S": "OPEN"}}
    # the estimate's month, not the month of the sweep
    assert counter["Key"] == {"pk": {"S": "USE#user-1#2025-12"}, "sk": {"S": "COUNTER"}}
    assert counter["UpdateExpression"].startswith("ADD est_usd :neg ")
    assert "used_usd" not in counter["UpdateExpression"]
    assert counter["ExpressionAttributeValues"][":neg"] == {"N": "-0.25"}
    assert counter["ExpressionAttributeValues"][":w"] == {"S": "2025-12"}
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.25}


def test_an_estimate_with_no_window_is_refunded_on_the_month_of_the_sweep(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("a", window=None)]}])
    mod = _load(monkeypatch, ddb)
    mod.handler({}, None)
    assert ddb.txs[0][1]["Update"]["Key"]["pk"] == {"S": "USE#user-1#2026-01"}


def test_settle_moves_the_estimate_into_used_and_writes_one_ledger_row(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("a", usd="0.25", billing_group={"S": "team-a"}, model={"S": "model-a"},
                                   lane={"S": "chat"}, tokens_in={"N": "100"}, tokens_out={"N": "40"})]}])
    mod = _load(monkeypatch, ddb, mode="settle")
    mod.handler({}, None)
    (tx,) = ddb.txs
    assert len(tx) == 3
    est, counter, ledger = tx[0]["Update"], tx[1]["Update"], tx[2]["Put"]
    assert est["ConditionExpression"] == "#s = :open"
    assert est["ExpressionAttributeValues"][":swept"] == {"S": "SETTLED_AT_ESTIMATE"}
    assert counter["Key"] == {"pk": {"S": "USE#user-1#2025-12"}, "sk": {"S": "COUNTER"}}
    assert counter["UpdateExpression"].startswith("ADD used_usd :u, est_usd :neg ")
    assert counter["ExpressionAttributeValues"][":u"] == {"N": "0.25"}
    assert counter["ExpressionAttributeValues"][":neg"] == {"N": "-0.25"}
    assert ledger["ConditionExpression"] == "attribute_not_exists(pk)"
    item = ledger["Item"]
    assert item["pk"] == {"S": "LEDGER#2026-01-09"}  # the day of the sweep
    assert item["sk"] == {"S": f"{NOW}#EST#a"}
    assert item["idem"] == {"S": "a"}
    assert item["state"] == {"S": "SETTLED_AT_ESTIMATE"} and item["source"] == {"S": "SWEEPER"}
    assert item["billing_group"] == {"S": "team-a"} and item["model"] == {"S": "model-a"}
    assert item["tokens_in"] == {"N": "100"} and item["tokens_out"] == {"N": "40"}
    assert item["usd"] == {"N": "0.25"}


def test_settle_fills_what_the_estimate_does_not_carry(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("a")]}])
    mod = _load(monkeypatch, ddb, mode="settle")
    mod.handler({}, None)
    item = ddb.txs[0][2]["Put"]["Item"]
    assert item["billing_group"] == {"S": "unassigned"} and item["model"] == {"S": "unknown"}
    assert item["tokens_in"] == {"N": "0"} and item["tokens_out"] == {"N": "0"}


def test_an_estimate_settled_meanwhile_is_skipped_and_the_rest_still_swept(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("raced", usd="9"), _est("b", usd="0.5")]}], errors={"EST#raced": _canceled()})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    mod.handler({}, None)
    assert [tx[0]["Update"]["Key"]["pk"]["S"] for tx in ddb.txs] == ["EST#b"]
    # the amount reported is only what the sweeper closed
    assert cw.metrics["SweptEstimateUSD"] == 0.5


def test_any_other_write_error_stops_the_run(monkeypatch):
    err = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}},
                      "TransactWriteItems")
    ddb = FakeDDB([{"Items": [_est("a"), _est("b")]}], errors={"EST#a": err})
    mod = _load(monkeypatch, ddb)
    with pytest.raises(ClientError):
        mod.handler({}, None)
    assert ddb.txs == []


def test_nothing_to_sweep_writes_nothing_and_reports_no_metric(monkeypatch):
    ddb = FakeDDB([{"Items": []}])
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    mod.handler({}, None)
    assert ddb.txs == [] and cw.metrics == {}


def test_a_metric_that_cannot_be_sent_does_not_fail_the_sweep(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("a")]}])
    mod = _load(monkeypatch, ddb, cw=FakeCW(fail=True))
    mod.handler({}, None)
    assert len(ddb.txs) == 1
