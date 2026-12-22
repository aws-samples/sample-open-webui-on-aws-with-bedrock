# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The served check (gateway/served-check/index.py): on each lane, a request
the gateway admits is answered by a model.

It is the Gateway stack's, so it runs with the metering module or without it:
no table, no bus. These tests put stubs in the place of the pool, the secret,
CloudWatch and the gateway's address, and hold what a run does in the pool,
what it sends on each lane, what counts as a reply, and what a run reports:
exactly one of ServedCheckOK and ServedCheckFailure, and a failed run raises.
"""

import http.client
import importlib.util
import json
import logging
import pathlib
import re

import pytest

import test_canary_served as served

HERE = pathlib.Path(__file__).parent
SOURCE = HERE.parent.parent / "gateway" / "served-check" / "index.py"
URL = served.URL
USERNAME = "served-check@example.invalid"
POOL = "us-east-1_EXAMPLE"
CLIENT = "example-check-client"
SECRET = "arn:aws:secretsmanager:us-east-1:111111111111:secret:open-webui/served-check-password-AbCdEf"
PASSWORD = "example-password"
TOKEN = "example.access.token"
ALL_LANES = served.ALL_LANES

REQUESTS = {
    "chat/completions": {
        "model": "bedrock/qwen.qwen3-32b",
        "messages": [{"role": "user", "content": "check"}],
        "max_tokens": 1,
    },
    "responses": {"model": "bedrock/openai.gpt-oss-20b", "input": "check", "max_output_tokens": 16, "store": False},
    "messages": {
        "model": "bedrock/anthropic.claude-haiku-4-5",
        "anthropic_version": "bedrock-2023-05-31",
        "messages": [{"role": "user", "content": "check"}],
        "max_tokens": 1,
    },
}


class _NotFound(Exception):
    pass


class _Pool:
    """The pool's own directory, as the five calls the check makes see it."""

    class exceptions:
        UserNotFoundException = _NotFound

    def __init__(self):
        self.users = {}
        self.groups = {}
        self.calls = []
        self.fail = {}

    def _call(self, name, kwargs):
        self.calls.append((name, kwargs))
        if name in self.fail:
            raise self.fail[name]

    def admin_get_user(self, **kwargs):
        self._call("admin_get_user", kwargs)
        if kwargs["Username"] not in self.users:
            raise _NotFound()
        return {"Username": kwargs["Username"]}

    def admin_create_user(self, **kwargs):
        self._call("admin_create_user", kwargs)
        self.users[kwargs["Username"]] = None

    def admin_set_user_password(self, **kwargs):
        self._call("admin_set_user_password", kwargs)
        self.users[kwargs["Username"]] = kwargs["Password"]

    def admin_add_user_to_group(self, **kwargs):
        self._call("admin_add_user_to_group", kwargs)
        self.groups.setdefault(kwargs["Username"], set()).add(kwargs["GroupName"])

    def admin_initiate_auth(self, **kwargs):
        self._call("admin_initiate_auth", kwargs)
        assert self.users[kwargs["AuthParameters"]["USERNAME"]] == kwargs["AuthParameters"]["PASSWORD"]
        return {"AuthenticationResult": {"AccessToken": TOKEN}}

    @property
    def names(self):
        return [name for name, _ in self.calls]


class _Secrets:
    def __init__(self):
        self.asked = []

    def get_secret_value(self, **kwargs):
        self.asked.append(kwargs)
        return {"SecretString": PASSWORD}


class _CloudWatch:
    def __init__(self):
        self.puts = []
        self.fail = None

    def put_metric_data(self, **kwargs):
        if self.fail:
            raise self.fail
        self.puts.append(kwargs)

    @property
    def names(self):
        return [datum["MetricName"] for put in self.puts for datum in put["MetricData"]]


