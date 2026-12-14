# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The canaries run more than once.

Each canary keeps one policy row for its synthetic user, and the block canary
a counter pinned over that policy's limit. Every run sets them again: the
first run creates the rows, a later run puts back whatever was changed since.
These tests call the handler more than once against one stubbed table, the
way the hourly schedule does, and hold that each run reaches its verdict from
the rows it wrote, also when an operator edited them in between. They also
hold what a run that cannot finish reports."""

import base64
import importlib.util
import itertools
import json
import pathlib
import re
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
        self.groups = {}
        self.calls = []

    def admin_add_user_to_group(self, UserPoolId, Username, GroupName):
        # Cognito refuses a user that does not exist; a member added again stays one.
        assert UserPoolId == "us-east-1_EXAMPLE"
        assert Username in self.users, "the canary user is put in a group before it exists"
        self.calls.append("admin_add_user_to_group")
        self.groups.setdefault(Username, set()).add(GroupName)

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
        self.calls.append("admin_initiate_auth")
        return {"AuthenticationResult": {"AccessToken": _access_token(SUB)}}


class _Table:
    """The DynamoDB calls the canary makes, on one in-memory table.

    update_item applies the SET and REMOVE clauses of the expression it is
    given, with if_not_exists and attribute name placeholders, as DynamoDB
    does; anything else in an expression fails the test. So does a reserved
    word written as an attribute name without a placeholder, which DynamoDB
    refuses (only the words this table's attributes could meet are listed)."""

    RESERVED = {"state", "status", "name", "value", "user", "data", "counter", "timestamp", "ttl", "comment"}

    def __init__(self):
        self.items = {}
        self.updated_keys = []

    @staticmethod
    def _key(key):
        return (key["pk"]["S"], key["sk"]["S"])

    def update_item(self, TableName, Key, UpdateExpression, ExpressionAttributeValues, ExpressionAttributeNames=None):
        assert TableName == "t"
        names = ExpressionAttributeNames or {}
        clauses = re.fullmatch(r"SET (?P<set>.+?)(?: REMOVE (?P<remove>.+))?", UpdateExpression.strip())
        assert clauses, UpdateExpression
        key = self._key(Key)
        self.updated_keys.append(key)
        item = self.items.setdefault(key, dict(Key))
        before = dict(item)
        used_values = set()
        for assignment in re.split(r",\s*(?![^(]*\))", clauses["set"]):
            target, value = (part.strip() for part in assignment.split("=", 1))
            assert target.lower() not in self.RESERVED, assignment
            target = names.get(target, target)
            assert re.fullmatch(r"\w+", target), assignment
            kept = re.fullmatch(r"if_not_exists\((\w+),\s*(:\w+)\)", value)
            if kept:
                used_values.add(kept[2])
                item[target] = before.get(kept[1], ExpressionAttributeValues[kept[2]])
            else:
                assert re.fullmatch(r":\w+", value), assignment
                used_values.add(value)
                item[target] = ExpressionAttributeValues[value]
        for name in (clauses["remove"] or "").split(","):
            if name.strip():
                item.pop(names.get(name.strip(), name.strip()), None)
        # DynamoDB refuses an expression value or name that is not used.
        assert used_values == set(ExpressionAttributeValues)
        assert all(placeholder in UpdateExpression for placeholder in names)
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

    table = _Table()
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


def _gateway(table):
    """The gateway's admission, as gateway/metering-interceptor/index.py
    (_admit) decides it from the rows of the table: the user's policy and this
    month's counter. Over the hard limit is 429 quota_exceeded; anything else
    is admitted and answered by the model."""
    calls = []

    def chat(token, url):
        window = time.strftime("%Y-%m", time.gmtime())
        counter = table.items.get((f"USE#{SUB}#{window}", "COUNTER"), {})
        policy = table.items.get(POLICY_KEY, {})
        used = float(counter.get("used_usd", {}).get("N", "0")) + max(
            0.0, float(counter.get("est_usd", {}).get("N", "0"))
        )
        hard = float(policy.get("hard_limit_usd", {}).get("N", "25"))
        refused = hard > 0 and used >= hard
        calls.append(refused)
        return _denied(token, url) if refused else (200, {"choices": []})

    return chat, calls


def _operator_edits_policy(table, hard_usd, until=None):
    """PUT /policy/user/{sub} of the admin API: the whole row is replaced."""
    now = int(time.time())
    item = {
        "pk": {"S": POLICY_KEY[0]},
        "sk": {"S": POLICY_KEY[1]},
        "hard_limit_usd": {"N": str(float(hard_usd))},
        "soft_limit_usd": {"N": str(float(hard_usd))},
        "rpm_limit": {"N": "30"},
        "updated_by": {"S": "operator-sub"},
        "updated_at": {"N": str(now)},
        "state": {"S": "POLICY"},
        "created_at": {"N": str(now - 7)},  # not the second the canary's next run reads
    }
    if until:
        item["override_until"] = {"N": str(until)}
    table.items[POLICY_KEY] = item


def _operator_resets_counter(table, window):
    """POST /counter/reset of the admin API."""
    counter = table.items.setdefault((f"USE#{SUB}#{window}", "COUNTER"), {})
    counter.update(
        {
            "used_usd": {"N": "0"},
            "est_usd": {"N": "0"},
            "alerted": {"S": ""},
            "updated_at": {"N": str(int(time.time()))},
            "w": {"S": window},
        }
    )


def test_block_canary_reports_ok_on_its_second_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    chat, calls = _gateway(table)
    monkeypatch.setattr(canary, "_chat", chat)
    clock = itertools.count(1_700_000_000, 3600)  # no two readings alike
    monkeypatch.setattr(canary.time, "time", lambda: next(clock))

    canary.handler({}, None)
    policy_after_first_run = dict(table.items[POLICY_KEY])
    canary.handler({}, None)

    assert metrics == ["BlockCanaryOK", "BlockCanaryOK"]
    assert calls == [True, True]
    # The second run wrote the row again and left it as the first made it,
    # created_at included.
    assert table.updated_keys.count(POLICY_KEY) == 2
    assert table.items[POLICY_KEY] == policy_after_first_run
    assert policy_after_first_run == {
        "pk": {"S": POLICY_KEY[0]},
        "sk": {"S": POLICY_KEY[1]},
        "hard_limit_usd": {"N": "0.000001"},
        "soft_limit_usd": {"N": "0.000001"},
        "rpm_limit": {"N": "60"},
        "note": {"S": "metering block canary policy (managed by the canary Lambda)"},
        "state": {"S": "POLICY"},
        "created_at": policy_after_first_run["created_at"],
    }
    # The user was made once, by the first run.
    assert canary.idp.users == {"metering-block-canary@example.invalid": "example-password"}


def test_block_canary_is_refused_after_its_policy_was_raised_and_its_counter_reset(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    chat, calls = _gateway(table)
    monkeypatch.setattr(canary, "_chat", chat)
    window = canary.time.strftime("%Y-%m", canary.time.gmtime())
    counter_key = (f"USE#{SUB}#{window}", "COUNTER")

    canary.handler({}, None)
    policy_after_first_run = dict(table.items[POLICY_KEY])
    _operator_edits_policy(table, 1000, until=int(time.time()) + 86400)
    _operator_resets_counter(table, window)
    # Where the edits stand, the gateway admits this user.
    assert chat("token", "url")[0] == 200
    edited_created_at = table.items[POLICY_KEY]["created_at"]
    del calls[:]

    canary.handler({}, None)

    assert calls == [True]
    assert metrics == ["BlockCanaryOK", "BlockCanaryOK"]
    # The row is the canary's again: its limits and note, nothing of the edit.
    assert table.items[POLICY_KEY] == {**policy_after_first_run, "created_at": edited_created_at}
    assert table.items[counter_key]["used_usd"] == {"N": "1"}


@pytest.mark.parametrize("edit", ["policy", "counter"])
def test_block_canary_puts_back_each_of_the_two_rows(monkeypatch, edit):
    """Either edit alone admits the user, so each row's write is held alone."""
    canary, table, metrics = _load(monkeypatch, "block")
    chat, calls = _gateway(table)
    monkeypatch.setattr(canary, "_chat", chat)
    window = canary.time.strftime("%Y-%m", canary.time.gmtime())

    canary.handler({}, None)
    if edit == "policy":
        _operator_edits_policy(table, 1000)
    else:
        _operator_resets_counter(table, window)
    assert chat("token", "url")[0] == 200
    canary.handler({}, None)

    assert calls == [True, False, True]
    assert metrics == ["BlockCanaryOK", "BlockCanaryOK"]


def test_block_canary_still_reports_a_gateway_that_admits_on_its_second_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _denied)
    canary.handler({}, None)
    monkeypatch.setattr(canary, "_chat", lambda token, url: (200, {"choices": []}))
    canary.handler({}, None)

    assert metrics == ["BlockCanaryOK", "BlockCanaryFailure"]


def test_a_block_canary_the_gateway_refuses_for_its_groups_reports_once_and_is_not_a_failed_run(monkeypatch):
    """The gateway's group check answers 403: a verdict, so Lambda does not try the run again."""
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(
        canary, "_chat", lambda token, url: (403, {"error": {"code": "insufficient_scope"}})
    )

    canary.handler({}, None)

    assert metrics == ["BlockCanaryFailure"]


def test_capture_canary_reports_ok_on_its_second_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "capture")
    window = canary.time.strftime("%Y-%m", canary.time.gmtime())
    counter_key = (f"USE#{SUB}#{window}", "COUNTER")
    bus = _Bus(table)  # the first run finds no counter row: settlement creates it
    monkeypatch.setattr(canary, "events", bus)

    canary.handler({}, None)
    canary.handler({}, None)

    assert metrics == ["CaptureCanaryOK", "CaptureCanaryOK"]
    assert table.items[counter_key]["req_count"] == {"N": "2"}
    assert table.items[POLICY_KEY]["hard_limit_usd"] == {"N": "1000"}
    # This canary writes its policy and nothing else: the counter is the
    # pipeline's (here, the bus stub's), and holds only what settlement wrote.
    assert table.updated_keys == [POLICY_KEY, POLICY_KEY]
    assert set(table.items[counter_key]) == {"pk", "sk", "req_count"}
    assert [e["EventBusName"] for e in bus.entries] == ["b", "b"]
    # The policy row says that this user's usage is made up; the debit
    # function reads it there (test_capture_canary_not_spend.py).
    assert table.items[POLICY_KEY]["synthetic"] == {"BOOL": True}


