# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The canaries run more than once.

Each canary keeps one policy row for its synthetic user and creates it with a
conditional write. The first run creates the row; every later run finds it.
These tests call the handler twice against one stubbed table, the way the
hourly schedule does, and hold that the second run reaches its verdict and
reports it. They also hold what a run that cannot finish reports."""

import base64
import importlib.util
import json
import pathlib
import time

import botocore.exceptions
import pytest

HERE = pathlib.Path(__file__).parent

ENV = {
    "TABLE": "t",
    "BUS": "b",
    "USER_POOL_ID": "us-east-1_EXAMPLE",
    "CLIENT_ID": "example-client-id",
    "PASSWORD_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:111111111111:secret:example",
    "GATEWAY_URL_PARAM": "/example/gateway-url",
}
SUB = "00000000-0000-4000-8000-000000000001"
POLICY_KEY = (f"POLICY#USER#{SUB}", "POLICY")


def _access_token(sub: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


class _Idp:
    """The pool: the canary user is created on the first run and signs in."""

    def __init__(self, exceptions):
        self.exceptions = exceptions
        self.users = {}

    def admin_get_user(self, UserPoolId, Username):
        if Username not in self.users:
            raise self.exceptions.UserNotFoundException(
                {"Error": {"Code": "UserNotFoundException", "Message": "User does not exist."}}, "AdminGetUser"
            )
        return {}

    def admin_create_user(self, UserPoolId, Username, MessageAction):
        assert MessageAction == "SUPPRESS"
        self.users[Username] = None

    def admin_set_user_password(self, UserPoolId, Username, Password, Permanent):
        assert Permanent is True
        self.users[Username] = Password

    def admin_initiate_auth(self, **kwargs):
        return {"AuthenticationResult": {"AccessToken": _access_token(SUB)}}


class _Table:
    """The DynamoDB calls the canary makes, on one in-memory table.

    put_item honours the one condition the canary uses and refuses with the
    client's own ConditionalCheckFailedException, as DynamoDB does."""

    def __init__(self, exceptions):
        self.exceptions = exceptions
        self.items = {}
        self.puts = 0
        self.refused_puts = 0

    @staticmethod
    def _key(key):
        return (key["pk"]["S"], key["sk"]["S"])

    def put_item(self, TableName, Item, ConditionExpression=None):
        assert TableName == "t"
        assert ConditionExpression in (None, "attribute_not_exists(pk)")
        self.puts += 1
        key = self._key(Item)
        if ConditionExpression and key in self.items:
            self.refused_puts += 1
            raise self.exceptions.ConditionalCheckFailedException(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"}},
                "PutItem",
            )
        self.items[key] = dict(Item)
        return {}

    def update_item(self, TableName, Key, UpdateExpression, ExpressionAttributeValues):
        assert TableName == "t"
        assert UpdateExpression == "SET used_usd = if_not_exists(used_usd, :one)"
        item = self.items.setdefault(self._key(Key), dict(Key))
        item.setdefault("used_usd", ExpressionAttributeValues[":one"])
        return {}

    def get_item(self, TableName, Key, ConsistentRead=False):
        assert TableName == "t"
        item = self.items.get(self._key(Key))
        return {"Item": item} if item else {}


class _Bus:
    """EventBridge and the debit function behind it: an accepted usage event
    settles as one more request on the subject's counter."""

    def __init__(self, table, settles=True):
        self.table = table
        self.settles = settles
        self.entries = []

    def put_events(self, Entries):
        self.entries.extend(Entries)
        for entry in Entries:
            detail = json.loads(entry["Detail"])
            if not self.settles:
                continue
            window = time.strftime("%Y-%m", time.gmtime(detail["ts"]))
            key = (f"USE#{detail['sub']}#{window}", "COUNTER")
            counter = self.table.items.setdefault(
                key, {"pk": {"S": key[0]}, "sk": {"S": key[1]}, "req_count": {"N": "0"}}
            )
            counter["req_count"] = {"N": str(int(counter["req_count"]["N"]) + 1)}
        return {"FailedEntryCount": 0}


