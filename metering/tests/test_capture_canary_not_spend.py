# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The capture canary's event is settled and is not spend.

Every hour the capture canary puts a usage event on the bus that no model
call stands behind. It still proves what it proves (the event is settled and
the counter moves), and it adds nothing to SettledUSD, SettledCalls, the
group counters or the ledger side of the reconciliation. What marks it is
the policy row the canary writes for its own user, not a field of the event:
the same event of a subject without the mark is counted.

These tests run the canary's own handler against the debit function's own
handler, joined by a bus double, and hand the ledger rows that leaves to the
reconciler and the rollup."""

import copy
import importlib.util
import json
import pathlib

import pytest
from botocore.exceptions import ClientError

import test_canary_runs as runs
import test_debit_logic as dl

HERE = pathlib.Path(__file__).parent
debit = dl.debit

CANARY_MODEL = "qwen.qwen3-32b"
RATES = {"in_region": {"standard": {"default": {"input": 0.15, "output": 0.6}}}}
LIST_USD = round(1000 * 0.15e-06 + 100 * 0.6e-06, 8)  # the event's 1,000 in and 100 out


class _Bus:
    """EventBridge with the debit function behind it, on the debit tests'
    table. The canary's table is a double of its own, so the rows the two
    share are carried across: the subject's policy row before the settle, as
    the canary wrote it, and the subject's counter after it."""

    def __init__(self, canary_table, debit_table):
        self.canary_table, self.debit_table = canary_table, debit_table
        self.details = []

    def put_events(self, Entries):
        for entry in Entries:
            assert (entry["Source"], entry["DetailType"]) == ("openwebui.metering", "usage")
            detail = json.loads(entry["Detail"])
            self.details.append(detail)
            policy = self.canary_table.items.get((f"POLICY#USER#{detail['sub']}", "POLICY"))
            if policy:
                self.debit_table.put(policy)
            debit.handler({"detail": copy.deepcopy(detail)}, None)
            for key, row in self.debit_table.rows.items():
                if key[0].startswith(f"USE#{detail['sub']}#"):
                    self.canary_table.items[key] = {
                        **row, "req_count": {"N": str(int(float(row["req_count"]["N"])))}}
        return {"FailedEntryCount": 0}


@pytest.fixture
def settled(monkeypatch):
    """One run of the capture canary, settled by the debit function."""
    table = dl._FakeTable(pricing=(dl._grid_row(CANARY_MODEL, RATES),))
    table.metrics = []
    monkeypatch.setattr(debit, "ddb", table)
    monkeypatch.setattr(debit, "_metric", lambda name, *a, **k: table.metrics.append(name))
    debit._catalog_cache.clear()
    canary, canary_table, canary_metrics = runs._load(monkeypatch, "capture")
    bus = _Bus(canary_table, table)
    monkeypatch.setattr(canary, "events", bus)
    canary.handler({}, None)
    assert canary_metrics == ["CaptureCanaryOK"]
    return table, bus


def _ledger_rows(table):
    return [table.rows[k] for k in table.ledger()]


def _counter(table, sub):
    (row,) = [r for k, r in table.rows.items() if k[0].startswith(f"USE#{sub}#")]
    return {k: float(v["N"]) for k, v in row.items() if "N" in v}