def test_capture_canary_marks_its_policy_row_before_it_sends_its_event(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "capture")
    marked_at_send = []

    class Bus(_Bus):
        def put_events(self, Entries):
            marked_at_send.append(table.items.get(POLICY_KEY, {}).get("synthetic"))
            return super().put_events(Entries)

    monkeypatch.setattr(canary, "events", Bus(table))
    canary.handler({}, None)
    # an edit through the admin API replaces the row, and the mark with it
    _operator_edits_policy(table, 0.5)
    assert "synthetic" not in table.items[POLICY_KEY]
    canary.handler({}, None)

    assert metrics == ["CaptureCanaryOK", "CaptureCanaryOK"]
    assert marked_at_send == [{"BOOL": True}, {"BOOL": True}]


def test_only_the_capture_canary_marks_its_user(monkeypatch):
    """The block canary's call is refused and the served canary's calls are
    real: neither user's usage is marked as made up."""
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _denied)
    canary.handler({}, None)
    assert metrics == ["BlockCanaryOK"] and "synthetic" not in table.items[POLICY_KEY]

    canary, table, metrics = _load(monkeypatch, "served")
    monkeypatch.setattr(canary, "events", _Bus(table))
    monkeypatch.setattr(canary, "_post", lambda token, url, payload, timeout: (
        200, {"choices": [{}], "object": "response", "status": "completed", "usage": {}}))
    canary.handler({}, None)
    assert metrics == ["ServedCanaryOK"] and "synthetic" not in table.items[POLICY_KEY]


