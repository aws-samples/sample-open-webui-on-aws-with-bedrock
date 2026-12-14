# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Reconciler tests: every Cost Explorer page, the account filter and the
grouping by Region, the usage types compared (input, output, cache reads and
cache writes) and the ones reported as left out, the join of the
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


REGION = "eu-central-1"  # the gateway's, in every test that does not load another


def _group(usage_type, amount, region=REGION):
    return {"Keys": [region, usage_type], "Metrics": {"UsageQuantity": {"Amount": str(amount), "Unit": "N/A"}}}


def _tokens(**counts):
    return {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, **counts}


def _sides(metered, billed, drift, **directions):
    """A model of the report: its two sides, and (metered, billed) of each direction that has one."""
    return {"metered": metered, "billed": billed, "drift_pct": drift,
            "directions": {d: {"metered": m, "billed": b} for d, (m, b) in directions.items()}}


def _page(groups, token=None):
    page = {"ResultsByTime": [{"Groups": groups}]}
    if token:
        page["NextPageToken"] = token
    return page


def _ledger(model, tin, tout, state="SETTLED", usd="0.5", **more):
    return {"state": {"S": state}, "model": {"S": model},
            "tokens_in": {"N": str(tin)}, "tokens_out": {"N": str(tout)}, "usd": {"N": usd},
            **{name: {"N": str(count)} for name, count in more.items()}}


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
    assert billed == {"model-a": _tokens(input=101_000, output=20_000),
                      "model-b": _tokens(input=7_000, output=3_000)}
    assert [c.get("NextPageToken") for c in mod.ce.calls] == [None, "p2", "p3"]


def test_every_page_asks_for_the_same_day_and_account_by_region_and_usage_type(load):
    mod = load(region="eu-central-1")
    mod.ce = FakeCE([_page([], token="p2"), _page([])])
    mod._billed_sums("2026-01-31", ACCOUNT)
    assert len(mod.ce.calls) == 2
    for call in mod.ce.calls:
        assert call["TimePeriod"] == {"Start": "2026-01-31", "End": "2026-02-01"}
        assert call["Granularity"] == "DAILY"
        assert call["Metrics"] == ["UsageQuantity"]
        assert call["GroupBy"] == [{"Type": "DIMENSION", "Key": "REGION"}, {"Type": "DIMENSION", "Key": "USAGE_TYPE"}]
        # the account alone: no Region is filtered out, each is a group
        assert call["Filter"] == {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [ACCOUNT]}}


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
    assert sums == {"models": {"model-a": _tokens(input=11, output=6), "model-b": _tokens(input=4)},
                    "unsettled_usd": 0.25,
                    "synthetic": {"rows": 0, "tokens": 0}}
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
    assert mod.ce.calls[0]["Filter"] == {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [ACCOUNT]}}
    assert report["account"] == ACCOUNT and report["region"] == "eu-central-1"
    # model-a: both pages counted (1,000 billed, 900 metered); model-b under the floor
    assert report["models"]["model-a"] == _sides(900, 1000, 10.0, input=(900, 600), output=(0, 400))
    assert report["models"]["model-b"] == _sides(10, 500, 98.0, input=(10, 500))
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
# units each test group bills. All seven are compared.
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


def test_each_direction_of_every_tier_is_summed_under_the_model(load):
    mod = load()
    mod.ce = FakeCE([_page(_seven_endings())])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    # standard and global-standard of one model on one day: one billed side;
    # the cache reads are a direction of their own, and so are the writes of
    # every lifetime together
    assert bill["models"] == {"vendor.model-a": _tokens(
        input=11_000, output=22_000, cache_read=100_000, cache_write=600_000)}
    assert bill["left_out"] == {"not_recognised": {}, "other_region": {}}


@pytest.mark.parametrize("ending", sorted(COMPARED_ENDINGS))
def test_each_compared_ending_alone_is_billed_usage(load, ending):
    mod = load()
    mod.ce = FakeCE([_page([_group(f"EUC1-vendor.model-a-mantle-{ending}", 3)])])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    assert bill["models"] == {"vendor.model-a": _tokens(**{ending.split("-")[0]: 3_000})}
    assert bill["left_out"] == {"not_recognised": {}, "other_region": {}}