def _load(monkeypatch, lanes=ALL_LANES, answers=None, environment=None):
    for name, value in {
        "USER_POOL_ID": POOL,
        "CLIENT_ID": CLIENT,
        "PASSWORD_SECRET_ARN": SECRET,
        "GATEWAY_URL": URL,
        **(environment or {}),
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("USERNAME", "GROUP", "TARGET_PREFIX", "METRIC_NAMESPACE"):
        if name not in (environment or {}):
            monkeypatch.delenv(name, raising=False)
    if lanes is not None:
        monkeypatch.setenv("LANES", lanes if isinstance(lanes, str) else json.dumps(lanes))
    else:
        monkeypatch.delenv("LANES", raising=False)
    spec = importlib.util.spec_from_file_location("served_check", SOURCE)
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    check.idp, check.sm, check.cw = _Pool(), _Secrets(), _CloudWatch()
    gateway = served._Gateway(answers)
    monkeypatch.setattr(check, "_urlopen_https", gateway)
    return check, gateway


# ── A run that is answered ──────────────────────────────────────────────────


@pytest.mark.parametrize("lane", list(ALL_LANES))
def test_the_lane_is_called_with_the_checks_users_token_and_its_reply_is_ok(monkeypatch, lane):
    check, gateway = _load(monkeypatch, {lane: ALL_LANES[lane]})

    assert check.handler({}, None) is None

    assert check.cw.names == ["ServedCheckOK"]
    [(called, body, headers, timeout)] = gateway.requests
    assert called == lane and body == REQUESTS[lane]
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Content-type"] == "application/json"
    assert timeout == 30


def test_the_responses_request_is_not_stored(monkeypatch):
    """Amazon Bedrock keeps a response for 30 days unless the request says
    `store: false`; nothing reads the check's again."""
    check, gateway = _load(monkeypatch, {"responses": "openai.gpt-oss-20b"})

    check.handler({}, None)

    [(_, body, _, _)] = gateway.requests
    assert body["store"] is False
    # The other lanes have no such field to send.
    assert "store" not in check._chat("m") and "store" not in check._messages("m")


def test_a_run_calls_every_lane_in_order_and_reports_once(monkeypatch):
    check, gateway = _load(monkeypatch)

    check.handler({}, None)
    check.handler({}, None)

    assert gateway.lanes == list(ALL_LANES) * 2
    assert check.cw.names == ["ServedCheckOK", "ServedCheckOK"]
    # One datum a report, in the check's namespace, with no dimension.
    assert check.cw.puts[0] == {
        "Namespace": "OpenWebUI/ServedCheck",
        "MetricData": [{"MetricName": "ServedCheckOK", "Value": 1, "Unit": "Count"}],
    }


def test_the_functions_own_lanes_without_the_setting_are_the_two_open_weight_ones(monkeypatch):
    """The stack always names the lanes (infra/test/served-check.test.ts);
    this is the function's own default, the same two."""
    check, gateway = _load(monkeypatch, lanes=None)

    check.handler({}, None)

    assert [(lane, body["model"]) for lane, body, *_ in gateway.requests] == [
        ("chat/completions", "bedrock/qwen.qwen3-32b"),
        ("responses", "bedrock/openai.gpt-oss-20b"),
    ]


def test_the_address_and_the_names_are_the_stacks(monkeypatch):
    check, gateway = _load(
        monkeypatch,
        {"messages": "anthropic.claude-haiku-4-5"},
        environment={
            "GATEWAY_URL": f"{URL}/",
            "USERNAME": "dev-check@example.invalid",
            "GROUP": "dev-check",
            "METRIC_NAMESPACE": "Dev/Check",
        },
    )

    check.handler({}, None)

    # A trailing slash of the address is not doubled (the stub holds the path).
    assert gateway.lanes == ["messages"]
    assert check.idp.users == {"dev-check@example.invalid": PASSWORD}
    assert check.idp.groups == {"dev-check@example.invalid": {"dev-check"}}
    assert check.cw.puts[0]["Namespace"] == "Dev/Check"


# ── The check's user ────────────────────────────────────────────────────────


def test_the_first_run_makes_the_user_with_the_secrets_password_and_puts_it_in_the_checks_group_alone(monkeypatch):
    check, gateway = _load(monkeypatch)

    check.handler({}, None)

    assert check.sm.asked == [{"SecretId": SECRET}]
    assert check.idp.names == [
        "admin_get_user", "admin_create_user", "admin_set_user_password", "admin_add_user_to_group",
        "admin_initiate_auth",
    ]
    calls = dict(check.idp.calls)
    # No invitation is sent, and no attribute is set: no e-mail to verify, no role.
    assert calls["admin_create_user"] == {"UserPoolId": POOL, "Username": USERNAME, "MessageAction": "SUPPRESS"}
    assert calls["admin_set_user_password"] == {
        "UserPoolId": POOL, "Username": USERNAME, "Password": PASSWORD, "Permanent": True,
    }
    assert calls["admin_add_user_to_group"] == {"UserPoolId": POOL, "Username": USERNAME, "GroupName": "served-check"}
    # Through the check's client, with the flow only a signed call is served.
    assert calls["admin_initiate_auth"] == {
        "UserPoolId": POOL,
        "ClientId": CLIENT,
        "AuthFlow": "ADMIN_USER_PASSWORD_AUTH",
        "AuthParameters": {"USERNAME": USERNAME, "PASSWORD": PASSWORD},
    }
    # One user, in one group.
    assert check.idp.users == {USERNAME: PASSWORD}
    assert check.idp.groups == {USERNAME: {"served-check"}}


def test_a_later_run_makes_no_user_and_sets_the_password_and_the_group_again(monkeypatch):
    check, gateway = _load(monkeypatch)
    check.handler({}, None)
    check.idp.calls.clear()

    check.handler({}, None)

    assert check.idp.names == [
        "admin_get_user", "admin_set_user_password", "admin_add_user_to_group", "admin_initiate_auth",
    ]
    assert check.idp.groups == {USERNAME: {"served-check"}}


@pytest.mark.parametrize("left", ["another-password", None], ids=["a secret made again", "a user made and no further"])
def test_a_user_that_is_there_with_another_password_or_none_signs_in(monkeypatch, left):
    """`servedCheck` off and on again makes a new secret while the user stays
    in the pool; a first run can end between the create and the password."""
    check, gateway = _load(monkeypatch)
    check.idp.users[USERNAME] = left

    check.handler({}, None)

    assert "admin_create_user" not in check.idp.names
    assert check.idp.users == {USERNAME: PASSWORD}
    assert check.cw.names == ["ServedCheckOK"]


def test_every_call_into_the_pool_is_for_the_checks_own_user(monkeypatch):
    """The calls are the five the role is given (infra/test/served-check.test.ts
    holds the role), each for USERNAME, and the function has no other client."""
    check, gateway = _load(monkeypatch)

    check.handler({}, None)
    check.handler({}, None)

    assert set(check.idp.names) == {
        "admin_get_user", "admin_create_user", "admin_set_user_password", "admin_add_user_to_group",
        "admin_initiate_auth",
    }
    for name, kwargs in check.idp.calls:
        assert kwargs["UserPoolId"] == POOL
        assert (kwargs.get("Username") or kwargs["AuthParameters"]["USERNAME"]) == USERNAME
    source = SOURCE.read_text()
    assert sorted(set(re.findall(r"boto3\.(?:client|resource)\(\s*[\"']([a-z0-9-]+)", source))) == [
        "cloudwatch", "cognito-idp", "secretsmanager",
    ]
    assert source.count("boto3.") == 3


# ── A run that is not answered ──────────────────────────────────────────────

REFUSALS = [
    # (what, lane, the answer, the log's status and code)
    ("the gateway's authorizer refuses the token", "chat/completions",
     (403, {"error": {"code": "insufficient_scope", "message": "Insufficient scope"}}), "403", "insufficient_scope"),
    ("the account cannot call the model", "messages",
     (403, {"type": "error", "error": {"type": "permission_error", "message": "not authorized"}}), "403", "permission_error"),
    ("the model is not there", "responses",
     (404, {"error": {"code": "model_not_found", "message": "no such model"}}), "404", "model_not_found"),
    ("a fault behind the gateway", "chat/completions", (500, b"<html>Internal Server Error</html>"), "500", ""),
    ("200 with an error in place of a reply", "chat/completions",
     (200, {"error": {"code": "internal_error", "message": "no"}}), "200", "internal_error"),
    ("200 with something that is not a model's reply", "messages", (200, {"tools": []}), "200", ""),
    ("200 with a body that is no JSON object", "responses", (200, b"[1, 2]"), "200", ""),
    ("a response that failed", "responses",
     (200, {"object": "response", "status": "failed", "error": {"code": "server_error"}}), "200", "server_error"),
    ("no answer in time", "messages", TimeoutError("timed out"), "none", "TimeoutError"),
    ("a connection that is refused", "chat/completions", ConnectionRefusedError("refused"), "none", "ConnectionRefusedError"),
    ("an answer cut short", "responses", http.client.IncompleteRead(b""), "none", "IncompleteRead"),
]


@pytest.mark.parametrize("what, lane, answer, status, code", REFUSALS, ids=[r[0] for r in REFUSALS])
def test_a_lane_that_is_not_answered_fails_the_run(monkeypatch, caplog, what, lane, answer, status, code):
    check, gateway = _load(monkeypatch, answers={lane: answer})

    with caplog.at_level(logging.ERROR), pytest.raises(check.ServedCheckFailed) as failure:
        check.handler({}, None)

    # The failure is written, once, and the invocation fails: the function's
    # Errors count the run as its metric does.
    assert check.cw.names == ["ServedCheckFailure"]
    assert str(failure.value) == f"no model's reply on {lane}"
    # The other lanes are still called: the log says which lane it is.
    assert gateway.lanes == list(ALL_LANES)
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("SERVED CHECK FAILED")]
    assert line.startswith(f"SERVED CHECK FAILED: lane={lane} status={status} code={code} body=")