@pytest.mark.parametrize("mode", ["block", "served"])
def test_a_canary_whose_requests_are_real_takes_the_mark_off_the_row_it_is_given(monkeypatch, mode):
    """A user that was the capture canary's (a function given another mode,
    or another function given that user) holds the mark; real calls must not
    be settled as made up."""
    canary, table, metrics = _load(monkeypatch, mode)
    table.items[POLICY_KEY] = {"pk": {"S": POLICY_KEY[0]}, "sk": {"S": "POLICY"}, "synthetic": {"BOOL": True}}
    canary._set_policy(SUB, "100")
    assert "synthetic" not in table.items[POLICY_KEY]
    assert table.items[POLICY_KEY]["hard_limit_usd"] == {"N": "100"}


def test_capture_canary_sets_its_policy_again_and_leaves_its_counter(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "capture")
    window = canary.time.strftime("%Y-%m", canary.time.gmtime())
    counter_key = (f"USE#{SUB}#{window}", "COUNTER")
    monkeypatch.setattr(canary, "events", _Bus(table))

    canary.handler({}, None)
    _operator_edits_policy(table, 0.5, until=int(time.time()) + 86400)
    _operator_resets_counter(table, window)
    counter_after_reset = {k: v for k, v in table.items[counter_key].items() if k != "req_count"}
    canary.handler({}, None)

    assert metrics == ["CaptureCanaryOK", "CaptureCanaryOK"]
    policy = table.items[POLICY_KEY]
    assert policy["hard_limit_usd"] == policy["soft_limit_usd"] == {"N": "1000"}
    assert policy["note"] == {"S": "metering capture canary policy (managed by the canary Lambda)"}
    assert not {"override_until", "updated_by", "updated_at"} & set(policy)
    # The reset counter is as the operator left it, but for the settled request.
    assert {k: v for k, v in table.items[counter_key].items() if k != "req_count"} == counter_after_reset
    assert table.updated_keys == [POLICY_KEY, POLICY_KEY]


