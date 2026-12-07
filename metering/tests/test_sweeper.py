# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Sweeper tests: which estimates are asked for, what a refund and a strict
settlement write and under which date, a settle that won the race, a
transaction another write held, an estimate that cannot be closed (the run goes
on and fails at its end) and a write error that ends the run where it is.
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
        self.attempts = []  # the estimate of every transaction sent, refused or not
        self.txs = []

    def query(self, **kwargs):
        self.queries.append(dict(kwargs))
        return self.pages[len(self.queries) - 1]

    def transact_write_items(self, TransactItems):
        est = TransactItems[0]["Update"]["Key"]["pk"]["S"]
        self.attempts.append(est)
        if est in self.errors:
            raise self.errors[est]
        self.txs.append(TransactItems)


class FakeCW:
    def __init__(self, fail=False):
        self.fail = fail
        self.metrics = {}
        self.sent = []  # (name, unit) of every datapoint, in order

    def put_metric_data(self, Namespace, MetricData):
        if self.fail:
            raise RuntimeError("cloudwatch is down")
        assert Namespace == "Metering"
        for m in MetricData:
            self.sent.append((m["MetricName"], m["Unit"]))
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


ONCE = [("SweptEstimates", "Count"), ("SweptEstimateUSD", "None")]  # each metric of a run, sent once


def _canceled(*codes):
    """A cancelled transaction, with one reason per item as DynamoDB gives them."""
    return ClientError({"Error": {"Code": "TransactionCanceledException",
                                  "Message": f"Transaction cancelled [{', '.join(codes)}]"},
                        "CancellationReasons": [{"Code": c} for c in codes]},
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
    assert item["pk"] == {"S": "LEDGER#2026-01-09"}  # no created_at: the day of the sweep
    assert item["sk"] == {"S": f"{NOW}#EST#a"}
    assert item["ttl"] == {"N": str(NOW + 15 * 30 * 24 * 3600)}  # about 15 months from the sweep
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


MONTH_END = 1_769_903_700  # 2026-01-31T23:55:00Z
AFTER_MIDNIGHT = MONTH_END + 16 * 60  # 2026-02-01T00:11:00Z


@pytest.mark.parametrize("created_at", [str(MONTH_END), f"{MONTH_END}.0", "1.7699037E9"])  # a number, however written
def test_settle_dates_the_ledger_row_by_the_estimate_not_by_the_sweep(monkeypatch, created_at):
    """Made in a month's last minutes, swept in the next month: the ledger
    row's day (the rollup takes the group counter's month from it), the time
    in its sort key and the user counter are all the estimate's."""
    ddb = FakeDDB([{"Items": [_est("a", window="2026-01", created_at={"N": created_at})]}])
    mod = _load(monkeypatch, ddb, mode="settle")
    monkeypatch.setattr(mod.time, "time", lambda: AFTER_MIDNIGHT)
    mod.handler({}, None)
    (tx,) = ddb.txs
    counter, item = tx[1]["Update"], tx[2]["Put"]["Item"]
    assert item["pk"] == {"S": "LEDGER#2026-01-31"}
    assert item["sk"] == {"S": f"{MONTH_END}#EST#a"}
    assert counter["Key"]["pk"] == {"S": "USE#user-1#2026-01"}
    assert counter["ExpressionAttributeValues"][":w"] == {"S": "2026-01"}
    assert item["pk"]["S"].removeprefix("LEDGER#")[:7] == counter["ExpressionAttributeValues"][":w"]["S"]
    # when it was swept stays on the counter
    assert counter["ExpressionAttributeValues"][":now"] == {"N": str(AFTER_MIDNIGHT)}


@pytest.mark.parametrize("mode", [None, "settle"])
def test_an_estimate_with_no_window_goes_to_the_month_it_was_made_in(monkeypatch, mode):
    ddb = FakeDDB([{"Items": [_est("a", window=None, created_at={"N": str(MONTH_END)})]}])
    mod = _load(monkeypatch, ddb, mode=mode)
    monkeypatch.setattr(mod.time, "time", lambda: AFTER_MIDNIGHT)
    mod.handler({}, None)
    assert ddb.txs[0][1]["Update"]["Key"]["pk"] == {"S": "USE#user-1#2026-01"}


@pytest.mark.parametrize("mode,codes", [
    (None, ("ConditionalCheckFailed", "None")),
    ("settle", ("ConditionalCheckFailed", "None", "None")),
    # the estimate's own reason decides, whatever held the counter
    (None, ("ConditionalCheckFailed", "TransactionConflict")),
])
def test_an_estimate_settled_meanwhile_is_skipped_and_the_rest_still_swept(monkeypatch, caplog, mode, codes):
    ddb = FakeDDB([{"Items": [_est("raced", usd="9"), _est("b", usd="0.5")]}],
                  errors={"EST#raced": _canceled(*codes)})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, mode=mode, cw=cw)
    with caplog.at_level("INFO"):
        mod.handler({}, None)
    assert "EST#raced settled concurrently" in caplog.text and "conflict with" not in caplog.text
    assert '"settled_concurrently": 1, "conflicts": 0' in caplog.text
    assert [tx[0]["Update"]["Key"]["pk"]["S"] for tx in ddb.txs] == ["EST#b"]
    # the count and the amount reported are only what the sweeper closed
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.5}