@pytest.mark.parametrize("ending, direction", [
    ("cache-read-tokens-standard", "cache_read"),
    ("cache-read-tokens-global-standard", "cache_read"),
    ("cache-write-tokens-standard", "cache_write"),
    ("cache-write-tokens-1h-global-standard", "cache_write"),
    ("cache-write-tokens-30m-standard", "cache_write"),
    ("cache-write-tokens-5m-long-ctx-flex", "cache_write"),
])
def test_each_cache_ending_alone_is_billed_usage_of_its_direction(load, ending, direction):
    mod = load()
    mod.ce = FakeCE([_page([_group(f"EUC1-vendor.model-a-mantle-{ending}", 3)])])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    assert bill["models"] == {"vendor.model-a": _tokens(**{direction: 3_000})}
    assert bill["left_out"] == {"not_recognised": {}, "other_region": {}}


def test_cache_usage_types_on_a_second_page_are_added_to_their_direction(load):
    mod = load()
    mod.ce = FakeCE([
        _page(_seven_endings(), token="p2"),
        _page([_group("EUC1-vendor.model-a-mantle-cache-read-tokens-global-standard", 0.5),
               _group("EUC1-vendor.model-b-mantle-cache-write-tokens-30m-standard", 7)]),
    ])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    assert bill["models"] == {
        "vendor.model-a": _tokens(input=11_000, output=22_000, cache_read=100_500, cache_write=600_000),
        # a model billed for cache writes only has a billed side
        "vendor.model-b": _tokens(cache_write=7_000),
    }
    assert bill["left_out"] == {"not_recognised": {}, "other_region": {}}


def test_usage_under_another_region_is_reported_by_region_and_compared_nowhere(load):
    mod = load(region="eu-central-1")
    mod.ce = FakeCE([
        _page([
            _group("EUC1-vendor.model-a-mantle-input-tokens-standard", 1),
            # a compared form and a cache form, under another Region
            _group("USE1-vendor.model-a-mantle-input-tokens-standard", 40, region="us-east-1"),
            _group("USE1-vendor.model-a-mantle-cache-read-tokens-standard", 50, region="us-east-1"),
            # not the endpoint's: reported under no Region
            _group("USE1-BoxUsage:t3.micro", 24, region="us-east-1"),
        ], token="p2"),
        # the second page: added to what the first held, a new Region and a form not seen
        _page([
            _group("USE1-vendor.model-a-mantle-cache-read-tokens-standard", 0.25, region="us-east-1"),
            _group("USE1-vendor.model-b-mantle-cache-write-tokens-1h-global-standard", 6, region="us-east-1"),
            _group("APS2-vendor.model-a-mantle-reasoning-tokens-standard", 9, region="ap-southeast-2"),
            _group("EUC1-vendor.model-a-mantle-output-tokens-standard", 2),
        ]),
    ])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    # only what is under the gateway's Region is a billed side
    assert bill["models"] == {"vendor.model-a": _tokens(input=1_000, output=2_000)}
    assert bill["left_out"] == {
        "not_recognised": {},
        "other_region": {
            "ap-southeast-2": {"APS2-vendor.model-a-mantle-reasoning-tokens-standard": 9.0},
            "us-east-1": {
                "USE1-vendor.model-a-mantle-cache-read-tokens-standard": 50.25,
                "USE1-vendor.model-a-mantle-input-tokens-standard": 40.0,
                "USE1-vendor.model-b-mantle-cache-write-tokens-1h-global-standard": 6.0,
            },
        },
    }
    under = bill["left_out"]["other_region"]
    assert list(under) == sorted(under) and list(under["us-east-1"]) == sorted(under["us-east-1"])
    assert [c.get("NextPageToken") for c in mod.ce.calls] == [None, "p2"]


def test_the_gateways_region_is_the_one_compared(load):
    mod = load(region="us-east-1")
    mod.ce = FakeCE([_page([
        _group("USE1-vendor.model-a-mantle-input-tokens-standard", 40, region="us-east-1"),
        _group("EUC1-vendor.model-a-mantle-input-tokens-standard", 1, region="eu-central-1"),
    ])])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    assert bill["models"] == {"vendor.model-a": _tokens(input=40_000)}
    assert bill["left_out"]["other_region"] == {
        "eu-central-1": {"EUC1-vendor.model-a-mantle-input-tokens-standard": 1.0}}