def test_capture_canary_reports_failure_when_the_event_never_settles(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "capture")
    monkeypatch.setattr(canary, "events", _Bus(table, settles=False))
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(canary.time, "time", lambda: next(clock))

    canary.handler({}, None)
    canary.handler({}, None)

    assert metrics == ["CaptureCanaryFailure", "CaptureCanaryFailure"]


def test_a_refused_policy_write_is_a_failed_run(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _denied)

    def throttled(**kwargs):
        raise botocore.exceptions.ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "UpdateItem"
        )

    monkeypatch.setattr(table, "update_item", throttled)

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


COUNTER_PK = f"USE#{SUB}#"


def _held(table, times, code="TransactionConflictException"):
    """The table's update_item, refusing the first `times` writes to the
    canary's counter the way DynamoDB refuses a plain write to an item that a
    transaction holds. Returns the list of the tries, refused or not."""
    real, tries = table.update_item, []

    def update_item(**kwargs):
        if kwargs["Key"]["pk"]["S"].startswith(COUNTER_PK):
            tries.append(kwargs)
            if len(tries) <= times:
                raise botocore.exceptions.ClientError(
                    {"Error": {"Code": code, "Message": "Transaction is ongoing for the item"}}, "UpdateItem"
                )
        return real(**kwargs)

    table.update_item = update_item
    return tries