@pytest.mark.parametrize("mode,codes", [
    (None, ("None", "TransactionConflict")),  # the counter is held: an admission, a settlement
    (None, ("TransactionConflict", "None")),  # the estimate is held: its settlement, a reset
    (None, ("TransactionConflict", "TransactionConflict")),
    ("settle", ("None", "TransactionConflict", "None")),
])
def test_a_conflict_is_not_a_settlement_the_estimate_waits_for_the_next_run(monkeypatch, caplog, mode, codes):
    ddb = FakeDDB([{"Items": [_est("held", usd="9"), _est("b", usd="0.5")]}],
                  errors={"EST#held": _canceled(*codes)})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, mode=mode, cw=cw)
    with caplog.at_level("INFO"):
        mod.handler({}, None)
    # nothing written for it, tried once, the rest of the page still swept
    assert ddb.attempts == ["EST#held", "EST#b"]
    assert [tx[0]["Update"]["Key"]["pk"]["S"] for tx in ddb.txs] == ["EST#b"]
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.5}
    assert "EST#held not swept: conflict" in caplog.text
    assert "settled concurrently" not in caplog.text
    assert '"settled_concurrently": 0, "conflicts": 1' in caplog.text

    # the next run finds it still OPEN and closes it
    again = FakeDDB([{"Items": [_est("held", usd="9")]}])
    cw = FakeCW()
    mod = _load(monkeypatch, again, mode=mode, cw=cw)
    mod.handler({}, None)
    assert [tx[0]["Update"]["Key"]["pk"]["S"] for tx in again.txs] == ["EST#held"]
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 9.0}


def test_a_run_that_closed_nothing_itself_reports_no_metric(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("raced"), _est("held")]}],
                  errors={"EST#raced": _canceled("ConditionalCheckFailed", "None"),
                          "EST#held": _canceled("None", "TransactionConflict")})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    mod.handler({}, None)
    assert ddb.txs == [] and cw.metrics == {}


NEITHER = [
    (None, ()),  # no reasons at all: nothing says which it was
    (None, ("None", "ValidationError")),  # a counter attribute of the wrong type
    (None, ("None", "ThrottlingError")),
    (None, ("TransactionConflict", "ProvisionedThroughputExceeded")),
    ("settle", ("None", "None", "ConditionalCheckFailed")),  # a ledger row for an estimate still OPEN
]