def test_every_failed_lane_is_named_and_the_run_reports_one_failure(monkeypatch, caplog):
    refused = (403, {"error": {"code": "access_denied", "message": "no"}})
    check, gateway = _load(monkeypatch, answers={"chat/completions": refused, "messages": refused})

    with caplog.at_level(logging.ERROR), pytest.raises(check.ServedCheckFailed) as failure:
        check.handler({}, None)

    assert str(failure.value) == "no model's reply on chat/completions, messages"
    assert check.cw.names == ["ServedCheckFailure"]
    assert len([r for r in caplog.records if r.getMessage().startswith("SERVED CHECK FAILED")]) == 2


def test_the_log_of_a_refusal_holds_no_token_and_no_more_than_300_characters_of_the_answer(monkeypatch, caplog):
    echo = {"error": {"code": "bad_request", "message": f"Bearer {TOKEN} " + "x" * 1000}}
    check, gateway = _load(monkeypatch, {"responses": "openai.gpt-oss-20b"}, answers={"responses": (400, echo)})

    with caplog.at_level(logging.ERROR), pytest.raises(check.ServedCheckFailed):
        check.handler({}, None)

    text = "\n".join(r.getMessage() for r in caplog.records)
    assert TOKEN not in text and PASSWORD not in text
    assert "[token]" in text
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("SERVED CHECK FAILED")]
    assert len(line.split(" body=", 1)[1]) == 300