def _load(monkeypatch, mode):
    for name, value in {**ENV, "MODE": mode, "USERNAME": f"metering-{mode}-canary@example.invalid"}.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location(f"canary_{mode}", HERE.parent / "canary" / "index.py")
    canary = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(canary)

    table = _Table(canary.ddb.exceptions)
    metrics = []
    monkeypatch.setattr(canary, "idp", _Idp(canary.idp.exceptions))
    monkeypatch.setattr(canary, "ddb", table)
    monkeypatch.setattr(canary, "_password", lambda: "example-password")
    monkeypatch.setattr(canary, "_gateway_url", lambda: "https://gateway.example.invalid/inference")
    monkeypatch.setattr(canary, "_metric", lambda name, value=1: metrics.append(name))
    monkeypatch.setattr(canary.time, "sleep", lambda seconds: None)
    return canary, table, metrics


def _denied(token, url):
    return 429, {"error": {"code": "quota_exceeded"}}


def test_block_canary_reports_ok_on_its_second_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _denied)

    canary.handler({}, None)
    policy_after_first_run = dict(table.items[POLICY_KEY])
    canary.handler({}, None)

    assert metrics == ["BlockCanaryOK", "BlockCanaryOK"]
    # The second run met the row of the first and left it as it was.
    assert (table.puts, table.refused_puts) == (2, 1)
    assert table.items[POLICY_KEY] == policy_after_first_run
    assert policy_after_first_run["hard_limit_usd"] == {"N": "0.000001"}
    # The user was made once, by the first run.
    assert canary.idp.users == {"metering-block-canary@example.invalid": "example-password"}


def test_block_canary_still_reports_a_gateway_that_admits_on_its_second_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _denied)
    canary.handler({}, None)
    monkeypatch.setattr(canary, "_chat", lambda token, url: (200, {"choices": []}))
    canary.handler({}, None)

    assert metrics == ["BlockCanaryOK", "BlockCanaryFailure"]


def test_capture_canary_reports_ok_on_its_second_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "capture")
    window = canary.time.strftime("%Y-%m", canary.time.gmtime())
    counter_key = (f"USE#{SUB}#{window}", "COUNTER")
    bus = _Bus(table)  # the first run finds no counter row: settlement creates it
    monkeypatch.setattr(canary, "events", bus)

    canary.handler({}, None)
    canary.handler({}, None)

    assert metrics == ["CaptureCanaryOK", "CaptureCanaryOK"]
    assert (table.puts, table.refused_puts) == (2, 1)
    assert table.items[counter_key]["req_count"] == {"N": "2"}
    assert table.items[POLICY_KEY]["hard_limit_usd"] == {"N": "1000"}
    assert [e["EventBusName"] for e in bus.entries] == ["b", "b"]


def test_capture_canary_reports_failure_when_the_event_never_settles(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "capture")
    monkeypatch.setattr(canary, "events", _Bus(table, settles=False))
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(canary.time, "time", lambda: next(clock))

    canary.handler({}, None)
    canary.handler({}, None)

    assert metrics == ["CaptureCanaryFailure", "CaptureCanaryFailure"]


def test_any_other_refused_policy_write_is_a_failed_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _denied)

    def throttled(**kwargs):
        raise botocore.exceptions.ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "PutItem"
        )

    monkeypatch.setattr(table, "put_item", throttled)

    with pytest.raises(botocore.exceptions.ClientError):
        canary.handler({}, None)
    assert metrics == ["BlockCanaryFailure"]


@pytest.mark.parametrize("mode,metric", [("block", "BlockCanaryFailure"), ("capture", "CaptureCanaryFailure")])
def test_a_run_that_cannot_sign_in_reports_failure_and_fails(monkeypatch, mode, metric):
    canary, table, metrics = _load(monkeypatch, mode)

    def refused(**kwargs):
        raise RuntimeError("sign-in refused")

    monkeypatch.setattr(canary.idp, "admin_initiate_auth", refused)

    with pytest.raises(RuntimeError, match="sign-in refused"):
        canary.handler({}, None)
    assert metrics == [metric]


def test_a_failure_that_cannot_be_reported_keeps_the_first_error(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")

    def refused(**kwargs):
        raise RuntimeError("sign-in refused")

    def no_metrics(name, value=1):
        raise RuntimeError("metric refused")

    monkeypatch.setattr(canary.idp, "admin_initiate_auth", refused)
    monkeypatch.setattr(canary, "_metric", no_metrics)

    with pytest.raises(RuntimeError, match="sign-in refused"):
        canary.handler({}, None)