@pytest.mark.parametrize("mode,codes", NEITHER)
def test_an_estimate_that_cannot_be_closed_does_not_hold_back_the_rest_and_the_run_fails(
        monkeypatch, caplog, mode, codes):
    """Three estimates over two pages, the second one's transaction cancelled
    for a cause that is neither a settlement nor a conflict."""
    ddb = FakeDDB([{"Items": [_est("a", usd="0.25"), _est("bad", usd="9")], "LastEvaluatedKey": {"pk": {"S": "EST#bad"}}},
                   {"Items": [_est("c", usd="0.5")]}],
                  errors={"EST#bad": _canceled(*codes)})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, mode=mode, cw=cw)
    with caplog.at_level("INFO"), pytest.raises(mod.EstimatesNotClosed) as raised:
        mod.handler({}, None)
    # tried once, nothing written for it, the ones behind it closed, the last page read
    assert ddb.attempts == ["EST#a", "EST#bad", "EST#c"]
    assert [tx[0]["Update"]["Key"]["pk"]["S"] for tx in ddb.txs] == ["EST#a", "EST#c"]
    assert len(ddb.queries) == 2
    assert cw.metrics == {"SweptEstimates": 2, "SweptEstimateUSD": 0.75} and cw.sent == ONCE
    # an error in the log with its key and the reasons' codes, and the count on the summary line
    shown = ", ".join(c or "None" for c in codes) or "none given"
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert [r.getMessage() for r in errors] == [
        f"estimate EST#bad not closed: transaction cancelled, reasons [{shown}]; it stays OPEN"]
    summary = [r.getMessage() for r in caplog.records if r.getMessage().startswith("{")]
    assert len(summary) == 1
    assert '"resolved": 2' in summary[0]
    assert '"settled_concurrently": 0, "conflicts": 0, "failed": 1, "complete": true' in summary[0]
    # the summary line is the last thing logged; the error names the count, the first key and its codes
    assert caplog.records[-1].getMessage() == summary[0]
    assert str(raised.value) == (
        f"1 estimate(s) could not be closed and stay OPEN; the first: EST#bad [{shown}]")


def test_the_run_names_the_first_of_several_estimates_it_could_not_close(monkeypatch):
    ddb = FakeDDB([{"Items": [_est("bad-1"), _est("b", usd="0.5"), _est("bad-2")]}],
                  errors={"EST#bad-1": _canceled("None", "ValidationError"),
                          "EST#bad-2": _canceled("ValidationError", "None")})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    with pytest.raises(mod.EstimatesNotClosed) as raised:
        mod.handler({}, None)
    assert str(raised.value) == (
        "2 estimate(s) could not be closed and stay OPEN; the first: EST#bad-1 [None, ValidationError]")
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.5}


def test_a_run_whose_only_estimate_cannot_be_closed_fails_and_reports_no_metric(monkeypatch, caplog):
    ddb = FakeDDB([{"Items": [_est("bad")]}], errors={"EST#bad": _canceled("None", "ValidationError")})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    with caplog.at_level("INFO"), pytest.raises(mod.EstimatesNotClosed):
        mod.handler({}, None)
    assert ddb.txs == [] and cw.metrics == {}
    assert '"resolved": 0' in caplog.text and '"failed": 1' in caplog.text


def test_a_settlement_that_won_and_a_conflict_raise_nothing(monkeypatch, caplog):
    ddb = FakeDDB([{"Items": [_est("raced"), _est("held"), _est("c", usd="0.5")]}],
                  errors={"EST#raced": _canceled("ConditionalCheckFailed", "None"),
                          "EST#held": _canceled("None", "TransactionConflict")})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    with caplog.at_level("INFO"):
        assert mod.handler({}, None) is None
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    assert '"settled_concurrently": 1, "conflicts": 1, "failed": 0, "complete": true' in caplog.text
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.5} and cw.sent == ONCE


WRITE_ERRORS = [
    ("ProvisionedThroughputExceededException", "slow down"),
    ("ThrottlingException", "slow down"),
    ("AccessDeniedException", "not allowed"),
    ("InternalServerError", "try again"),
]


@pytest.mark.parametrize("code,message", WRITE_ERRORS)
def test_a_write_error_that_is_not_a_cancellation_ends_the_run_there_and_reports_what_was_closed(
        monkeypatch, caplog, code, message):
    err = ClientError({"Error": {"Code": code, "Message": message}}, "TransactWriteItems")
    ddb = FakeDDB([{"Items": [_est("a", usd="0.25"), _est("b"), _est("c")], "LastEvaluatedKey": {"pk": {"S": "EST#c"}}},
                   {"Items": [_est("d")]}],
                  errors={"EST#b": err})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    with caplog.at_level("INFO"), pytest.raises(ClientError) as raised:
        mod.handler({}, None)
    assert raised.value is err  # the store's own error, not the end-of-run one
    # nothing after it is tried, and the next page is not read
    assert ddb.attempts == ["EST#a", "EST#b"] and len(ddb.queries) == 1
    assert [tx[0]["Update"]["Key"]["pk"]["S"] for tx in ddb.txs] == ["EST#a"]
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.25} and cw.sent == ONCE
    summary = [r.getMessage() for r in caplog.records if r.getMessage().startswith("{")]
    assert len(summary) == 1  # one summary line, and it says the run did not finish
    assert '"resolved": 1, "usd": 0.25' in summary[0] and '"failed": 0, "complete": false' in summary[0]


