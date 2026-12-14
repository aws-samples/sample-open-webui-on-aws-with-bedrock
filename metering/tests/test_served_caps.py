# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
The capability list served with the metering module on: one rule
(gateway/served_caps.py), and the three functions that follow it.

ROWS is the one table: what the row of the metering table holds, and the list
that must be served for it with the switch on. The interceptor's listing, the
model refresher's diff base and the pricing refresher's coverage join are each
run against every line and must give that list, so the three cannot disagree
about a row. With the switch off all three give the packaged file and none
reads the row.

Then the interceptor's read on its own: a failed read, its cache, the metric.
"""

import importlib.util
import json
import os
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "gateway"))

import served_caps  # noqa: E402
from test_interceptor import _resp_body, gw_event, load_interceptor  # noqa: E402
from test_model_refresher import matrix_of  # noqa: E402

CC, RS, MS = "chat_completions", "responses", "messages"
BUNDLED = {"_comment": "packaged", "region": "us-east-1",
           CC: ["b.chat", "a.chat"], RS: ["a.chat"], MS: ["m.claude"]}
BUNDLED_LANES = {CC: ["a.chat", "b.chat"], RS: ["a.chat"], MS: ["m.claude"]}
ROW_LIST = {CC: ["r.two", "r.one", "r.one"], RS: [], MS: ["m.row"]}
ROW_LANES = {CC: ["r.one", "r.two"], RS: [], MS: ["m.row"]}
KEY = {"pk": {"S": "CONFIG#MODEL_CAPS"}, "sk": {"S": "CURRENT"}}


def item(caps=None, **extra):
    out = {**KEY, "rev": {"N": "3"}, "updated_at": {"N": "1"}, **extra}
    if caps is not None:
        out["caps"] = caps if isinstance(caps, dict) and set(caps) <= {"S", "N", "BOOL", "M", "L"} \
            else {"S": caps if isinstance(caps, str) else json.dumps(caps)}
    return out


# (name, the row or None, the list served with the switch on, where it is from)
ROWS = [
    ("no row", None, BUNDLED_LANES, "bundled"),
    ("a valid row", item(ROW_LIST), ROW_LANES, "row"),
    ("a valid row that is held", item(ROW_LIST, hold={"BOOL": True}), ROW_LANES, "row"),
    ("a valid row with a previous list", item(ROW_LIST, previous={"S": json.dumps(BUNDLED_LANES)}), ROW_LANES, "row"),
    ("a row without caps, held (the packaged list put back)", item(hold={"BOOL": True}), BUNDLED_LANES, "bundled"),
    ("a row without caps", item(), BUNDLED_LANES, "bundled"),
    ("caps is not JSON", item("{not json"), BUNDLED_LANES, "bundled"),
    ("caps is a JSON list", item("[]"), BUNDLED_LANES, "bundled"),
    ("caps is JSON null", item("null"), BUNDLED_LANES, "bundled"),
    ("caps is not a string attribute", item({"N": "1"}), BUNDLED_LANES, "bundled"),
    ("caps is a map attribute", item({"M": {CC: {"L": [{"S": "x"}]}}}), BUNDLED_LANES, "bundled"),
    ("a lane is missing", item({CC: ["x"], RS: []}), BUNDLED_LANES, "bundled"),
    ("a lane is not a list", item({CC: ["x"], RS: "x", MS: []}), BUNDLED_LANES, "bundled"),
    ("a model is not a string", item({CC: ["x", 3], RS: [], MS: []}), BUNDLED_LANES, "bundled"),
    ("a model is an empty string", item({CC: ["x", " "], RS: [], MS: []}), BUNDLED_LANES, "bundled"),
    ("the chat lane is empty", item({CC: [], RS: ["x"], MS: ["y"]}), BUNDLED_LANES, "bundled"),
    ("the chat lane is empty and the row is held", item({CC: [], RS: [], MS: []}, hold={"BOOL": True}),
     BUNDLED_LANES, "bundled"),
    ("only the chat lane has models", item({CC: ["solo"], RS: [], MS: []}), {CC: ["solo"], RS: [], MS: []}, "row"),
    ("caps is JSON nested too deep to parse", item("[" * 100_000), BUNDLED_LANES, "bundled"),
    ("an unknown key beside the lanes", item({CC: ["x"], RS: [], MS: [], "region": "eu"}),
     {CC: ["x"], RS: [], MS: []}, "row"),
]
IDS = [name for name, *_ in ROWS]


class Table:
    """The row, for all three readers: get_item of the row's key and nothing else."""

    def __init__(self, row=None, fail=None):
        self.row, self.fail, self.reads = row, fail, []

    def get_item(self, **kwargs):
        self.reads.append(kwargs)
        assert kwargs["Key"] == KEY
        if self.fail:
            raise self.fail
        return {"Item": json.loads(json.dumps(self.row))} if self.row is not None else {}

    def put_item(self, **kwargs):
        self.writes = getattr(self, "writes", []) + [kwargs]