def test_the_ledgers_input_is_without_its_cache_counts(load):
    mod = load()
    mod.ddb = FakeDDB([{"Items": [
        _ledger("model-a", 1000, 50, tokens_cached=600, tokens_cache_write=300),
        # a row of before the cache counts were priced: the reads it was told of, no writes
        _ledger("model-a", 500, 5, tokens_cached=200),
        _ledger("model-a", 40, 1),
        # cache counts are parts of the input: a row that says more is read as all of it
        _ledger("model-b", 70, 9, tokens_cached=50, tokens_cache_write=30),
        # … and a row of an earlier filter, whose reads sat beside its input
        _ledger("model-c", 70, 9, tokens_cached=900),
    ]}])
    assert mod._ledger_sums("2026-01-10")["models"] == {
        "model-a": _tokens(input=100 + 300 + 40, output=56, cache_read=800, cache_write=300),
        "model-b": _tokens(output=9, cache_read=50, cache_write=20),
        "model-c": _tokens(output=9, cache_read=70),
    }


def test_handler_compares_cache_reads_and_writes_beside_input_and_output(load):
    mod = load(floor="1000")
    mod.ddb = FakeDDB([{"Items": [
        _ledger("vendor.model-a", 9_000, 2_000, tokens_cached=6_000, tokens_cache_write=1_000),
        _ledger("vendor.model-b", 4_000, 0),  # its cache reads were not metered as such
    ]}])
    mod.ce = FakeCE([_page([
        _group("EUC1-vendor.model-a-mantle-input-tokens-standard", 2),
        _group("EUC1-vendor.model-a-mantle-output-tokens-standard", 2),
        _group("EUC1-vendor.model-a-mantle-cache-read-tokens-standard", 6),
        _group("EUC1-vendor.model-a-mantle-cache-write-tokens-standard", 0.4),
        _group("EUC1-vendor.model-a-mantle-cache-write-tokens-5m-standard", 0.6),
        _group("EUC1-vendor.model-b-mantle-input-tokens-standard", 1),
        _group("EUC1-vendor.model-b-mantle-cache-read-tokens-standard", 3),
    ])])
    mod.cw = FakeCW()
    report = mod.handler({}, CONTEXT)
    assert report["models"] == {
        "vendor.model-a": _sides(11_000, 11_000, 0.0, input=(2_000, 2_000), output=(2_000, 2_000),
                                 cache_read=(6_000, 6_000), cache_write=(1_000, 1_000)),
        # the whole input is on both sides, so no drift; the directions show the split
        "vendor.model-b": _sides(4_000, 4_000, 0.0, input=(4_000, 1_000), cache_read=(0, 3_000)),
    }
    assert report["total"] == {"metered": 15_000, "billed": 15_000, "drift_pct": 0.0}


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
        # a lifetime is a write's, and one of the three known
        _group("EUC1-vendor.model-a-mantle-cache-read-tokens-1h-standard", 2),
        _group("EUC1-vendor.model-a-mantle-cache-write-tokens-2h-standard", 3),
        # not the endpoint's: not compared and not reported
        _group("EUC1-vendor.model-a-input-tokens", 5),
        _group("EUC1-BoxUsage:t3.micro", 24),
    ])])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    assert bill["models"] == {"vendor.model-a": _tokens(input=1_000)}
    assert bill["left_out"] == {"other_region": {}, "not_recognised": {
        "EUC1-vendor.model-a-mantle-cache-read-input-token-count": 5.0,
        "EUC1-vendor.model-a-mantle-cache-read-tokens-1h-standard": 2.0,
        "EUC1-vendor.model-a-mantle-cache-write-tokens-2h-standard": 3.0,
        "EUC1-vendor.model-a-mantle-input-tokens-Global": 4.0,
        "EUC1-vendor.model-a-mantle-output-tokens-1h-standard": 6.0,
        "EUC1-vendor.model-a-mantle-priority-input-tokens-standard": 8.0,
        "EUC1-vendor.model-a-mantle-reasoning-tokens-standard": 9.0,
    }}