def test_a_counter_pin_refused_for_a_transactions_hold_is_tried_again(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    chat, calls = _gateway(table)
    monkeypatch.setattr(canary, "_chat", chat)
    waits = []
    monkeypatch.setattr(canary.time, "sleep", waits.append)
    monkeypatch.setattr(canary.random, "uniform", lambda low, high: (low, high))
    tries = _held(table, 2)

    canary.handler({}, None)

    assert len(tries) == 3 and metrics == ["BlockCanaryOK"] and calls == [True]
    window = time.strftime("%Y-%m", time.gmtime())
    assert table.items[(f"{COUNTER_PK}{window}", "COUNTER")]["used_usd"] == {"N": "1"}
    # a random wait before each further try, its ceiling doubled each time
    assert waits == [(0, 0.02), (0, 0.04)]


def test_a_counter_held_through_every_try_is_a_failed_run_as_before(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", lambda token, url: pytest.fail("no call without the pin"))
    waits = []
    monkeypatch.setattr(canary.time, "sleep", waits.append)
    monkeypatch.setattr(canary.random, "uniform", lambda low, high: (low, high))
    tries = _held(table, 99)

    with pytest.raises(botocore.exceptions.ClientError) as refused:
        canary.handler({}, None)

    assert refused.value.response["Error"]["Code"] == "TransactionConflictException"
    assert len(tries) == canary.PIN_ATTEMPTS == 5
    assert waits == [(0, 0.02), (0, 0.04), (0, 0.08), (0, 0.16)]  # none after the last try
    assert metrics == ["BlockCanaryFailure"]


def test_a_counter_pin_refused_for_any_other_cause_is_not_tried_again(monkeypatch):
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _denied)
    tries = _held(table, 99, code="ProvisionedThroughputExceededException")

    with pytest.raises(botocore.exceptions.ClientError):
        canary.handler({}, None)

    assert len(tries) == 1 and metrics == ["BlockCanaryFailure"]



# ── The canaries' group (the gateway's group check) ─────────────────────────


@pytest.mark.parametrize("mode", ["block", "capture"])
def test_a_canary_user_that_exists_is_put_in_the_canaries_group_before_it_signs_in(monkeypatch, mode):
    canary, table, metrics = _load(monkeypatch, mode)
    username = f"metering-{mode}-canary@example.invalid"
    # A deployment from before the group check: the user is there, in no group.
    canary.idp.users[username] = "example-password"
    if mode == "block":
        monkeypatch.setattr(canary, "_chat", _gateway(table)[0])
    else:
        monkeypatch.setattr(canary, "events", _Bus(table))

    canary.handler({}, None)

    assert canary.idp.groups == {username: {"metering-canary"}}
    # Before the sign-in: the token carries the groups the user is in when it is issued.
    assert canary.idp.calls == ["admin_add_user_to_group", "admin_initiate_auth"]
    assert metrics == [f"{mode.capitalize()}CanaryOK"]


@pytest.mark.parametrize("mode", ["block", "capture"])
def test_a_new_canary_user_is_put_in_the_group_and_every_later_run_does_it_again(monkeypatch, mode):
    canary, table, metrics = _load(monkeypatch, mode)
    username = f"metering-{mode}-canary@example.invalid"
    if mode == "block":
        monkeypatch.setattr(canary, "_chat", _gateway(table)[0])
    else:
        monkeypatch.setattr(canary, "events", _Bus(table))

    canary.handler({}, None)
    # Someone takes the user out of the group; the next run puts it back.
    canary.idp.groups.clear()
    canary.handler({}, None)

    assert canary.idp.groups == {username: {"metering-canary"}}
    assert canary.idp.calls == ["admin_add_user_to_group", "admin_initiate_auth"] * 2


def test_the_group_is_the_one_the_stack_names(monkeypatch):
    monkeypatch.setenv("CANARY_GROUP", "another-group")
    canary, table, metrics = _load(monkeypatch, "block")
    monkeypatch.setattr(canary, "_chat", _gateway(table)[0])

    canary.handler({}, None)

    assert canary.idp.groups == {"metering-block-canary@example.invalid": {"another-group"}}


@pytest.mark.parametrize("mode, metric", [("block", "BlockCanaryFailure"), ("capture", "CaptureCanaryFailure")])
def test_a_run_that_cannot_join_the_group_reports_failure_and_does_not_sign_in(monkeypatch, mode, metric):
    canary, table, metrics = _load(monkeypatch, mode)

    def refused(**kwargs):
        raise botocore.exceptions.ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "Group not found."}}, "AdminAddUserToGroup"
        )

    monkeypatch.setattr(canary.idp, "admin_add_user_to_group", refused)

    with pytest.raises(botocore.exceptions.ClientError):
        canary.handler({}, None)
    assert metrics == [metric]
    assert canary.idp.calls == []
