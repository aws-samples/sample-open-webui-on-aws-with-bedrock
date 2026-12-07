# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Unit tests for the admin API's pure auth/validation/format logic (no AWS).

Run: uv run --no-project --with pytest --with boto3 pytest metering/tests/ -q
"""

import importlib.util
import os
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # metering/ → import pricing


def _load():
    os.environ.update({"TABLE": "t", "USER_POOL_ID": "us-east-1_test", "ALERTS_TOPIC_ARN": ""})
    spec = importlib.util.spec_from_file_location("admin_api", HERE.parent / "admin-api" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["admin_api"] = mod
    spec.loader.exec_module(mod)
    return mod


admin = _load()


class FakeDdb:
    """get/put/delete double for the override + alias mutation paths."""

    def __init__(self):
        self.items: dict = {}

    def get_item(self, TableName=None, Key=None, **kw):
        item = self.items.get((Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": item} if item else {}

    def put_item(self, TableName=None, Item=None, **kw):
        self.items[(Item["pk"]["S"], Item["sk"]["S"])] = Item
        return {}

    def delete_item(self, TableName=None, Key=None, **kw):
        self.items.pop((Key["pk"]["S"], Key["sk"]["S"]), None)
        return {}


def _claims(groups):
    return {"sub": "u1", "cognito:groups": groups}


def test_group_claim_parsing_shapes():
    # HTTP API renders list claims as "[a b]"; also accept real lists + csv
    assert admin._groups(_claims("[admin user]")) == ["admin", "user"]
    assert admin._groups(_claims(["admin", "user"])) == ["admin", "user"]
    assert admin._groups(_claims("admin,user")) == ["admin", "user"]
    assert admin._groups(_claims("")) == []


def test_is_admin_only_for_admin_groups():
    assert admin._is_admin(_claims("[admin]")) is True
    assert admin._is_admin(_claims("[webui-admins]")) is True
    assert admin._is_admin(_claims("[admins]")) is True
    # a lookalike / non-admin group must NOT confer admin
    assert admin._is_admin(_claims("[administrator]")) is False
    assert admin._is_admin(_claims("[power-users user]")) is False
    assert admin._is_admin(_claims("")) is False


def test_config_hides_admin_groups_from_non_admins():
    # security review L2: don't disclose the admin group names to non-admins
    event_admin = {"routeKey": "GET /config", "requestContext": {"authorizer": {"jwt": {"claims": _claims("[admin]")}}}}
    event_user = {"routeKey": "GET /config", "requestContext": {"authorizer": {"jwt": {"claims": _claims("[user]")}}}}
    import json

    admin_cfg = json.loads(admin.handler(event_admin, None)["body"])
    user_cfg = json.loads(admin.handler(event_user, None)["body"])
    assert admin_cfg["is_admin"] is True and "admin_groups" in admin_cfg
    assert user_cfg["is_admin"] is False and "admin_groups" not in user_cfg


def test_window_validation():
    assert admin._safe_window({"window": "2026-07"}) == "2026-07"
    # malformed windows fall back to the current window, never used raw as a key
    assert admin._safe_window({"window": "../../etc"}) == admin._window_now()
    assert admin._safe_window({"window": "2026-7"}) == admin._window_now()
    assert admin._safe_window({}) == admin._window_now()
    # trailing newline must NOT slip through ($ would allow it; \Z does not)
    assert admin._safe_window({"window": "2026-07\n"}) == admin._window_now()
    assert admin._safe_window({"window": "2026-07\nZZZ"}) == admin._window_now()


def test_int_param_bounds_and_fallback():
    assert admin._int_param({"limit": "50"}, "limit", 25, 1, 100) == 50
    assert admin._int_param({"limit": "9999"}, "limit", 25, 1, 100) == 100  # clamped to hi
    assert admin._int_param({"limit": "-5"}, "limit", 25, 1, 100) == 1      # clamped to lo
    assert admin._int_param({}, "limit", 25, 1, 100) == 25                  # default
    # non-numeric must fall back to the default, never raise (would 500)
    assert admin._int_param({"limit": "abc"}, "limit", 25, 1, 100) == 25
    assert admin._int_param({"limit": ""}, "limit", 25, 1, 100) == 25


def test_cursor_roundtrip():
    key = {"w": {"S": "2026-07"}, "used_usd": {"N": "1.5"}, "pk": {"S": "USE#x#2026-07"}, "sk": {"S": "COUNTER"}}
    assert admin._cursor_in(admin._cursor_out(key)) == key
    assert admin._cursor_out(None) is None
    assert admin._cursor_in(None) is None
    # a garbage cursor decodes to None instead of raising
    assert admin._cursor_in("!!!not-base64!!!") is None


def test_price_override_per_1m_validation_bounds(monkeypatch):
    """Req 5.4: rates are USD per 1M tokens, 0 ≤ v ≤ 1e6, model id must be
    settle-reachable. Valid writes carry rates map + scope + _UNIT."""
    fake = FakeDdb()
    monkeypatch.setattr(admin, "ddb", fake)
    with pytest.raises(ValueError):
        admin._put_price_override("Claude3Haiku", {"input": 5.5}, "a1")  # not a model id
    with pytest.raises(ValueError):
        admin._put_price_override("anthropic.claude-opus-5", {}, "a1")  # no direction
    with pytest.raises(ValueError):
        admin._put_price_override("anthropic.claude-opus-5", {"input": -1}, "a1")
    with pytest.raises(ValueError):
        admin._put_price_override("anthropic.claude-opus-5", {"output": 2e6}, "a1")
    out = admin._put_price_override("anthropic.claude-opus-5", {"input": 4.0, "output": 20.0, "note": "EDP"}, "a1")
    row = fake.items[("PRICING#anthropic.claude-opus-5", "OVERRIDE")]
    assert row["_UNIT"]["S"] == "USD/1M-tokens" and row["scope"]["S"] == "ALL"
    assert row["rates"]["M"]["input"]["N"] == "4.0"
    assert out  # audited after-image returned
    # audit row written
    assert any(pk.startswith("AUDIT#") for (pk, _sk) in fake.items)


def test_alias_binding_validates_and_audits(monkeypatch):
    fake = FakeDdb()
    monkeypatch.setattr(admin, "ddb", fake)
    with pytest.raises(ValueError):
        admin._put_alias({"price_list_name": "Ministral 8B 3.0", "model_id": "NotAnId"}, "a1")
    with pytest.raises(ValueError):
        admin._put_alias({"price_list_name": "", "model_id": "mistral.ministral-3-8b-instruct"}, "a1")
    out = admin._put_alias(
        {"price_list_name": "Ministral 8B 3.0", "model_id": "mistral.ministral-3-8b-instruct"}, "a1")
    assert out["model_id"] == "mistral.ministral-3-8b-instruct"
    assert ("PRICING#_ALIAS", "Ministral 8B 3.0") in fake.items
    assert admin._delete_alias("Ministral 8B 3.0", "a1")["deleted"] is True
    assert ("PRICING#_ALIAS", "Ministral 8B 3.0") not in fake.items


def test_alias_routes_require_admin_group():
    """Req 11.3: pricing alias mutation is admin-gated like every mutation."""
    for route, params in [("POST /pricing/alias", {}),
                          ("DELETE /pricing/alias/{name}", {"name": "X"})]:
        event = {"routeKey": route, "pathParameters": params,
                 "requestContext": {"authorizer": {"jwt": {"claims": _claims("[user]")}}},
                 "body": "{}"}
        r = admin.handler(event, None)
        assert r["statusCode"] == 403, route


def test_counter_row_derives_pct_and_total():
    item = {
        "pk": {"S": "USE#abc#2026-07"}, "sk": {"S": "COUNTER"}, "w": {"S": "2026-07"},
        "used_usd": {"N": "4.5"}, "est_usd": {"N": "0.5"}, "hard_limit_usd": {"N": "5"},
    }
    row = admin._counter_row(item, "user")
    assert row["sub"] == "abc"
    assert row["total_usd"] == 5.0  # used + max(0, est)
    assert row["pct_of_limit"] == 100.0
    assert "pk" not in row and "sk" not in row  # internal keys stripped from API output


def test_alarm_list_names_what_an_expression_alarm_watches(monkeypatch):
    class Cw:
        def describe_alarms(self, AlarmNamePrefix=None, MaxRecords=None):
            return {
                "MetricAlarms": [
                    {"AlarmName": "open-webui-metering-block-canary", "StateValue": "OK",
                     "MetricName": "BlockCanaryFailure"},
                    {"AlarmName": "open-webui-metering-block-canary-silent", "StateValue": "ALARM",
                     "Metrics": [
                         {"Id": "expr_1", "Expression": "FILL(ok, 0) + FILL(failure, 0)",
                          "Label": "block canary reports", "ReturnData": True},
                         {"Id": "ok", "MetricStat": {"Metric": {"MetricName": "BlockCanaryOK"}}, "ReturnData": False},
                     ]},
                    {"AlarmName": "open-webui-metering-unlabelled", "StateValue": "OK",
                     "Metrics": [{"Id": "e", "Expression": "m1 / m2"}]},
                ]
            }

    monkeypatch.setitem(admin._clients, "cloudwatch", Cw())
    assert [(a["name"], a["metric"]) for a in admin._alarms()["alarms"]] == [
        ("open-webui-metering-block-canary-silent", "block canary reports"),
        ("open-webui-metering-block-canary", "BlockCanaryFailure"),
        ("open-webui-metering-unlabelled", "m1 / m2"),
    ]


# ── policy input, asynchronous refresh, counter reset ───────────────────────

import decimal  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402

from botocore.exceptions import ClientError  # noqa: E402


def _call(route, body=None, sub="admin-1", path=None, raw=None):
    event = {
        "routeKey": route,
        "pathParameters": path or {},
        "requestContext": {"authorizer": {"jwt": {"claims": {"sub": sub, "cognito:groups": "[admin]"}}}},
        "body": raw if raw is not None else json.dumps(body if body is not None else {}),
    }
    r = admin.handler(event, None)
    return r["statusCode"], json.loads(r["body"])


def _audits(fake, action=None):
    rows = [v for (pk, _sk), v in fake.items.items() if pk.startswith("AUDIT#")]
    return [r for r in rows if action is None or r["action"]["S"] == action]


def _canceled(codes):
    return ClientError(
        {"Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
         "CancellationReasons": [{"Code": c} for c in codes]},
        "TransactWriteItems",
    )


class FakeTable(FakeDdb):
    """FakeDdb plus what a reset uses: the estimates index and transactions
    that hold their conditions and apply SET and ADD, all or nothing."""

    def __init__(self, page_size=1000):
        super().__init__()
        self.page_size = page_size
        self.tx_calls: list = []
        self.tx_script: list = []  # per call: None (apply), an exception, or a callable(tx)

    def query(self, IndexName=None, ExpressionAttributeValues=None, ExclusiveStartKey=None, **kw):
        assert IndexName == "estimates"
        v = ExpressionAttributeValues
        if ":sub" not in v:  # the sweeper's query: OPEN and older than its cutoff
            assert kw["KeyConditionExpression"] == "#s = :open AND created_at < :cutoff"
            assert kw["ExpressionAttributeNames"] == {"#s": "state"}
            return {"Items": [it for it in self.items.values() if it.get("state") == v[":open"]
                              and int(it["created_at"]["N"]) < int(v[":cutoff"]["N"])]}
        # the index is keyed on state; user and window are a filter on its rows
        assert kw["KeyConditionExpression"] == "#s = :open" and kw["FilterExpression"] == "#sub = :sub AND #w = :w"
        assert kw["ExpressionAttributeNames"] == {"#s": "state", "#sub": "sub", "#w": "window"}
        assert v[":open"] == {"S": "OPEN"} and set(v) == {":open", ":sub", ":w"}
        rows = sorted(
            (it for it in self.items.values()
             if it.get("state") == v[":open"] and it.get("sub") == v[":sub"] and it.get("window") == v[":w"]),
            key=lambda it: it["pk"]["S"],
        )
        start = int(ExclusiveStartKey["n"]["N"]) if ExclusiveStartKey else 0
        out = {"Items": rows[start:start + self.page_size]}
        if start + self.page_size < len(rows):
            out["LastEvaluatedKey"] = {"n": {"N": str(start + self.page_size)}}
        return out

    def transact_write_items(self, TransactItems=None):
        self.tx_calls.append(TransactItems)
        step = self.tx_script.pop(0) if self.tx_script else None
        if isinstance(step, Exception):
            raise step
        if callable(step):
            step(TransactItems)
        assert len(TransactItems) <= 100
        codes = []
        for action in TransactItems:
            u = action["Update"]
            item = self.items.get((u["Key"]["pk"]["S"], u["Key"]["sk"]["S"]), {})
            cond = u.get("ConditionExpression")
            assert cond in (None, "#s = :open")
            # DynamoDB refuses a name or a value that no expression uses
            text = u["UpdateExpression"] + " " + (cond or "")
            for ref in list(u.get("ExpressionAttributeNames", {})) + list(u["ExpressionAttributeValues"]):
                assert re.search(re.escape(ref) + r"\b", text), (ref, text)
            if cond:
                assert u["ExpressionAttributeNames"]["#s"] == "state"
            held = cond is None or item.get("state") == u["ExpressionAttributeValues"][":open"]
            codes.append("None" if held else "ConditionalCheckFailed")
        if set(codes) != {"None"}:
            raise _canceled(codes)
        for action in TransactItems:
            u = action["Update"]
            key = (u["Key"]["pk"]["S"], u["Key"]["sk"]["S"])
            item = self.items.setdefault(key, dict(u["Key"]))
            names, values = u.get("ExpressionAttributeNames", {}), u["ExpressionAttributeValues"]
            clauses = re.findall(r"(SET|ADD) (.+?)(?= SET | ADD |$)", u["UpdateExpression"])
            assert " ".join(k + " " + body for k, body in clauses) == u["UpdateExpression"]
            for kind, body in clauses:
                for part in body.split(", "):
                    if kind == "SET":
                        attr, ref = part.split(" = ")
                        item[names.get(attr, attr)] = values[ref]
                    else:
                        attr, ref = part.split(" ")
                        was = decimal.Decimal(item.get(attr, {"N": "0"})["N"])
                        item[attr] = {"N": format(was + decimal.Decimal(values[ref]["N"]), "f")}
        return {}


@pytest.fixture
def table(monkeypatch):
    fake = FakeTable()
    monkeypatch.setattr(admin, "ddb", fake)
    monkeypatch.setattr(admin.time, "sleep", lambda s: None)
    return fake


FUTURE = 4_000_000_000  # epoch seconds, year 2096

REFUSED = [
    # (body, the field the 400 names)
    ({"hard_limit_usd": "five"}, "hard_limit_usd"),
    ({"hard_limit_usd": None}, "hard_limit_usd"),
    ({"hard_limit_usd": True}, "hard_limit_usd"),
    ({"hard_limit_usd": [5]}, "hard_limit_usd"),
    ({"hard_limit_usd": {"usd": 5}}, "hard_limit_usd"),
    ({"hard_limit_usd": -1}, "hard_limit_usd"),
    ({"hard_limit_usd": -0.01}, "hard_limit_usd"),
    ({"hard_limit_usd": "nan"}, "hard_limit_usd"),
    ({"hard_limit_usd": "inf"}, "hard_limit_usd"),
    ({"hard_limit_usd": 1e300}, "hard_limit_usd"),
    ({"hard_limit_usd": "1_000"}, "hard_limit_usd"),
    ({"hard_limit_usd": " 5 "}, "hard_limit_usd"),
    ({"hard_limit_usd": ""}, "hard_limit_usd"),
    ({"hard_limit_usd": "0x10"}, "hard_limit_usd"),
    ({"hard_limit_usd": "-5"}, "hard_limit_usd"),
    ({"hard_limit_usd": 1e-200}, "hard_limit_usd"),
    ({"hard_limit_usd": 5, "soft_limit_usd": "x"}, "soft_limit_usd"),
    ({"hard_limit_usd": 5, "soft_limit_usd": -1}, "soft_limit_usd"),
    ({"hard_limit_usd": 5, "soft_limit_usd": 5.01}, "soft_limit_usd"),
    ({"hard_limit_usd": 5, "rpm_limit": 1.5}, "rpm_limit"),
    ({"hard_limit_usd": 5, "rpm_limit": "ten"}, "rpm_limit"),
    ({"hard_limit_usd": 5, "rpm_limit": -1}, "rpm_limit"),
    ({"hard_limit_usd": 5, "rpm_limit": False}, "rpm_limit"),
    ({"hard_limit_usd": 5, "rpm_limit": 1e30}, "rpm_limit"),
    ({"hard_limit_usd": 5, "until": 1}, "until"),
    ({"hard_limit_usd": 5, "until": 0}, "until"),
    ({"hard_limit_usd": 5, "until": "soon"}, "until"),
    ({"hard_limit_usd": 5, "until": FUTURE + 0.5}, "until"),
    ({"hard_limit_usd": 5, "until": FUTURE * 1000}, "until"),  # milliseconds
]


@pytest.mark.parametrize("body,field", REFUSED)
def test_policy_and_override_refuse_a_bad_value_and_name_the_field(table, body, field):
    for route, extra, path in (
        ("PUT /policy/{scope}", {}, {"scope": "USER#u-2"}),
        ("POST /override", {"sub": "u-2"}, {}),
    ):
        status, out = _call(route, {**body, **extra}, path=path)
        assert status == 400, (route, body, out)
        assert out["field"] == field and out["error"].startswith(field + ":"), out
    assert table.items == {}  # nothing stored, nothing audited


@pytest.mark.parametrize("raw,field", [
    ('{"hard_limit_usd": NaN}', "hard_limit_usd"),
    ('{"hard_limit_usd": Infinity}', "hard_limit_usd"),
    ('{"hard_limit_usd": -Infinity}', "hard_limit_usd"),
    ('{"hard_limit_usd": 1e999}', "hard_limit_usd"),
    ('{"hard_limit_usd": 5, "soft_limit_usd": NaN}', "soft_limit_usd"),
    ('{"hard_limit_usd": 5, "rpm_limit": Infinity}', "rpm_limit"),
    ('{"hard_limit_usd": 5, "until": NaN}', "until"),
])
def test_policy_refuses_the_non_finite_numbers_a_json_parser_lets_through(table, raw, field):
    status, out = _call("PUT /policy/{scope}", raw=raw, path={"scope": "DEFAULT"})
    assert (status, out["field"]) == (400, field), out
    assert table.items == {}


def test_a_body_that_is_not_an_object_is_a_400(table):
    for raw in ("[1]", '"x"', "5", "null"):
        status, _out = _call("PUT /policy/{scope}", raw=raw, path={"scope": "DEFAULT"})
        assert status == 400, raw
    assert table.items == {}


def test_zero_is_accepted_for_the_hard_limit_and_the_request_rate(table):
    status, out = _call("PUT /policy/{scope}", {"hard_limit_usd": 0, "rpm_limit": 0, "soft_limit_usd": 3},
                        path={"scope": "DEFAULT"})
    assert status == 200, out
    row = table.items[("POLICY#DEFAULT", "POLICY")]
    # 0 is no limit, so a soft limit above it is not refused
    assert (row["hard_limit_usd"]["N"], row["rpm_limit"]["N"], row["soft_limit_usd"]["N"]) == ("0.0", "0", "3.0")
    assert len(_audits(table, "PUT_POLICY")) == 1
    status, out = _call("POST /override", {"sub": "u-2", "hard_limit_usd": 0, "rpm_limit": 0})
    assert status == 200, out
    row = table.items[("POLICY#USER#u-2", "POLICY")]
    assert (row["hard_limit_usd"]["N"], row["rpm_limit"]["N"]) == ("0.0", "0")


def test_a_number_written_as_text_is_taken_and_until_must_be_after_now(table, monkeypatch):
    monkeypatch.setattr(admin.time, "time", lambda: 1_800_000_000.5)
    status, out = _call("PUT /policy/{scope}", {"hard_limit_usd": "12.5", "soft_limit_usd": "1e1", "rpm_limit": "7"},
                        path={"scope": "DEFAULT"})
    assert status == 200, out
    row = table.items[("POLICY#DEFAULT", "POLICY")]
    assert (row["hard_limit_usd"]["N"], row["soft_limit_usd"]["N"], row["rpm_limit"]["N"]) == ("12.5", "10.0", "7")
    for until, want in ((1_799_999_999, 400), (1_800_000_000, 400), (1_800_000_001, 200)):
        status, out = _call("PUT /policy/{scope}", {"hard_limit_usd": 5, "until": until}, path={"scope": "USER#u-2"})
        assert status == want, (until, out)
        assert want == 200 or out["field"] == "until"


def test_a_valid_policy_is_stored_as_given(table):
    status, out = _call("POST /override", {"sub": "u-2", "hard_limit_usd": "12.5", "soft_limit_usd": 12.5,
                                            "rpm_limit": 60.0, "until": FUTURE, "note": "launch week"})
    assert status == 200, out
    row = table.items[("POLICY#USER#u-2", "POLICY")]
    assert row["hard_limit_usd"]["N"] == "12.5" and row["soft_limit_usd"]["N"] == "12.5"
    assert row["rpm_limit"]["N"] == "60" and row["override_until"]["N"] == str(FUTURE)
    # the soft limit defaults to the hard limit, the rate to 30, and null is absent
    status, _ = _call("PUT /policy/{scope}", {"hard_limit_usd": 7, "soft_limit_usd": None, "rpm_limit": None,
                                               "until": None}, path={"scope": "DEFAULT"})
    row = table.items[("POLICY#DEFAULT", "POLICY")]
    assert status == 200 and (row["soft_limit_usd"]["N"], row["rpm_limit"]["N"]) == ("7.0", "30")
    assert "override_until" not in row


def test_pricing_refresh_is_started_asynchronously_and_answers_202(table, monkeypatch):
    calls = []

    class Lam:
        def invoke(self, **kw):
            calls.append(kw)
            return {"StatusCode": 202}

    monkeypatch.setitem(admin._clients, "lambda", Lam())
    monkeypatch.setattr(admin, "PRICING_REFRESHER_FN", "refresher")
    table.items[("PRICING#_CATALOG", "META")] = {
        "pk": {"S": "PRICING#_CATALOG"}, "sk": {"S": "META"},
        "refresh_generation": {"N": "7"}, "refreshed_at": {"N": "1700000000"}, "model_count": {"N": "40"},
    }
    status, out = _call("POST /pricing/refresh")
    assert status == 202
    assert out == {"started": True, "refresh_generation": 7, "refreshed_at": 1700000000}
    assert calls == [{"FunctionName": "refresher", "InvocationType": "Event"}]
    audit = _audits(table, "REFRESH_PRICING")
    assert len(audit) == 1 and json.loads(audit[0]["before"]["S"])["refresh_generation"] == 7

    # before the first refresh there is no generation to name
    del table.items[("PRICING#_CATALOG", "META")]
    status, out = _call("POST /pricing/refresh")
    assert (status, out) == (202, {"started": True, "refresh_generation": None, "refreshed_at": None})

    # an invocation that is refused is not audited as started
    class Refusing:
        def invoke(self, **kw):
            raise ClientError({"Error": {"Code": "TooManyRequestsException"}}, "Invoke")

    monkeypatch.setitem(admin._clients, "lambda", Refusing())
    for key in [k for k in table.items if k[0].startswith("AUDIT#")]:
        del table.items[key]
    with pytest.raises(ClientError):
        _call("POST /pricing/refresh")
    assert _audits(table) == []

    monkeypatch.setattr(admin, "PRICING_REFRESHER_FN", "")
    assert _call("POST /pricing/refresh")[0] == 400


W = "2026-07"
COUNTER = ("USE#u-2#" + W, "COUNTER")


def _seed(table, used="4.2", est="0.75", estimates=(("a", "0.5"), ("b", "0.25")), sub="u-2", window=W):
    table.items[("USE#%s#%s" % (sub, window), "COUNTER")] = {
        "pk": {"S": "USE#%s#%s" % (sub, window)}, "sk": {"S": "COUNTER"}, "w": {"S": window},
        "used_usd": {"N": used}, "est_usd": {"N": est}, "alerted": {"S": "soft"}, "req_count": {"N": "9"},
    }
    for name, usd in estimates:
        _estimate(table, name, usd, sub=sub, window=window)


def _estimate(table, name, usd, sub="u-2", window=W, state="OPEN"):
    table.items[("EST#est#" + name, "EST")] = {
        "pk": {"S": "EST#est#" + name}, "sk": {"S": "EST"}, "state": {"S": state},
        "sub": {"S": sub}, "window": {"S": window}, "usd": {"N": usd}, "created_at": {"N": "1"},
    }


def _state(table, name):
    return table.items[("EST#est#" + name, "EST")]["state"]["S"]


def _snapshot(table):
    return json.dumps({"|".join(k): v for k, v in table.items.items()}, sort_keys=True)


def test_reset_closes_the_open_estimates_of_that_user_and_window(table):
    _seed(table)
    _estimate(table, "other-user", "0.4", sub="u-3")
    _estimate(table, "other-window", "0.3", window="2026-06")
    _estimate(table, "settled", "0.2", state="SETTLED")
    status, out = _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert status == 200, out
    assert out == {"reset": True, "sub": "u-2", "window": W, "estimates_closed": 2, "estimates_closed_usd": 0.75}
    counter = table.items[COUNTER]
    assert decimal.Decimal(counter["used_usd"]["N"]) == 0 and decimal.Decimal(counter["est_usd"]["N"]) == 0
    assert counter["alerted"]["S"] == "" and counter["req_count"]["N"] == "9"
    # a state the sweeper (OPEN only) and the debit function (OPEN only) leave alone
    assert admin.RESET_STATE == "RESET"
    assert (_state(table, "a"), _state(table, "b")) == ("RESET", "RESET")
    assert (_state(table, "other-user"), _state(table, "other-window"), _state(table, "settled")) == (
        "OPEN", "OPEN", "SETTLED")
    assert len(table.tx_calls) == 1  # the counter and both estimates, one write
    audit = _audits(table, "COUNTER_RESET")
    assert len(audit) == 1 and audit[0]["target"]["S"] == "u-2#" + W
    assert json.loads(audit[0]["before"]["S"])["used_usd"] == 4.2
    assert json.loads(audit[0]["after"]["S"]) == {"used_usd": 0, "estimates_closed": 2, "estimates_closed_usd": 0.75}


def test_reset_keeps_on_the_counter_an_estimate_it_did_not_close(table):
    # est_usd holds 1.0: the two estimates the index shows and one admitted a
    # moment ago that it does not show yet. That one settles later and takes
    # its 0.25 off: the counter must still hold it.
    _seed(table, est="1.0")
    assert _call("POST /counter-reset", {"sub": "u-2", "window": W})[0] == 200
    assert decimal.Decimal(table.items[COUNTER]["est_usd"]["N"]) == decimal.Decimal("0.25")
    assert decimal.Decimal(table.items[COUNTER]["used_usd"]["N"]) == 0


def test_reset_of_a_user_with_no_counter_and_no_estimates(table):
    status, out = _call("POST /counter-reset", {"sub": "u-9", "window": W})
    assert status == 200 and out["estimates_closed"] == 0
    counter = table.items[("USE#u-9#" + W, "COUNTER")]
    assert (counter["used_usd"]["N"], counter["est_usd"]["N"], counter["w"]["S"]) == ("0", "0", W)


def test_reset_that_meets_a_conflict_is_tried_again_and_passes(table, monkeypatch):
    _seed(table)
    waits, ceilings = [], []
    monkeypatch.setattr(admin.time, "sleep", waits.append)

    def uniform(low, high):
        ceilings.append((low, high))
        return high / 2

    monkeypatch.setattr(admin.random, "uniform", uniform)
    table.tx_script = [
        _canceled(["TransactionConflict", "None", "None"]),  # an admission holds the counter
        ClientError({"Error": {"Code": "TransactionConflictException"}}, "TransactWriteItems"),
        _canceled(["None", "TransactionConflict", "None"]),  # a settlement holds an estimate
    ]
    status, out = _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert status == 200 and out["estimates_closed"] == 2, out
    assert len(table.tx_calls) == 4 and len(waits) == 3
    # each wait is drawn at random below a ceiling that doubles
    assert ceilings == [(0, 0.05), (0, 0.1), (0, 0.2)] and waits == [0.025, 0.05, 0.1]
    assert decimal.Decimal(table.items[COUNTER]["used_usd"]["N"]) == 0
    assert _state(table, "a") == _state(table, "b") == "RESET"
    assert len(_audits(table, "COUNTER_RESET")) == 1


def test_reset_answers_409_when_the_conflict_outlasts_its_tries(table):
    _seed(table)
    before = _snapshot(table)
    table.tx_script = [_canceled(["TransactionConflict", "None", "None"])] * admin.RESET_ATTEMPTS
    status, out = _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert status == 409 and "busy" in out["error"] and "try again" in out["error"], out
    assert admin.RESET_ATTEMPTS == 5 and len(table.tx_calls) == 5
    assert _snapshot(table) == before  # counter and estimates as they were, no audit row
    assert _audits(table) == []


def test_estimates_closed_by_others_between_tries_do_not_spend_the_conflict_bound(table):
    n = 8
    _seed(table, used="3", est="0.08", estimates=[("e%d" % i, "0.01") for i in range(n)])

    def settle(i):
        def step(_tx):
            # another writer settles one estimate (and takes it off est_usd) before this try
            table.items[("EST#est#e%d" % i, "EST")]["state"] = {"S": "SETTLED"}
            est = decimal.Decimal(table.items[COUNTER]["est_usd"]["N"]) - decimal.Decimal("0.01")
            table.items[COUNTER]["est_usd"] = {"N": format(est, "f")}
        return step

    # seven tries each find one estimate no longer OPEN: more rounds than the conflict bound
    table.tx_script = [settle(i) for i in range(7)]
    status, out = _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert status == 200 and out["estimates_closed"] == 1, out
    assert len(table.tx_calls) == 8 > admin.RESET_ATTEMPTS
    counter = table.items[COUNTER]
    assert decimal.Decimal(counter["used_usd"]["N"]) == 0 and decimal.Decimal(counter["est_usd"]["N"]) == 0


def test_a_cancellation_that_names_no_cause_is_not_tried_for_ever(table):
    _seed(table)
    table.tx_script = [_canceled(["None", "None", "None"])]
    with pytest.raises(ClientError):
        _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert len(table.tx_calls) == 1 and _audits(table) == []


def test_the_sweeper_leaves_an_estimate_a_reset_closed(table, monkeypatch):
    import importlib.util
    _seed(table)
    stale = dict(table.items[("EST#est#a", "EST")])  # as a late index read still shows it: OPEN
    assert _call("POST /counter-reset", {"sub": "u-2", "window": W})[0] == 200
    monkeypatch.setenv("TABLE", "t")
    spec = importlib.util.spec_from_file_location(
        "sweeper_for_reset", pathlib.Path(__file__).resolve().parent.parent / "sweeper" / "index.py")
    sweeper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sweeper)
    monkeypatch.setattr(sweeper, "ddb", table)
    monkeypatch.setattr(sweeper, "_metric", lambda *a, **k: None)
    after_reset = _snapshot(table)
    sweeper.handler({}, None)  # its query asks for OPEN: a RESET estimate is not in it
    assert sweeper._resolve(stale, 2_000_000_000) == (sweeper.SETTLED, 0.0, [])  # and its write holds only on OPEN
    assert _snapshot(table) == after_reset


def test_reset_leaves_an_estimate_settled_meanwhile_to_its_settlement(table):
    _seed(table)

    def settle_a(_tx):
        # the debit function settles estimate a between the index read and the write
        table.items[("EST#est#a", "EST")]["state"] = {"S": "SETTLED"}
        table.items[COUNTER]["est_usd"] = {"N": "0.25"}

    table.tx_script = [settle_a]
    status, out = _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert status == 200 and (out["estimates_closed"], out["estimates_closed_usd"]) == (1, 0.25), out
    assert (_state(table, "a"), _state(table, "b")) == ("SETTLED", "RESET")
    # a's 0.5 came off once (by its settlement), b's 0.25 once (by the reset)
    assert decimal.Decimal(table.items[COUNTER]["est_usd"]["N"]) == 0
    assert len(table.tx_calls) == 2 and len(table.tx_calls[1]) == 2


def test_reset_fails_on_a_cancellation_that_is_not_a_conflict(table):
    _seed(table)
    before = _snapshot(table)
    table.tx_script = [_canceled(["ThrottlingError", "None", "None"])]
    with pytest.raises(ClientError):
        _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert _snapshot(table) == before


def test_reset_closes_more_estimates_than_one_transaction_holds_in_pages(table):
    n = admin.RESET_PAGE * 2 + 5
    _seed(table, used="3", est=format(decimal.Decimal("0.01") * n, "f"),
          estimates=[("e%03d" % i, "0.01") for i in range(n)])
    table.page_size = 50  # the index answers in pages too

    seen = []

    def between(_tx):
        # what an admission arriving between two transactions reads
        c = table.items[COUNTER]
        still_open = sum(1 for (pk, _), it in table.items.items()
                         if pk.startswith("EST#") and it["state"]["S"] == "OPEN")
        seen.append((c["used_usd"]["N"], decimal.Decimal(c["est_usd"]["N"]), still_open))

    table.tx_script = [None, between, between]
    status, out = _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert status == 200 and out["estimates_closed"] == n, out
    assert [len(tx) for tx in table.tx_calls] == [100, 100, 6]
    # spend as before the reset, and exactly the estimates still open
    assert seen == [("3", decimal.Decimal("0.01") * (n - 99), n - 99),
                    ("3", decimal.Decimal("0.01") * (n - 198), n - 198)]
    counter = table.items[COUNTER]
    assert decimal.Decimal(counter["used_usd"]["N"]) == 0 and decimal.Decimal(counter["est_usd"]["N"]) == 0
    assert len(_audits(table, "COUNTER_RESET")) == 1


def test_reset_stopped_between_pages_says_what_it_closed_and_claims_no_reset(table):
    n = admin.RESET_PAGE + 3
    _seed(table, used="3", est=format(decimal.Decimal("0.01") * n, "f"),
          estimates=[("e%03d" % i, "0.01") for i in range(n)])
    table.tx_script = [None] + [_canceled(["TransactionConflict"] + ["None"] * 3)] * admin.RESET_ATTEMPTS
    status, out = _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert status == 409 and out["estimates_closed"] == admin.RESET_PAGE, out
    counter = table.items[COUNTER]
    # spend not reset; est_usd holds the three estimates still open
    assert counter["used_usd"]["N"] == "3" and decimal.Decimal(counter["est_usd"]["N"]) == decimal.Decimal("0.03")
    assert _audits(table, "COUNTER_RESET") == []
    partial = _audits(table, "COUNTER_RESET_INCOMPLETE")
    assert len(partial) == 1 and json.loads(partial[0]["after"]["S"])["estimates_closed"] == admin.RESET_PAGE


def test_reset_that_fails_after_a_page_records_what_stands(table):
    n = admin.RESET_PAGE + 3
    _seed(table, used="3", est=format(decimal.Decimal("0.01") * n, "f"),
          estimates=[("e%03d" % i, "0.01") for i in range(n)])
    table.tx_script = [None, _canceled(["ThrottlingError"] + ["None"] * 3)]
    with pytest.raises(ClientError):
        _call("POST /counter-reset", {"sub": "u-2", "window": W})
    assert table.items[COUNTER]["used_usd"]["N"] == "3"
    assert _audits(table, "COUNTER_RESET") == []
    partial = _audits(table, "COUNTER_RESET_INCOMPLETE")
    assert len(partial) == 1 and json.loads(partial[0]["after"]["S"])["estimates_closed"] == admin.RESET_PAGE


def test_reset_refuses_its_own_caller_and_a_bad_window(table):
    assert _call("POST /counter-reset", {"sub": "admin-1"})[0] == 403
    assert _call("POST /counter-reset", {"sub": "u-2", "window": "2026-7"})[0] == 400
    assert _call("POST /counter-reset", {"sub": "u-2", "window": 202607})[0] == 400
    assert _call("POST /counter-reset", {"sub": ["u-2"]})[0] == 400
    assert table.items == {} and table.tx_calls == []


# ── GET /metrics: the two metrics published only with dimensions ────────────

class FakeCloudWatch:
    """Answers get_metric_data from a list of pages and keeps each call."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get_metric_data(self, **kw):
        self.calls.append(kw)
        return self.pages[len(self.calls) - 1]