def test_a_reply_cut_at_the_token_limit_is_a_reply(monkeypatch):
    incomplete = {"object": "response", "status": "incomplete", "error": None, "output": []}
    check, gateway = _load(monkeypatch, {"responses": "openai.gpt-oss-20b"}, answers={"responses": (200, incomplete)})

    check.handler({}, None)

    assert check.cw.names == ["ServedCheckOK"]


# ── A run that cannot reach its verdict ─────────────────────────────────────


@pytest.mark.parametrize("step", [
    "admin_get_user", "admin_create_user", "admin_set_user_password", "admin_add_user_to_group",
    "admin_initiate_auth",
])
def test_a_run_that_cannot_sign_in_reports_failure_raises_and_calls_no_model(monkeypatch, step):
    check, gateway = _load(monkeypatch)
    check.idp.fail[step] = RuntimeError(f"{step} refused")

    with pytest.raises(RuntimeError, match=f"{step} refused"):
        check.handler({}, None)

    assert check.cw.names == ["ServedCheckFailure"]
    assert gateway.requests == []


def test_a_run_that_cannot_read_its_password_reports_failure_and_calls_nothing_in_the_pool(monkeypatch):
    check, gateway = _load(monkeypatch)

    def refused(**kwargs):
        raise RuntimeError("secret refused")

    check.sm.get_secret_value = refused

    with pytest.raises(RuntimeError, match="secret refused"):
        check.handler({}, None)

    assert check.cw.names == ["ServedCheckFailure"]
    assert check.idp.calls == [] and gateway.requests == []


def test_a_run_that_cannot_complete_raises_its_own_error_also_when_its_metric_cannot_be_written(monkeypatch):
    check, gateway = _load(monkeypatch)
    check.idp.fail["admin_initiate_auth"] = RuntimeError("sign-in refused")
    check.cw.fail = RuntimeError("cloudwatch is away")

    with pytest.raises(RuntimeError, match="sign-in refused"):
        check.handler({}, None)

    assert check.cw.names == []


