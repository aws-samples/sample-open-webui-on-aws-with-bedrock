# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Reconciler tests: every Cost Explorer page, the account and Region filter,
the usage types compared and the ones reported as left out, the join of the
ledger's model ids to the bill's names, the ledger sums and the drift metrics.
Offline: the clients are doubles."""

import datetime
import importlib.util
import json
import pathlib
import types

import pytest

HERE = pathlib.Path(__file__).resolve().parent
ACCOUNT = "111111111111"


@pytest.fixture
def load(monkeypatch):
    def _load(region="eu-central-1", floor="100000"):
        monkeypatch.setenv("TABLE", "t")
        monkeypatch.setenv("MANTLE_REGION", region)
        monkeypatch.setenv("FLOOR_TOKENS", floor)
        mod = _module()
        monkeypatch.setattr(mod.datetime, "datetime", FixedClock)
        return mod
    return _load


class FixedClock(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 3, 2, 6, 0, 0, tzinfo=tz)  # D-2 is 2026-02-28


def _module():
    spec = importlib.util.spec_from_file_location("reconciler_index", HERE.parent / "reconciler" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeCE:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get_cost_and_usage(self, **kwargs):
        self.calls.append(dict(kwargs))
        return self.pages[len(self.calls) - 1]


class FakeDDB:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def query(self, **kwargs):
        self.calls.append(dict(kwargs))
        return self.pages[len(self.calls) - 1]


class FakeCW:
    def __init__(self):
        self.metrics = []

    def put_metric_data(self, Namespace, MetricData):
        assert Namespace == "Metering"
        for m in MetricData:
            dims = {d["Name"]: d["Value"] for d in m["Dimensions"]}
            self.metrics.append((m["MetricName"], dims.get("Model"), m["Value"]))


def _group(usage_type, amount):
    return {"Keys": [usage_type], "Metrics": {"UsageQuantity": {"Amount": str(amount), "Unit": "N/A"}}}


def _page(groups, token=None):
    page = {"ResultsByTime": [{"Groups": groups}]}
    if token:
        page["NextPageToken"] = token
    return page


def _ledger(model, tin, tout, state="SETTLED", usd="0.5"):
    return {"state": {"S": state}, "model": {"S": model},
            "tokens_in": {"N": str(tin)}, "tokens_out": {"N": str(tout)}, "usd": {"N": usd}}


CONTEXT = types.SimpleNamespace(
    invoked_function_arn=f"arn:aws:lambda:eu-central-1:{ACCOUNT}:function:open-webui-metering-reconciler")


def test_billed_sums_follow_next_page_token_to_the_end(load):
    mod = load()
    mod.ce = FakeCE([
        _page([_group("EUC1-model-a-mantle-input-tokens-standard", 100),
               _group("EUC1-BoxUsage:t3.micro", 24)], token="p2"),
        _page([_group("EUC1-model-a-mantle-output-tokens-standard", 20),
               _group("EUC1-model-a-mantle-input-tokens-standard", 1),
               _group("EUC1-model-b-mantle-input-tokens-standard", 7)], token="p3"),
        _page([_group("EUC1-model-b-mantle-output-tokens-standard", 3)]),
    ])
    billed = mod._billed_sums("2026-01-10", ACCOUNT)["models"]
    # 1K tokens per unit; a usage type on two pages is added, not replaced
    assert billed == {"model-a": {"input": 101_000, "output": 20_000},
                      "model-b": {"input": 7_000, "output": 3_000}}
    assert [c.get("NextPageToken") for c in mod.ce.calls] == [None, "p2", "p3"]


def test_every_page_asks_for_the_same_day_account_and_region(load):
    mod = load(region="eu-central-1")
    mod.ce = FakeCE([_page([], token="p2"), _page([])])
    mod._billed_sums("2026-01-31", ACCOUNT)
    assert len(mod.ce.calls) == 2
    for call in mod.ce.calls:
        assert call["TimePeriod"] == {"Start": "2026-01-31", "End": "2026-02-01"}
        assert call["Granularity"] == "DAILY"
        assert call["Metrics"] == ["UsageQuantity"]
        assert call["GroupBy"] == [{"Type": "DIMENSION", "Key": "USAGE_TYPE"}]
        assert call["Filter"] == {"And": [
            {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [ACCOUNT]}},
            {"Dimensions": {"Key": "REGION", "Values": ["eu-central-1"]}},
        ]}


def test_region_falls_back_to_the_functions_own(monkeypatch):
    monkeypatch.delenv("MANTLE_REGION", raising=False)
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    monkeypatch.setenv("TABLE", "t")
    mod = _module()
    assert mod.REGION == "ap-southeast-2"


def test_ledger_sums_read_every_page_and_keep_unsettled_apart(load):
    mod = load()
    mod.ddb = FakeDDB([
        {"Items": [_ledger("model-a", 10, 5), _ledger("model-a", 1, 1, state="SETTLED_AT_ESTIMATE")],
         "LastEvaluatedKey": {"pk": {"S": "k"}}},
        {"Items": [_ledger("model-b", 4, 0), _ledger("model-a", 99, 99, state="OPEN", usd="0.25")]},
    ])
    sums = mod._ledger_sums("2026-01-10")
    assert sums == {"models": {"model-a": {"input": 11, "output": 6}, "model-b": {"input": 4, "output": 0}},
                    "unsettled_usd": 0.25}
    assert mod.ddb.calls[0]["ExpressionAttributeValues"] == {":pk": {"S": "LEDGER#2026-01-10"}}
    assert "ExclusiveStartKey" not in mod.ddb.calls[0]
    assert mod.ddb.calls[1]["ExclusiveStartKey"] == {"pk": {"S": "k"}}


def test_handler_compares_own_account_and_publishes_drift_above_the_floor(load):
    mod = load(floor="1000")
    mod.ddb = FakeDDB([{"Items": [_ledger("model-a", 900, 0), _ledger("model-b", 10, 0)]}])
    mod.ce = FakeCE([
        _page([_group("EUC1-model-a-mantle-input-tokens-standard", 0.6)], token="p2"),
        _page([_group("EUC1-model-a-mantle-output-tokens-standard", 0.4),
               _group("EUC1-model-b-mantle-input-tokens-standard", 0.5)]),
    ])
    mod.cw = FakeCW()
    report = mod.handler({}, CONTEXT)

    # both sides are read for the same day, two days back
    assert report["day"] == "2026-02-28"
    assert mod.ddb.calls[0]["ExpressionAttributeValues"] == {":pk": {"S": "LEDGER#2026-02-28"}}
    assert [c["TimePeriod"] for c in mod.ce.calls] == [{"Start": "2026-02-28", "End": "2026-03-01"}] * 2
    assert mod.ce.calls[0]["Filter"]["And"][0] == {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [ACCOUNT]}}
    assert report["account"] == ACCOUNT and report["region"] == "eu-central-1"
    # model-a: both pages counted (1,000 billed, 900 metered); model-b under the floor
    assert report["models"]["model-a"] == {"metered": 900, "billed": 1000, "drift_pct": 10.0}
    assert report["models"]["model-b"] == {"metered": 10, "billed": 500, "drift_pct": 98.0}
    assert report["total"] == {"metered": 910, "billed": 1500, "drift_pct": 39.33}
    assert ("ReconciliationDriftPct", "model-a", 10.0) in mod.cw.metrics
    assert ("ReconciliationDriftPct", "ALL", 39.33) in mod.cw.metrics
    assert not [m for m in mod.cw.metrics if m[1] == "model-b"]
    assert ("UnsettledEstimateUSD", None, 0.0) in mod.cw.metrics


def test_handler_publishes_no_drift_when_nothing_was_billed(load):
    mod = load()
    mod.ddb = FakeDDB([{"Items": [_ledger("model-a", 900, 0)]}])
    mod.ce = FakeCE([_page([])])
    mod.cw = FakeCW()
    report = mod.handler({}, CONTEXT)
    assert report["total"] == {"metered": 900, "billed": 0, "drift_pct": None}
    assert [m[0] for m in mod.cw.metrics] == ["UnsettledEstimateUSD"]


def test_more_metered_than_billed_is_published_as_a_positive_drift(load):
    mod = load(floor="1000")
    mod.ddb = FakeDDB([{"Items": [_ledger("model-a", 1500, 0), _ledger("model-a", 0, 0, state="OPEN", usd="0.1234567")]}])
    mod.ce = FakeCE([_page([_group("EUC1-model-a-mantle-input-tokens-standard", 1)])])
    mod.cw = FakeCW()
    report = mod.handler({}, CONTEXT)
    assert report["models"]["model-a"]["drift_pct"] == -50.0
    assert ("ReconciliationDriftPct", "model-a", 50.0) in mod.cw.metrics
    assert ("ReconciliationDriftPct", "ALL", 50.0) in mod.cw.metrics
    assert ("UnsettledEstimateUSD", None, 0.123457) in mod.cw.metrics


def test_a_total_under_the_floor_publishes_no_drift(load):
    mod = load(floor="1000")
    mod.ddb = FakeDDB([{"Items": [_ledger("model-a", 100, 0)]}])
    mod.ce = FakeCE([_page([_group("EUC1-model-a-mantle-input-tokens-standard", 0.999)])])
    mod.cw = FakeCW()
    report = mod.handler({}, CONTEXT)
    assert report["total"]["billed"] == 999
    assert [m[0] for m in mod.cw.metrics] == ["UnsettledEstimateUSD"]


# The endings after `-mantle-` of one measured day of one account, and how many
# units each test group bills.
COMPARED_ENDINGS = {
    "input-tokens-standard": 1,
    "output-tokens-standard": 2,
    "input-tokens-global-standard": 10,
    "output-tokens-global-standard": 20,
}
CACHE_ENDINGS = {
    "cache-read-tokens-global-standard": 100,
    "cache-write-tokens-global-standard": 200,
    "cache-write-tokens-1h-global-standard": 400,
}


def _seven_endings(model="vendor.model-a"):
    return [_group(f"EUC1-{model}-mantle-{ending}", units)
            for ending, units in {**COMPARED_ENDINGS, **CACHE_ENDINGS}.items()]


def test_input_and_output_of_every_tier_are_summed_under_the_model(load):
    mod = load()
    mod.ce = FakeCE([_page(_seven_endings())])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    # standard and global-standard of one model on one day: one billed side,
    # and no cache tokens in it
    assert bill["models"] == {"vendor.model-a": {"input": 11_000, "output": 22_000}}


@pytest.mark.parametrize("ending", sorted(COMPARED_ENDINGS))
def test_each_compared_ending_alone_is_billed_usage(load, ending):
    mod = load()
    mod.ce = FakeCE([_page([_group(f"EUC1-vendor.model-a-mantle-{ending}", 3)])])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    direction = ending.split("-")[0]
    other = "output" if direction == "input" else "input"
    assert bill["models"] == {"vendor.model-a": {direction: 3_000, other: 0}}
    assert bill["left_out"] == {"cache": {}, "not_recognised": {}}


def test_cache_usage_types_are_left_out_and_named_with_their_quantities(load):
    mod = load()
    mod.ce = FakeCE([
        _page(_seven_endings(), token="p2"),
        # a left-out type on a second page is added, like a compared one
        _page([_group("EUC1-vendor.model-a-mantle-cache-read-tokens-global-standard", 0.5),
               _group("EUC1-vendor.model-b-mantle-cache-write-tokens-30m-standard", 7)]),
    ])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    assert bill["left_out"] == {
        "cache": {
            "EUC1-vendor.model-a-mantle-cache-read-tokens-global-standard": 100.5,
            "EUC1-vendor.model-a-mantle-cache-write-tokens-1h-global-standard": 400.0,
            "EUC1-vendor.model-a-mantle-cache-write-tokens-global-standard": 200.0,
            "EUC1-vendor.model-b-mantle-cache-write-tokens-30m-standard": 7.0,
        },
        "not_recognised": {},
    }
    # a model billed for cache writes only has no billed side
    assert "vendor.model-b" not in bill["models"]


def test_an_unknown_ending_of_the_endpoint_is_reported_as_not_recognised(load):
    mod = load()
    mod.ce = FakeCE([_page([
        _group("EUC1-vendor.model-a-mantle-input-tokens-standard", 1),
        _group("EUC1-vendor.model-a-mantle-reasoning-tokens-standard", 9),
        # a tier is lower-case words: no upper case, no digit
        _group("EUC1-vendor.model-a-mantle-input-tokens-Global", 4),
        _group("EUC1-vendor.model-a-mantle-output-tokens-1h-standard", 6),
        # input or output comes directly after the endpoint's mark
        _group("EUC1-vendor.model-a-mantle-priority-input-tokens-standard", 8),
        # a cache type in a form not seen is not taken for a known one
        _group("EUC1-vendor.model-a-mantle-cache-read-input-token-count", 5),
        # not the endpoint's: not compared and not reported
        _group("EUC1-vendor.model-a-input-tokens", 5),
        _group("EUC1-BoxUsage:t3.micro", 24),
    ])])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    assert bill["models"] == {"vendor.model-a": {"input": 1_000, "output": 0}}
    assert bill["left_out"] == {"cache": {}, "not_recognised": {
        "EUC1-vendor.model-a-mantle-cache-read-input-token-count": 5.0,
        "EUC1-vendor.model-a-mantle-input-tokens-Global": 4.0,
        "EUC1-vendor.model-a-mantle-output-tokens-1h-standard": 6.0,
        "EUC1-vendor.model-a-mantle-priority-input-tokens-standard": 8.0,
        "EUC1-vendor.model-a-mantle-reasoning-tokens-standard": 9.0,
    }}


def test_quantities_are_whole_tokens_and_left_out_ones_rounded_and_in_order(load):
    mod = load()
    mod.ce = FakeCE([
        _page([_group("EUC1-vendor.model-a-mantle-input-tokens-standard", "1.001"),
               _group("EUC1-vendor.model-b-mantle-cache-read-tokens-standard", "0.1"),
               _group("EUC1-vendor.model-a-mantle-cache-read-tokens-standard", "0.1")], token="p2"),
        _page([_group("EUC1-vendor.model-a-mantle-cache-read-tokens-standard", "0.2")]),
    ])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    # 1.001 thousand is 1,001 tokens, not the 1,000 a float's floor gives
    assert bill["models"] == {"vendor.model-a": {"input": 1_001, "output": 0}}
    # 0.1 + 0.2 as floats is 0.30000000000000004
    assert list(bill["left_out"]["cache"].items()) == [
        ("EUC1-vendor.model-a-mantle-cache-read-tokens-standard", 0.3),
        ("EUC1-vendor.model-b-mantle-cache-read-tokens-standard", 0.1),
    ]


def test_handler_reports_and_logs_what_was_left_out_and_publishes_nothing_for_it(load, caplog):
    mod = load(floor="1000")
    mod.ddb = FakeDDB([{"Items": [_ledger("vendor.model-a", 11_000, 22_000)]}])
    mod.ce = FakeCE([_page(_seven_endings() + [_group("EUC1-vendor.model-a-mantle-reasoning-tokens-standard", 9)])])
    mod.cw = FakeCW()
    with caplog.at_level("INFO"):
        report = mod.handler({}, CONTEXT)
    # the model called through both routings has a whole billed side: no drift
    assert report["models"] == {"vendor.model-a": {"metered": 33_000, "billed": 33_000, "drift_pct": 0.0}}
    assert report["total"] == {"metered": 33_000, "billed": 33_000, "drift_pct": 0.0}
    assert report["left_out"] == {
        "cache": {f"EUC1-vendor.model-a-mantle-{e}": float(u) for e, u in sorted(CACHE_ENDINGS.items())},
        "not_recognised": {"EUC1-vendor.model-a-mantle-reasoning-tokens-standard": 9.0},
    }
    # the log line is the report
    logged = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    assert logged == [report]
    # no metric of its own for what was left out
    assert sorted({m[0] for m in mod.cw.metrics}) == ["ReconciliationDriftPct", "UnsettledEstimateUSD"]


def test_a_ledger_id_with_a_version_suffix_meets_the_bills_model_name(load):
    mod = load(floor="1000")
    mod.ddb = FakeDDB([{"Items": [
        _ledger("vendor.model-a-20250929-v1:0", 600, 0),
        _ledger("vendor.model-a", 300, 0),
        # billed under its own name: never moved to a shorter one
        _ledger("vendor.model-b-v2", 500, 0),
        # no alias of it is billed: keeps its name, no billed side
        _ledger("vendor.model-c-20250101-v1:0", 50, 0),
        # two ids of one billed name, and the name itself not in the ledger
        _ledger("vendor.model-d-20250101-v1:0", 40, 0),
        _ledger("vendor.model-d-20250601-v2:0", 60, 0),
    ]}])
    mod.ce = FakeCE([_page([
        _group("EUC1-vendor.model-a-mantle-input-tokens-global-standard", 1),
        _group("EUC1-vendor.model-b-mantle-input-tokens-standard", 9),
        _group("EUC1-vendor.model-b-v2-mantle-input-tokens-standard", 0.5),
        _group("EUC1-vendor.model-d-mantle-input-tokens-standard", 0.1),
    ])])
    mod.cw = FakeCW()
    report = mod.handler({}, CONTEXT)
    assert report["models"] == {
        "vendor.model-a": {"metered": 900, "billed": 1000, "drift_pct": 10.0,
                           "ledger_models": ["vendor.model-a", "vendor.model-a-20250929-v1:0"]},
        "vendor.model-b": {"metered": 0, "billed": 9000, "drift_pct": 100.0},
        "vendor.model-b-v2": {"metered": 500, "billed": 500, "drift_pct": 0.0},
        "vendor.model-c-20250101-v1:0": {"metered": 50, "billed": 0, "drift_pct": None},
        "vendor.model-d": {"metered": 100, "billed": 100, "drift_pct": 0.0,
                           "ledger_models": ["vendor.model-d-20250101-v1:0", "vendor.model-d-20250601-v2:0"]},
    }
    assert ("ReconciliationDriftPct", "vendor.model-a", 10.0) in mod.cw.metrics
    assert report["total"] == {"metered": 1550, "billed": 10_600, "drift_pct": 85.38}


def test_a_version_number_in_the_name_is_not_peeled_to_meet_another_model(load):
    # `-4-7` is the model, not a suffix: its tokens must not land on `…-4`.
    mod = load()
    metered, joined = mod._metered_under_billed_names(
        {"vendor.model-opus-4-7": {"input": 5, "output": 1}},
        {"vendor.model-opus-4": {"input": 9, "output": 9}})
    assert metered == {"vendor.model-opus-4-7": {"input": 5, "output": 1}}
    assert joined == {}