@pytest.fixture(autouse=True)
def _environment_and_modules_as_found():
    """The loaders here set variables and replace modules; put both back."""
    env, probe_core = dict(os.environ), sys.modules.get("probe_core")
    yield
    os.environ.clear()
    os.environ.update(env)
    if probe_core is None:
        sys.modules.pop("probe_core", None)
    else:
        sys.modules["probe_core"] = probe_core


# ── the three readers ─────────────────────────────────────────────────────────

def interceptor(switch, table):
    """The interceptor with `table` as the client of its row read. The client
    of everything else it does (`mod.ddb`) is a mock the tests can ask."""
    mod = load_interceptor(mock.MagicMock(), MODEL_CAPS_ROW=switch)
    mod.BUNDLED_CAPS = BUNDLED
    if switch == "on":
        assert mod.caps_ddb is not None
        mod.caps_ddb = table
    mod.cw = mock.MagicMock()
    return mod


def bare_interceptor(**env):
    """index.py as Lambda loads it: nothing replaced after the import. Returns
    (module, the keyword arguments of each boto3 client it built)."""
    built = []
    for name in ("MODEL_CAPS", "MODEL_CAPS_ROW"):
        os.environ.pop(name, None)
    os.environ.update({"TABLE": "metering", "JWKS_URL": "https://example.invalid/jwks.json", **env})
    with mock.patch("boto3.client") as bc:
        bc.side_effect = lambda svc, **kw: built.append((svc, kw)) or mock.MagicMock()
        spec = importlib.util.spec_from_file_location(
            "metering_interceptor_bare", ROOT / "gateway" / "metering-interceptor" / "index.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod, built


def listing(mod):
    """What GET /v1/models answers, per lane."""
    out = {}
    for lane in (CC, RS, MS):
        r = mod.lambda_handler(gw_event("/v1/models", None, None, {"x-models-flavor": lane}), None)
        assert r["http"]["transformedGatewayResponse"]["statusCode"] == 200
        out[lane] = [m["id"].removeprefix("bedrock/") for m in _resp_body(r)["data"]]
    return out


def interceptor_serves(switch, table):
    return listing(interceptor(switch, table))


def _load(name, path, env, drop=()):
    for k in drop:
        os.environ.pop(k, None)
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def model_refresher_serves(switch, table):
    """The diff base of a run: the list its guard, its diff and its `previous`
    start from. The refresher has the table only where it is deployed with
    metering on, which is where the switch is on; switched off it is not a
    reader of the row at all."""
    assert switch == "on"
    sys.modules["probe_core"] = _load("probe_core", ROOT / "gateway" / "refresher" / "probe_core.py", {})
    mod = _load("model_refresher_served", ROOT / "gateway" / "refresher" / "index.py",
                {"CAPS_TABLE": "metering", "GATEWAY_ID": "", "MANTLE_REGION": "us-east-1", "SNS_TOPIC_ARN": ""},
                drop=("INTERCEPTOR_FUNCTION_NAME", "COLLAPSE_MIN_RATIO"))
    mod.BUNDLED_CAPS = BUNDLED
    mod._ddb = table
    mod._agc = mock.MagicMock()
    # A real page, with the target on it: a mock's answer is no page.
    mod._agc.list_gateway_targets.return_value = {
        "items": [{"name": mod.CONNECTOR_TARGET_NAME, "targetId": "T1"}]}
    bases = []
    settle = mod.settle
    mod.settle = lambda fresh, current: bases.append(current) or settle(fresh, current)
    mod.probe_matrix = lambda region, log=None: matrix_of(cc=["zz.new"])
    mod.handler({}, None)
    [base] = bases
    return base


def pricing_refresher_serves(switch, table):
    mod = _load("pricing_refresher_served", ROOT / "metering" / "pricing-refresher" / "index.py",
                {"TABLE": "t", "REGION": "us-east-1", "MANTLE_REGION": "us-east-1", "MODEL_CAPS_ROW": switch,
                 "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}, drop=("AWS_PROFILE",))
    mod._bundled_caps = lambda: BUNDLED
    mod.ddb = table
    return mod._served_caps()


# ── the rule itself ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,row,want,source", ROWS, ids=IDS)
def test_the_rule(name, row, want, source):
    assert served_caps.served("on", row, BUNDLED) == (want, source)
    assert served_caps.served("off", row, BUNDLED) == (BUNDLED_LANES, "bundled")
    for switch in ("", "ON", "true", None):
        assert served_caps.served(switch, row, BUNDLED) == (BUNDLED_LANES, "bundled")


@pytest.mark.parametrize("name,row,want,source", ROWS, ids=IDS)
def test_the_interceptor_lists_what_the_rule_serves(name, row, want, source):
    table = Table(row)
    assert interceptor_serves("on", table) == want
    assert len(table.reads) == 1                       # three listings, one read
    assert table.reads[0] == {"TableName": "metering", "Key": KEY}


@pytest.mark.parametrize("name,row,want,source", ROWS, ids=IDS)
def test_the_model_refresher_compares_against_what_the_rule_serves(name, row, want, source):
    assert model_refresher_serves("on", Table(row)) == want


@pytest.mark.parametrize("name,row,want,source", ROWS, ids=IDS)
def test_the_coverage_join_reads_what_the_rule_serves(name, row, want, source):
    table = Table(row)
    assert pricing_refresher_serves("on", table) == want
    assert table.reads == [{"TableName": "t", "Key": KEY}]


@pytest.mark.parametrize("name,row,want,source", ROWS, ids=IDS)
def test_switched_off_the_row_is_not_read_and_the_packaged_file_is_served(name, row, want, source):
    # A row left by an earlier period with the model refresher on.
    table = Table(row)
    mod = interceptor("off", table)
    assert listing(mod) == BUNDLED_LANES
    # Neither a client for the row, nor a read of it through the other client.
    assert mod.caps_ddb is None and not mod.ddb.get_item.called
    assert pricing_refresher_serves("off", table) == BUNDLED_LANES
    assert table.reads == []


def test_the_coverage_join_uses_the_packaged_file_when_the_row_cannot_be_read():
    for error in (RuntimeError("timed out"), KeyError("Item"), OSError("connection reset")):
        table = Table(item(ROW_LIST), fail=error)
        assert pricing_refresher_serves("on", table) == BUNDLED_LANES
        assert len(table.reads) == 1


def test_normalize_refuses_exactly_what_the_rule_does_not_serve():
    # Every `caps` the table says is not served is one normalize refuses.
    # normalize is the refresher's last check before its write
    # (test_model_refresher.py runs that refusal).
    for name, row, want, source in ROWS:
        if row is None or "caps" not in row or "S" not in row["caps"]:
            continue
        try:
            parsed = json.loads(row["caps"]["S"])
        except (ValueError, RecursionError):
            continue
        assert (served_caps.normalize(parsed) is not None) == (source == "row"), name
    written = served_caps.normalize(ROW_LIST)
    assert served_caps.served("on", {"caps": {"S": json.dumps(written)}}, {}) == (written, "row")


def test_row_states_and_hold():
    assert served_caps.row_state(None) == served_caps.ABSENT
    assert served_caps.row_state({}) == served_caps.ABSENT
    assert served_caps.row_state(item()) == served_caps.NO_CAPS
    assert served_caps.row_state(item("nope")) == served_caps.MALFORMED
    assert served_caps.row_state(item(ROW_LIST)) == served_caps.VALID
    assert not served_caps.held(None) and not served_caps.held(item(ROW_LIST))
    assert not served_caps.held(item(hold={"BOOL": False}))
    # Anything else an operator typed holds: the cautious reading.
    for hold in ({"BOOL": True}, {"S": "true"}, {"N": "1"}, {"NULL": True}):
        assert served_caps.held(item(hold=hold))


def test_the_packaged_file_in_the_repository_is_a_list_the_rule_serves():
    config = json.loads((ROOT / "config" / "model-capabilities.json").read_text())
    assert served_caps.normalize(config) == served_caps.bundled_lanes(config)


# ── the interceptor's read ────────────────────────────────────────────────────

def metrics(mod):
    # The interceptor's role may write to this namespace and no other.
    assert all(c.kwargs["Namespace"] == "Metering" for c in mod.cw.put_metric_data.call_args_list)
    return [(c.kwargs["MetricData"][0]["MetricName"],
             {d["Name"]: d["Value"] for d in c.kwargs["MetricData"][0]["Dimensions"]})
            for c in mod.cw.put_metric_data.call_args_list]


def test_the_interceptor_ignores_a_model_caps_variable_left_on_the_function():
    # load_interceptor sets MODEL_CAPS to a list with "left.over-model" in it.
    for switch, table in (("off", Table()), ("on", Table()), ("on", Table(item(ROW_LIST)))):
        mod = interceptor(switch, table)
        assert "left.over-model" in os.environ["MODEL_CAPS"]
        assert "left.over-model" not in json.dumps(listing(mod))
        assert not hasattr(mod, "CAPS")


def test_switched_off_the_interceptor_builds_no_client_for_the_row():
    mod = interceptor("off", Table())
    assert mod.caps_ddb is None and mod.CAPS_ROW == "off"
    assert interceptor("", Table()).caps_ddb is None


def test_as_lambda_loads_it_the_list_is_the_packaged_file_whatever_the_environment_holds():
    # Nothing is replaced after the import here, so a read of MODEL_CAPS at
    # import (the form before the row) shows.
    packaged = json.loads((ROOT / "config" / "model-capabilities.json").read_text())
    left = json.dumps({CC: ["left.over-model"], RS: [], MS: []})
    for env in ({"MODEL_CAPS": left}, {"MODEL_CAPS": left, "MODEL_CAPS_ROW": "on"}, {}):
        mod, _ = bare_interceptor(**env)
        assert mod.BUNDLED_CAPS == packaged
        assert "left.over-model" not in json.dumps(mod.BUNDLED_CAPS)


def test_without_the_variable_the_row_is_not_read():
    # A function of a version before the switch, or a variable removed by hand.
    mod, built = bare_interceptor()
    assert mod.CAPS_ROW == "off" and mod.caps_ddb is None
    assert [kw for svc, kw in built if svc == "dynamodb"] == [{}]


def test_the_row_is_read_at_most_once_a_minute():
    # docs/METERING.md states the minute.
    mod, _ = bare_interceptor(MODEL_CAPS_ROW="on")
    assert mod.CAPS_CACHE_TTL == 60


def test_a_good_read_is_cached_for_the_ttl_and_read_again_after_it():
    table = Table(item(ROW_LIST))
    mod = interceptor("on", table)
    now = [1000.0]
    mod.time = types.SimpleNamespace(time=lambda: now[0])
    assert listing(mod) == ROW_LANES and len(table.reads) == 1
    table.row = item({CC: ["next"], RS: [], MS: []})
    now[0] += mod.CAPS_CACHE_TTL - 1
    assert listing(mod) == ROW_LANES and len(table.reads) == 1
    now[0] += 1
    assert listing(mod)[CC] == ["next"] and len(table.reads) == 2
    assert metrics(mod) == []


def test_a_failed_first_read_serves_the_packaged_file_and_is_cached_as_long_as_a_good_one():
    table = Table(item(ROW_LIST), fail=RuntimeError("store down"))
    mod = interceptor("on", table)
    now = [1000.0]
    mod.time = types.SimpleNamespace(time=lambda: now[0])
    assert listing(mod) == BUNDLED_LANES
    now[0] += mod.CAPS_CACHE_TTL - 1
    assert listing(mod) == BUNDLED_LANES
    assert len(table.reads) == 1                       # six listings, one failed read
    assert metrics(mod) == [("ModelCapsFallback", {"Reason": "read_failed"})]
    # The store is back: the next window serves the row.
    table.fail = None
    now[0] += 1
    assert listing(mod) == ROW_LANES and len(table.reads) == 2


def test_a_failed_read_after_a_good_one_keeps_the_last_list_read():
    table = Table(item(ROW_LIST))
    mod = interceptor("on", table)
    now = [1000.0]
    mod.time = types.SimpleNamespace(time=lambda: now[0])
    assert listing(mod) == ROW_LANES
    table.fail = RuntimeError("timed out")
    for _ in range(3):                                  # three windows of failure
        now[0] += mod.CAPS_CACHE_TTL
        assert listing(mod) == ROW_LANES
    assert len(table.reads) == 4
    assert metrics(mod) == [("ModelCapsFallback", {"Reason": "read_failed"})] * 3


def test_a_malformed_row_is_counted_and_the_packaged_file_served():
    table = Table(item("{not json"))
    mod = interceptor("on", table)
    assert listing(mod) == BUNDLED_LANES
    assert metrics(mod) == [("ModelCapsFallback", {"Reason": "malformed"})]


def test_a_malformed_row_replaces_the_last_good_list():
    # The rule, not the container's memory: a failed read after it serves the
    # packaged file, as a new container would.
    table = Table(item(ROW_LIST))
    mod = interceptor("on", table)
    now = [1000.0]
    mod.time = types.SimpleNamespace(time=lambda: now[0])
    assert listing(mod) == ROW_LANES
    table.row = item("null")
    now[0] += mod.CAPS_CACHE_TTL
    assert listing(mod) == BUNDLED_LANES
    table.fail = RuntimeError("down")
    now[0] += mod.CAPS_CACHE_TTL
    assert listing(mod) == BUNDLED_LANES


@pytest.mark.parametrize("row", [None, item(), item(hold={"BOOL": True})], ids=["absent", "no caps", "no caps, held"])
def test_an_absent_row_or_one_without_caps_is_not_an_error(row):
    mod = interceptor("on", Table(row))
    assert listing(mod) == BUNDLED_LANES and metrics(mod) == []


def test_the_listing_is_answered_when_the_store_and_the_metric_both_fail():
    mod = interceptor("on", Table(fail=RuntimeError("down")))
    mod.cw.put_metric_data.side_effect = RuntimeError("no metrics either")
    r = mod.lambda_handler(gw_event("/v1/models", None, None), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 200
    assert [m["id"] for m in _resp_body(r)["data"]] == ["bedrock/a.chat", "bedrock/b.chat"]


def test_the_row_client_gives_up_within_about_two_seconds():
    mod, built = bare_interceptor(MODEL_CAPS_ROW="on")
    [config] = [kw["config"] for svc, kw in built if svc == "dynamodb" and "config" in kw]
    assert (config.connect_timeout, config.read_timeout) == (1, 1)
    assert config.retries == {"total_max_attempts": 1}
    assert mod.caps_ddb is not None