def test_a_write_error_on_the_first_estimate_reports_no_metric_and_still_the_summary(monkeypatch, caplog):
    err = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "TransactWriteItems")
    ddb = FakeDDB([{"Items": [_est("a"), _est("b")]}], errors={"EST#a": err})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    with caplog.at_level("INFO"), pytest.raises(ClientError):
        mod.handler({}, None)
    assert ddb.txs == [] and cw.metrics == {}
    assert '"resolved": 0' in caplog.text and '"complete": false' in caplog.text


def test_a_read_error_on_the_first_page_is_raised_after_a_summary_that_says_so(monkeypatch, caplog):
    class Refused(FakeDDB):
        def query(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "Query")

    cw = FakeCW()
    mod = _load(monkeypatch, Refused([]), cw=cw)
    with caplog.at_level("INFO"), pytest.raises(ClientError):
        mod.handler({}, None)
    assert cw.sent == []
    summary = [r.getMessage() for r in caplog.records if r.getMessage().startswith("{")]
    assert len(summary) == 1 and '"resolved": 0' in summary[0] and '"complete": false' in summary[0]


def test_a_cancellation_that_names_no_reasons_or_no_code_is_an_estimate_that_cannot_be_closed(monkeypatch):
    bare = ClientError({"Error": {"Code": "TransactionCanceledException", "Message": "cancelled"}},
                       "TransactWriteItems")  # no CancellationReasons at all
    no_code = ClientError({"Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
                           "CancellationReasons": [{}, {"Code": "ValidationError"}]}, "TransactWriteItems")
    ddb = FakeDDB([{"Items": [_est("bare"), _est("no-code"), _est("c", usd="0.5")]}],
                  errors={"EST#bare": bare, "EST#no-code": no_code})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    assert mod._resolve(_est("no-code"), NOW) == (mod.FAILED, 0.0, ["None", "ValidationError"])
    with pytest.raises(mod.EstimatesNotClosed) as raised:
        mod.handler({}, None)
    assert str(raised.value) == "2 estimate(s) could not be closed and stay OPEN; the first: EST#bare [none given]"
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.5}


@pytest.mark.parametrize("bad", ["cancelled", "refused"])
def test_a_metric_that_cannot_be_sent_does_not_change_how_a_failed_run_ends(monkeypatch, bad):
    refused = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "TransactWriteItems")
    ddb = FakeDDB([{"Items": [_est("a"), _est("bad")]}],
                  errors={"EST#bad": _canceled("None", "ValidationError") if bad == "cancelled" else refused})
    mod = _load(monkeypatch, ddb, cw=FakeCW(fail=True))
    with pytest.raises(mod.EstimatesNotClosed if bad == "cancelled" else ClientError) as raised:
        mod.handler({}, None)
    assert bad == "cancelled" or raised.value is refused
    assert len(ddb.txs) == 1


def test_a_write_error_after_an_estimate_that_cannot_be_closed_raises_the_write_error(monkeypatch, caplog):
    err = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "TransactWriteItems")
    ddb = FakeDDB([{"Items": [_est("bad"), _est("a", usd="0.25"), _est("b")]}],
                  errors={"EST#bad": _canceled("None", "ValidationError"), "EST#b": err})
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    with caplog.at_level("INFO"), pytest.raises(ClientError) as raised:
        mod.handler({}, None)
    assert raised.value is err
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.25} and cw.sent == ONCE
    assert '"failed": 1, "complete": false' in caplog.text


def test_a_read_error_on_a_later_page_reports_what_the_pages_before_it_closed(monkeypatch, caplog):
    class Refused(FakeDDB):
        def query(self, **kwargs):
            if self.queries:
                raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Query")
            return super().query(**kwargs)

    ddb = Refused([{"Items": [_est("a", usd="0.25")], "LastEvaluatedKey": {"pk": {"S": "EST#a"}}}])
    cw = FakeCW()
    mod = _load(monkeypatch, ddb, cw=cw)
    with caplog.at_level("INFO"), pytest.raises(ClientError):
        mod.handler({}, None)
    assert cw.metrics == {"SweptEstimates": 1, "SweptEstimateUSD": 0.25} and cw.sent == ONCE
    assert '"resolved": 1' in caplog.text and '"complete": false' in caplog.text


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