def test_quantities_are_whole_tokens_and_left_out_ones_rounded_and_in_order(load):
    mod = load()
    mod.ce = FakeCE([
        _page([_group("EUC1-vendor.model-a-mantle-input-tokens-standard", "1.001"),
               _group("EUC1-vendor.model-b-mantle-batch-tokens-standard", "0.1"),
               _group("EUC1-vendor.model-a-mantle-batch-tokens-standard", "0.1"),
               _group("USE1-vendor.model-a-mantle-input-tokens-standard", "0.1", region="us-east-1")], token="p2"),
        _page([_group("EUC1-vendor.model-a-mantle-batch-tokens-standard", "0.2"),
               _group("USE1-vendor.model-a-mantle-input-tokens-standard", "0.2", region="us-east-1")]),
    ])
    bill = mod._billed_sums("2026-01-10", ACCOUNT)
    # 1.001 thousand is 1,001 tokens, not the 1,000 a float's floor gives
    assert bill["models"] == {"vendor.model-a": _tokens(input=1_001)}
    # 0.1 + 0.2 as floats is 0.30000000000000004
    assert list(bill["left_out"]["not_recognised"].items()) == [
        ("EUC1-vendor.model-a-mantle-batch-tokens-standard", 0.3),
        ("EUC1-vendor.model-b-mantle-batch-tokens-standard", 0.1),
    ]
    assert bill["left_out"]["other_region"] == {"us-east-1": {"USE1-vendor.model-a-mantle-input-tokens-standard": 0.3}}


def test_handler_reports_and_logs_what_was_left_out_and_publishes_nothing_for_it(load, caplog):
    mod = load(floor="1000")
    mod.ddb = FakeDDB([{"Items": [_ledger("vendor.model-a", 11_000, 22_000)]}])
    mod.ce = FakeCE([_page([
        _group("EUC1-vendor.model-a-mantle-input-tokens-standard", 11),
        _group("EUC1-vendor.model-a-mantle-output-tokens-global-standard", 22),
        _group("EUC1-vendor.model-a-mantle-reasoning-tokens-standard", 9),
        _group("USE1-vendor.model-a-mantle-input-tokens-standard", 5, region="us-east-1"),
    ])])
    mod.cw = FakeCW()
    with caplog.at_level("INFO"):
        report = mod.handler({}, CONTEXT)
    assert report["models"] == {
        "vendor.model-a": _sides(33_000, 33_000, 0.0, input=(11_000, 11_000), output=(22_000, 22_000))}
    assert report["total"] == {"metered": 33_000, "billed": 33_000, "drift_pct": 0.0}
    assert report["left_out"] == {
        "not_recognised": {"EUC1-vendor.model-a-mantle-reasoning-tokens-standard": 9.0},
        "other_region": {"us-east-1": {"USE1-vendor.model-a-mantle-input-tokens-standard": 5.0}},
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
        "vendor.model-a": {**_sides(900, 1000, 10.0, input=(900, 1000)),
                           "ledger_models": ["vendor.model-a", "vendor.model-a-20250929-v1:0"]},
        "vendor.model-b": _sides(0, 9000, 100.0, input=(0, 9000)),
        "vendor.model-b-v2": _sides(500, 500, 0.0, input=(500, 500)),
        "vendor.model-c-20250101-v1:0": _sides(50, 0, None, input=(50, 0)),
        "vendor.model-d": {**_sides(100, 100, 0.0, input=(100, 100)),
                           "ledger_models": ["vendor.model-d-20250101-v1:0", "vendor.model-d-20250601-v2:0"]},
    }
    assert ("ReconciliationDriftPct", "vendor.model-a", 10.0) in mod.cw.metrics
    assert report["total"] == {"metered": 1550, "billed": 10_600, "drift_pct": 85.38}


def test_a_version_number_in_the_name_is_not_peeled_to_meet_another_model(load):
    # `-4-7` is the model, not a suffix: its tokens must not land on `…-4`.
    mod = load()
    metered, joined = mod._metered_under_billed_names(
        {"vendor.model-opus-4-7": _tokens(input=5, output=1)},
        {"vendor.model-opus-4": _tokens(input=9, output=9)})
    assert metered == {"vendor.model-opus-4-7": _tokens(input=5, output=1)}
    assert joined == {}