def _module(name, monkeypatch):
    monkeypatch.setenv("TABLE", "t")
    spec = importlib.util.spec_from_file_location(f"{name}_not_spend", HERE.parent / name / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Pages:
    def __init__(self, items):
        self.items = items

    def query(self, **kwargs):
        return {"Items": self.items}


def _reconciled(rows, monkeypatch):
    mod = _module("reconciler", monkeypatch)
    mod.ddb = _Pages(rows)
    return mod._ledger_sums("2026-01-10")


class _Counters:
    def __init__(self):
        self.writes = []

    def update_item(self, TableName, Key, UpdateExpression, ExpressionAttributeValues):
        v = ExpressionAttributeValues
        self.writes.append((Key["pk"]["S"], float(v[":u"]["N"]), int(v[":i"]["N"]), int(v[":n"]["N"])))


def _rolled_up(rows, monkeypatch):
    mod = _module("rollup", monkeypatch)
    mod.ddb = _Counters()
    out = mod.handler({"Records": [
        {"eventName": "INSERT", "dynamodb": {"SequenceNumber": str(i), "NewImage": row}}
        for i, row in enumerate(rows)
    ]}, None)
    assert out == {"batchItemFailures": []}
    return mod.ddb.writes


def test_the_capture_canarys_event_settles_and_moves_the_counter_and_is_not_spend(settled, monkeypatch, caplog):
    table, bus = settled
    (detail,) = bus.details
    assert detail["source"] == "CANARY" and (detail["input_tokens"], detail["output_tokens"]) == (1000, 100)

    # settled: one ledger row, its idempotency row, and the counter moved
    (row,) = _ledger_rows(table)
    assert row["state"] == {"S": "SETTLED"} and row["source"] == {"S": "CANARY"}
    assert (row["tokens_in"], row["tokens_out"]) == ({"N": "1000"}, {"N": "100"})
    assert (f"IDEM#resp#{detail['response_id']}", "IDEM") in table.rows
    counter = _counter(table, runs.SUB)
    assert (counter["req_count"], counter["used_in"], counter["used_out"]) == (1, 1000, 100)

    # not spend: no dollars on the counter or the row, neither metric
    assert counter["used_usd"] == 0
    assert row["usd"] == {"N": "0.0"} and row["synthetic"] == {"BOOL": True}
    assert float(row["usd_list"]["N"]) == LIST_USD > 0
    assert row["unpriced"] == {"BOOL": False}
    assert "SettledUSD" not in table.metrics and "SettledCalls" not in table.metrics

    # not on the ledger side of the reconciliation, and counted apart
    assert _reconciled([row], monkeypatch) == {
        "models": {}, "unsettled_usd": 0.0, "synthetic": {"rows": 1, "tokens": 1100}}
    # no group's usage
    assert _rolled_up([row], monkeypatch) == []


def test_the_same_event_of_a_subject_without_the_mark_is_counted(settled, monkeypatch):
    table, bus = settled
    # every field the canary sent, source CANARY included; only the subject,
    # which holds no mark, and the id of the reply differ
    detail = {**bus.details[0], "sub": "alice", "response_id": "resp-of-a-real-call"}
    debit.handler({"detail": detail}, None)

    row = next(r for r in _ledger_rows(table) if r["sub"] == {"S": "alice"})
    assert float(row["usd"]["N"]) == LIST_USD and "synthetic" not in row and "usd_list" not in row
    counter = _counter(table, "alice")
    assert (counter["req_count"], counter["used_usd"]) == (1, LIST_USD)
    assert table.metrics.count("SettledUSD") == 1 and table.metrics.count("SettledCalls") == 1
    assert _reconciled(_ledger_rows(table), monkeypatch) == {
        "models": {CANARY_MODEL: {"input": 1000, "output": 100, "cache_read": 0, "cache_write": 0}},
        "unsettled_usd": 0.0, "synthetic": {"rows": 1, "tokens": 1100}}
    assert _rolled_up([row], monkeypatch) == [("GROUP#unassigned#" + row["pk"]["S"][7:14], LIST_USD, 1000, 1)]


def test_a_policy_row_without_the_mark_does_not_hide_a_subjects_spend(settled):
    """A policy an administrator wrote, or another canary's: no mark."""
    table, bus = settled
    table.put({"pk": {"S": "POLICY#USER#alice"}, "sk": {"S": "POLICY"}, "hard_limit_usd": {"N": "100"},
               "state": {"S": "POLICY"}, "note": {"S": "metering served canary policy (managed by the canary Lambda)"}})
    debit.handler({"detail": {**bus.details[0], "sub": "alice", "response_id": "resp-2"}}, None)
    assert _counter(table, "alice")["used_usd"] == LIST_USD
    assert table.metrics.count("SettledCalls") == 1


def test_the_events_source_alone_is_what_makes_the_debit_look(settled):
    """An event of the marked subject that the canary did not send (no
    CANARY source: the application's filter writes FILTER) is counted, and
    the policy row is not read for the mark."""
    table, bus = settled
    reads = []
    get_item = table.get_item

    def counted_get_item(**kwargs):
        reads.append((kwargs["Key"]["pk"]["S"], kwargs.get("ConsistentRead", False)))
        return get_item(**kwargs)

    table.get_item = counted_get_item
    debit.handler({"detail": {**bus.details[0], "source": "FILTER", "response_id": "resp-3"}}, None)
    assert table.metrics.count("SettledCalls") == 1
    # the limits are read from the policy row afterwards (the threshold
    # check), never consistently: that read is the mark's alone
    assert (f"POLICY#USER#{runs.SUB}", True) not in reads


def test_an_event_that_closes_an_admissions_estimate_is_spend_whatever_the_subject(settled):
    """A request the gateway admitted stands behind it."""
    table, bus = settled
    detail = {**bus.details[0], "response_id": "resp-4"}
    table.open_estimate("e1", runs.SUB, detail["ts"] - 5, usd="0.01", model=CANARY_MODEL)
    debit.handler({"detail": detail}, None)
    row = next(r for r in _ledger_rows(table) if r["idem"] == {"S": "resp#resp-4"})
    assert float(row["usd"]["N"]) == LIST_USD and "synthetic" not in row
    assert table.rows[("EST#e1", "EST")]["state"] == {"S": "SETTLED"}
    assert table.metrics.count("SettledUSD") == 1 and table.metrics.count("SettledCalls") == 1


def test_a_redelivery_of_the_canarys_event_is_one_settle_and_still_no_spend(settled):
    table, bus = settled
    debit.handler({"detail": copy.deepcopy(bus.details[0])}, None)
    assert len(table.ledger()) == 1 and _counter(table, runs.SUB)["req_count"] == 1
    assert table.metrics.count("DuplicateSettles") == 1
    assert "SettledUSD" not in table.metrics and "SettledCalls" not in table.metrics


def test_a_mark_that_cannot_be_read_fails_the_invocation_before_anything_is_written(settled):
    table, bus = settled
    before = copy.deepcopy(table.rows)
    get_item = table.get_item

    def refused(**kwargs):
        if kwargs["Key"]["pk"]["S"].startswith("POLICY#USER#"):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "GetItem")
        return get_item(**kwargs)

    table.get_item = refused
    with pytest.raises(ClientError):
        debit.handler({"detail": {**bus.details[0], "response_id": "resp-5"}}, None)
    assert table.rows == before
    # the retry, with the read back, settles it whole and without dollars
    table.get_item = get_item
    debit.handler({"detail": {**bus.details[0], "response_id": "resp-5"}}, None)
    assert len(table.ledger()) == 2 and _counter(table, runs.SUB) == {
        **_counter(table, runs.SUB), "req_count": 2, "used_usd": 0}
    assert "SettledCalls" not in table.metrics


def test_the_debit_function_has_no_setting_that_names_canary_subjects():
    assert not hasattr(debit, "CANARY_SUBS")
    assert "CANARY_SUBS" not in (HERE.parent / "debit" / "index.py").read_text()
    assert "CANARY_SUBS" not in (HERE.parent.parent / "infra" / "lib" / "metering-stack.ts").read_text()