def _result(qid, label, points):
    import datetime
    return {
        "Id": qid, "Label": label, "StatusCode": "Complete",
        "Timestamps": [datetime.datetime.fromtimestamp(t, datetime.timezone.utc) for t, _ in points],
        "Values": [v for _, v in points],
    }


def _metrics_with(monkeypatch, pages, range_key="24h"):
    cw = FakeCloudWatch(pages)
    monkeypatch.setattr(admin, "_client", lambda name: cw)
    return admin._metrics(range_key), cw


def test_denies_and_degraded_checks_are_asked_by_dimension_not_by_value(monkeypatch):
    _out, cw = _metrics_with(monkeypatch, [{"MetricDataResults": []}])
    queries = cw.calls[0]["MetricDataQueries"]
    by_dimension = {q["Expression"]: q for q in queries if "Expression" in q}
    assert set(by_dimension) == {
        "SEARCH('{Metering,Mode,Reason} MetricName=\"DenyDecisions\"', 'Sum', 900)",
        "SEARCH('{Metering,Reason} MetricName=\"DegradedChecks\"', 'Sum', 900)",
    }
    # each series found is labelled with its own dimension values
    labels = {q["Expression"].split('"')[1]: q["Label"] for q in by_dimension.values()}
    assert labels == {
        "DenyDecisions": "${PROP('Dim.Mode')}|${PROP('Dim.Reason')}",
        "DegradedChecks": "${PROP('Dim.Reason')}",
    }
    # the answers are told apart by the query's id, which no other query has
    assert {q["Id"]: q["Expression"].split('"')[1] for q in by_dimension.values()} == {
        "b0": "DenyDecisions", "b1": "DegradedChecks",
    }
    assert len({q["Id"] for q in queries}) == len(queries)
    # neither is also asked without dimensions (CloudWatch answers that with
    # nothing), and no query names a reason: one added later is found too
    plain = [q["MetricStat"]["Metric"] for q in queries if "MetricStat" in q]
    assert not [m for m in plain if m["MetricName"] in ("DenyDecisions", "DegradedChecks")]
    reasons = list(_interceptor_reasons()) + ["jwt", "outer"]
    for q in by_dimension.values():
        assert not [r for r in reasons if r in q["Expression"] or r in q["Label"]]