@pytest.mark.parametrize("lane, body", [
    ("chat/completions", {"choices": []}),
    ("chat/completions", {"choices": "none"}),
    ("messages", {"type": "message"}),
    ("messages", {"type": "error", "content": []}),
    ("responses", {"object": "response", "status": "in_progress"}),
    ("responses", {"object": "list", "status": "completed"}),
])
def test_a_200_that_is_not_the_lanes_reply_is_no_reply(monkeypatch, lane, body):
    check, gateway = _load(monkeypatch, {lane: ALL_LANES[lane]}, answers={lane: (200, body)})

    with pytest.raises(check.ServedCheckFailed):
        check.handler({}, None)

    assert check.cw.names == ["ServedCheckFailure"]


@pytest.mark.parametrize("address", ["http://gateway.example/inference", "https:///inference", "ftp://gateway.example"])
def test_the_opener_refuses_an_address_that_is_not_https_with_a_host(monkeypatch, address):
    check, _ = _load(monkeypatch)
    spec = importlib.util.spec_from_file_location("served_check_real", SOURCE)
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)

    with pytest.raises(ValueError, match="refusing URL that is not https"):
        real._urlopen_https(address, timeout=1)


def test_the_waits_of_a_run_that_gets_no_answer_fit_the_functions_time_out(monkeypatch):
    """Three lanes that each wait TIMEOUT_S once, and the calls before them,
    end inside the 120 seconds the stack gives the function
    (infra/test/served-check.test.ts holds the 120)."""
    check, _ = _load(monkeypatch)

    assert len(check.LANE) * check.TIMEOUT_S <= 90
    assert check._AWS.connect_timeout + check._AWS.read_timeout <= 8
    assert check._AWS.retries == {"total_max_attempts": 2, "mode": "standard"}


@pytest.mark.parametrize("lanes, shown", [
    ("not json", "not json"),
    ("[]", "[]"),
    ("{}", "{}"),
    ('{"embeddings": "amazon.titan-embed"}', "embeddings"),
    ('{"responses": ""}', "responses"),
    ('{"responses": 3}', "responses"),
])
def test_lanes_that_are_not_lanes_fail_the_run_before_any_call(monkeypatch, lanes, shown):
    check, gateway = _load(monkeypatch, lanes)

    with pytest.raises(ValueError, match="LANES must be a JSON object of lane") as failure:
        check.handler({}, None)

    assert shown in str(failure.value)
    assert check.cw.names == ["ServedCheckFailure"]
    assert check.idp.calls == [] and gateway.requests == []


def test_an_address_that_is_not_https_is_not_called(monkeypatch, caplog):
    check, _ = _load(monkeypatch, {"messages": "anthropic.claude-haiku-4-5"}, environment={"GATEWAY_URL": "file:///etc"})
    # The real opener, which refuses the scheme before it opens anything.
    spec = importlib.util.spec_from_file_location("served_check_real", SOURCE)
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    monkeypatch.setattr(check, "_urlopen_https", real._urlopen_https)

    with caplog.at_level(logging.ERROR), pytest.raises(check.ServedCheckFailed):
        check.handler({}, None)

    assert check.cw.names == ["ServedCheckFailure"]
    assert any("status=none code=ValueError" in r.getMessage() for r in caplog.records)


def test_a_failed_run_raises_also_when_its_metric_cannot_be_written(monkeypatch):
    check, gateway = _load(monkeypatch, answers={"messages": (403, {"error": {"type": "permission_error"}})})
    check.cw.fail = RuntimeError("cloudwatch is away")

    with pytest.raises(check.ServedCheckFailed):
        check.handler({}, None)

    assert check.cw.names == []


def test_an_answered_run_whose_metric_cannot_be_written_raises(monkeypatch):
    """No run ends without an error and without a report: the silent alarm
    and the function's Errors both see this one."""
    check, gateway = _load(monkeypatch)
    check.cw.fail = RuntimeError("cloudwatch is away")

    with pytest.raises(RuntimeError, match="cloudwatch is away"):
        check.handler({}, None)

    assert gateway.lanes == list(ALL_LANES)