def _interceptor_reasons():
    import ast
    source = (HERE.parent.parent / "gateway" / "metering-interceptor" / "index.py").read_text()
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "REFUSALS":
            return [k.value for k in node.value.keys] + ["quota", "rate"]
    raise AssertionError("the interceptor has no REFUSALS table")


def test_the_period_of_the_search_follows_the_range(monkeypatch):
    _out, cw = _metrics_with(monkeypatch, [{"MetricDataResults": []}], "7d")
    searches = [q for q in cw.calls[0]["MetricDataQueries"] if "Expression" in q]
    assert [q["Expression"].rsplit(", ", 1)[1] for q in searches] == ["3600)", "3600)"]
    assert [q["Period"] for q in searches] == [3600, 3600]


def test_denies_and_degraded_checks_come_back_per_reason_with_the_mode(monkeypatch):
    out, _cw = _metrics_with(monkeypatch, [{"MetricDataResults": [
        _result("m0", "spend_usd", [(1000, 0.5)]),
        _result("b0", "ENFORCE|quota", [(1000, 2.0), (1900, 1.0)]),
        _result("b0", "ENFORCE|key_fetch", [(1900, 4.0)]),
        _result("b0", "OBSERVE|quota", [(1000, 7.0)]),
        # a reason the interceptor gains later needs no change here
        _result("b0", "ENFORCE|some_later_reason", [(1000, 1.0)]),
        # found by the search, with no datapoint in this range: left out
        _result("b0", "OBSERVE|rate", []),
        _result("b1", "store", [(1000, 3.0)]),
        _result("b1", "jwt", [(1900, 1.0)]),
    ]}])
    assert out["breakdowns"]["denies"] == [
        {"mode": "ENFORCE", "reason": "key_fetch", "points": [[1900, 4.0]]},
        {"mode": "ENFORCE", "reason": "quota", "points": [[1000, 2.0], [1900, 1.0]]},
        {"mode": "ENFORCE", "reason": "some_later_reason", "points": [[1000, 1.0]]},
        {"mode": "OBSERVE", "reason": "quota", "points": [[1000, 7.0]]},
    ]
    assert out["breakdowns"]["degraded_checks"] == [
        {"reason": "jwt", "points": [[1900, 1.0]]},
        {"reason": "store", "points": [[1000, 3.0]]},
    ]
    # the undimensioned series are as before, and the two are not among them
    assert out["series"] == {"spend_usd": [[1000, 0.5]]}


def test_a_metrics_answer_in_pages_is_read_to_the_end(monkeypatch):
    out, cw = _metrics_with(monkeypatch, [
        {"MetricDataResults": [
            _result("m0", "spend_usd", [(1000, 0.5)]),
            _result("b0", "ENFORCE|store", [(1000, 1.0)]),
        ], "NextToken": "page-2"},
        {"MetricDataResults": [
            _result("m0", "spend_usd", [(1900, 0.25)]),
            _result("b0", "ENFORCE|store", [(1900, 2.0)]),
            _result("b1", "store", [(1900, 5.0)]),
        ]},
    ])
    assert [c.get("NextToken") for c in cw.calls] == [None, "page-2"]
    assert cw.calls[0]["MetricDataQueries"] == cw.calls[1]["MetricDataQueries"]
    assert out["series"]["spend_usd"] == [[1000, 0.5], [1900, 0.25]]
    assert out["breakdowns"]["denies"] == [
        {"mode": "ENFORCE", "reason": "store", "points": [[1000, 1.0], [1900, 2.0]]},
    ]
    assert out["breakdowns"]["degraded_checks"] == [{"reason": "store", "points": [[1900, 5.0]]}]


def test_a_series_whose_label_is_not_its_dimension_values_is_left_out(monkeypatch):
    # a label CloudWatch did not fill from the dimensions names no mode or reason
    out, _cw = _metrics_with(monkeypatch, [{"MetricDataResults": [
        _result("b0", "DenyDecisions", [(1000, 9.0)]),
        _result("b0", "ENFORCE|quota|extra", [(1000, 9.0)]),
        _result("b0", "ENFORCE|quota", [(1000, 1.0)]),
        _result("b1", "store|extra", [(1000, 9.0)]),
    ]}])
    assert out["breakdowns"] == {
        "denies": [{"mode": "ENFORCE", "reason": "quota", "points": [[1000, 1.0]]}],
        "degraded_checks": [],
    }
