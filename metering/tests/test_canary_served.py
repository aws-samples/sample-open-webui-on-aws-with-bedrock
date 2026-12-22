# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The served canary: an admitted request is answered by a model, each lane.

The block canary passes on a refusal and the capture canary never calls the
gateway, so neither sees a gateway that admits a request and cannot serve it.
The served canary sends one request on each lane it is given and reports OK
only when every one of them is answered 200 with a model's reply. These tests
put a stub in the place of the gateway's address and hold, lane by lane, what
is sent, what counts as a reply, what a refusal reports and logs, and what
the run writes to the books."""

import importlib.util
import http.client
import io
import json
import logging
import pathlib
import urllib.error

import pytest

import test_canary_runs as runs

HERE = pathlib.Path(__file__).parent
URL = "https://gateway.example.invalid/inference"
USERNAME = "metering-served-canary@example.invalid"
ALL_LANES = {
    "chat/completions": "qwen.qwen3-32b",
    "responses": "openai.gpt-oss-20b",
    "messages": "anthropic.claude-haiku-4-5",
}

# What bedrock-mantle answers each lane's request with (ids shortened).
REPLIES = {
    "chat/completions": {
        "id": "chatcmpl-example",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "The"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 14, "completion_tokens": 1, "total_tokens": 15},
    },
    "responses": {
        "id": "resp_example",
        "object": "response",
        "status": "completed",
        "error": None,
        "output": [],
        "usage": {"input_tokens": 69, "output_tokens": 16, "total_tokens": 85},
    },
    "messages": {
        "id": "msg_bdrk_example",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "Hello"}],
        "usage": {"input_tokens": 9, "output_tokens": 1},
    },
}


class _Answer:
    def __init__(self, status, raw):
        self.status, self._raw = status, raw

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Gateway:
    """The gateway's address. Each lane answers what `answers` holds for it:
    (status, body), or an exception to raise; the lane's reply otherwise."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.requests = []

    def __call__(self, request, timeout):
        assert request.full_url.startswith(f"{URL}/v1/"), request.full_url
        lane = request.full_url.removeprefix(f"{URL}/v1/")
        self.requests.append((lane, json.loads(request.data), dict(request.header_items()), timeout))
        answer = self.answers.get(lane, (200, REPLIES[lane]))
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(raw))
        return _Answer(status, raw)

    @property
    def lanes(self):
        return [lane for lane, *_ in self.requests]


def _load(monkeypatch, lanes=ALL_LANES, answers=None):
    if lanes is not None:
        monkeypatch.setenv("SERVED_LANES", lanes if isinstance(lanes, str) else json.dumps(lanes))
    else:
        monkeypatch.delenv("SERVED_LANES", raising=False)
    canary, table, metrics = runs._load(monkeypatch, "served")
    monkeypatch.setattr(canary, "_gateway_url", lambda: URL)
    gateway = _Gateway(answers)
    monkeypatch.setattr(canary, "_urlopen_https", gateway)
    bus = runs._Bus(table)
    monkeypatch.setattr(canary, "events", bus)
    return canary, table, metrics, gateway, bus


def _details(bus):
    return [json.loads(entry["Detail"]) for entry in bus.entries]


# ── One per lane: the request, and that its reply is what makes the run OK ──

REQUESTS = {
    "chat/completions": {
        "model": "bedrock/qwen.qwen3-32b",
        "messages": [{"role": "user", "content": "canary"}],
        "max_tokens": 1,
        "store": False,
    },
    "responses": {
        "model": "bedrock/openai.gpt-oss-20b",
        "input": "canary",
        "max_output_tokens": 16,
        "store": False,
    },
    # No `store` here: the Messages lane has no such field.
    "messages": {
        "model": "bedrock/anthropic.claude-haiku-4-5",
        "anthropic_version": "bedrock-2023-05-31",
        "messages": [{"role": "user", "content": "canary"}],
        "max_tokens": 1,
    },
}


@pytest.mark.parametrize("lane", list(ALL_LANES))
def test_the_lane_is_called_with_the_canary_users_token_and_its_reply_is_ok(monkeypatch, lane):
    canary, table, metrics, gateway, bus = _load(monkeypatch, {lane: ALL_LANES[lane]})

    canary.handler({}, None)

    assert metrics == ["ServedCanaryOK"]
    [(called, body, headers, timeout)] = gateway.requests
    assert called == lane and body == REQUESTS[lane]
    assert headers["Authorization"] == f"Bearer {runs._access_token(runs.SUB)}"
    assert timeout == 30
    # Its own user, in the canaries' group, under a limit that admits it.
    assert canary.idp.users == {USERNAME: "example-password"}
    assert canary.idp.groups == {USERNAME: {"metering-canary"}}
    policy = table.items[runs.POLICY_KEY]
    assert policy["hard_limit_usd"] == policy["soft_limit_usd"] == {"N": "100"}
    assert policy["note"] == {"S": "metering served canary policy (managed by the canary Lambda)"}


def test_a_run_calls_all_three_lanes_and_reports_once(monkeypatch):
    canary, table, metrics, gateway, bus = _load(monkeypatch)

    canary.handler({}, None)
    canary.handler({}, None)

    assert gateway.lanes == list(ALL_LANES) * 2
    assert metrics == ["ServedCanaryOK", "ServedCanaryOK"]


def test_the_functions_own_lanes_without_the_setting_are_the_two_open_weight_ones(monkeypatch):
    """The stack always names the lanes (infra/test/served-canary.test.ts holds
    its default); this is the function's own, the same two."""
    canary, table, metrics, gateway, bus = _load(monkeypatch, lanes=None)

    canary.handler({}, None)

    assert [(lane, body["model"]) for lane, body, *_ in gateway.requests] == [
        ("chat/completions", "bedrock/qwen.qwen3-32b"),
        ("responses", "bedrock/openai.gpt-oss-20b"),
    ]
    assert metrics == ["ServedCanaryOK"]


# ── A lane that is not served ───────────────────────────────────────────────

REFUSALS = [
    # the gateway's group check, or the gateway role refused by Bedrock
    (403, {"error": {"code": "insufficient_scope", "message": "…"}}, "insufficient_scope"),
    (403, {"message": "User is not authorized to perform: bedrock-mantle:CreateInference"}, ""),
    # the interceptor's admission
    (429, {"error": {"code": "quota_exceeded", "message": "…"}}, "quota_exceeded"),
    (429, {"error": {"code": "rate_limit_exceeded", "message": "…"}}, "rate_limit_exceeded"),
    (503, {"error": {"code": "metering_unavailable", "message": "…"}}, "metering_unavailable"),
    (500, {"error": {"code": "internal_error", "message": "…"}}, "internal_error"),
    (502, b"<html>Bad Gateway</html>", ""),
    # a model the account cannot call: the OpenAI lanes' form and the Messages lane's
    (404, {"error": {"code": "not_found_error", "type": "invalid_request_error"}}, "not_found_error"),
    (404, {"type": "error", "error": {"type": "not_found_error", "message": "…"}}, "not_found_error"),
]


@pytest.mark.parametrize("lane", list(ALL_LANES))
@pytest.mark.parametrize("status, body, code", REFUSALS)
def test_a_refused_lane_is_a_failure_that_names_lane_status_and_code(monkeypatch, caplog, lane, status, body, code):
    canary, table, metrics, gateway, bus = _load(monkeypatch, answers={lane: (status, body)})

    with caplog.at_level(logging.ERROR):
        canary.handler({}, None)  # a verdict, not a failed run: Lambda does not try it again

    assert metrics == ["ServedCanaryFailure"]
    # The lanes after the refused one are still called, and only it is logged.
    assert gateway.lanes == list(ALL_LANES)
    [line] = [r.getMessage() for r in caplog.records]
    assert line.startswith(f"SERVED CANARY FAILED: lane={lane} status={status} code={code} body=")
    # No usage event for the refused lane: there is nothing to settle.
    assert [d["lane"] for d in _details(bus)] == [other for other in ALL_LANES if other != lane]


NOT_REPLIES = {
    "chat/completions": [{}, {"choices": []}, {"object": "chat.completion"}, {"choices": [{}], "error": {"code": "x"}}],
    "responses": [{}, {"object": "response", "status": "failed", "error": {"code": "server_error"}},
                  {"object": "response", "status": "completed", "error": {"code": "x"}}, {"status": "completed"}],
    "messages": [{}, {"type": "error", "error": {"type": "overloaded_error"}}, {"type": "message"}],
}


@pytest.mark.parametrize("lane, body", [(lane, body) for lane, bodies in NOT_REPLIES.items() for body in bodies])
def test_a_200_that_is_not_a_models_reply_is_a_failure(monkeypatch, lane, body):
    canary, table, metrics, gateway, bus = _load(monkeypatch, answers={lane: (200, body)})

    canary.handler({}, None)

    assert metrics == ["ServedCanaryFailure"]
    assert lane not in [d["lane"] for d in _details(bus)]


def test_a_reply_cut_at_the_output_limit_is_a_reply(monkeypatch):
    """The Responses lane answers `incomplete`, with no output, when the
    limit is reached before any text."""
    cut = {"id": "resp_cut", "object": "response", "status": "incomplete", "error": None, "output": []}
    canary, table, metrics, gateway, bus = _load(monkeypatch, answers={"responses": (200, cut)})

    canary.handler({}, None)

    assert metrics == ["ServedCanaryOK"]


@pytest.mark.parametrize("lane", list(ALL_LANES))
@pytest.mark.parametrize("status", [403, 429, 500])
def test_a_models_reply_under_another_status_is_a_failure_and_is_not_settled(monkeypatch, lane, status):
    """Both halves of the verdict: 200, and a reply."""
    canary, table, metrics, gateway, bus = _load(monkeypatch, answers={lane: (status, REPLIES[lane])})

    canary.handler({}, None)

    assert metrics == ["ServedCanaryFailure"]
    assert lane not in [d["lane"] for d in _details(bus)]


@pytest.mark.parametrize("answer", [[REPLIES["chat/completions"]], "ok", 7, None])
def test_an_answer_that_is_json_and_not_an_object_is_a_failure(monkeypatch, caplog, answer):
    canary, table, metrics, gateway, bus = _load(monkeypatch, answers={"chat/completions": (200, answer)})

    with caplog.at_level(logging.ERROR):
        canary.handler({}, None)

    assert metrics == ["ServedCanaryFailure"]
    [line] = [r.getMessage() for r in caplog.records]
    assert line == "SERVED CANARY FAILED: lane=chat/completions status=200 code= body={}"


def test_the_policy_is_set_before_the_first_lane_is_called(monkeypatch):
    canary, table, metrics, gateway, bus = _load(monkeypatch)
    seen = []
    urlopen = canary._urlopen_https
    monkeypatch.setattr(
        canary, "_urlopen_https", lambda request, timeout: (seen.append(list(table.updated_keys)), urlopen(request, timeout))[1]
    )

    canary.handler({}, None)

    assert seen == [[runs.POLICY_KEY]] * 3


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("connection refused"),
        TimeoutError("timed out"),
        http.client.IncompleteRead(b"{"),
        http.client.BadStatusLine("x"),
        ValueError("refusing URL that is not https://<host>"),
    ],
)
def test_a_lane_that_does_not_answer_is_a_failure_and_the_others_are_still_called(monkeypatch, caplog, error):
    canary, table, metrics, gateway, bus = _load(monkeypatch, answers={"chat/completions": error})

    with caplog.at_level(logging.ERROR):
        canary.handler({}, None)

    assert metrics == ["ServedCanaryFailure"]
    assert gateway.lanes == list(ALL_LANES)
    [line] = [r.getMessage() for r in caplog.records]
    assert line == f"SERVED CANARY FAILED: lane=chat/completions status=none code={type(error).__name__} body={{}}"


def test_the_log_holds_no_token_and_no_more_of_the_body_than_the_block_canary_logs(monkeypatch, caplog):
    token = runs._access_token(runs.SUB)
    echo = {"error": {"code": "internal_error", "authorization": f"Bearer {token}", "message": "x" * 2000}}
    canary, table, metrics, gateway, bus = _load(monkeypatch, answers={"messages": (500, echo)})

    with caplog.at_level(logging.DEBUG):
        canary.handler({}, None)

    lines = [r.getMessage() for r in caplog.records]
    assert all(token not in line for line in lines)
    [failed] = [line for line in lines if "FAILED" in line]
    assert len(failed.split(" body=", 1)[1]) == 300
    assert "Bearer [token]" in failed


# ── The books ───────────────────────────────────────────────────────────────

def test_each_served_call_sends_its_usage_event_at_the_replys_own_counts(monkeypatch):
    canary, table, metrics, gateway, bus = _load(monkeypatch)

    canary.handler({}, None)

    assert [e["EventBusName"] for e in bus.entries] == ["b"] * 3
    assert {(e["Source"], e["DetailType"]) for e in bus.entries} == {("openwebui.metering", "usage")}
    details = _details(bus)
    assert all(isinstance(d.pop("ts"), int) for d in details)
    common = {"sub": runs.SUB, "groups": ["canary"], "source": "CANARY"}
    assert details == [
        {**common, "lane": "chat/completions", "model": "qwen.qwen3-32b", "response_id": "chatcmpl-example",
         "input_tokens": 14, "output_tokens": 1},
        {**common, "lane": "responses", "model": "openai.gpt-oss-20b", "response_id": "resp_example",
         "input_tokens": 69, "output_tokens": 16},
        {**common, "lane": "messages", "model": "anthropic.claude-haiku-4-5", "response_id": "msg_bdrk_example",
         "input_tokens": 9, "output_tokens": 1},
    ]
    # The canary writes its policy and nothing else: the counter is the pipeline's.
    assert table.updated_keys == [runs.POLICY_KEY]


def test_a_reply_without_usage_or_id_is_settled_at_zero_under_a_key_of_its_own(monkeypatch):
    bare = {"object": "response", "status": "incomplete", "output": []}
    canary, table, metrics, gateway, bus = _load(
        monkeypatch, {"responses": "openai.gpt-oss-20b"}, answers={"responses": (200, bare)}
    )

    canary.handler({}, None)
    canary.handler({}, None)

    first, second = _details(bus)
    assert (first["input_tokens"], first["output_tokens"]) == (0, 0)
    assert first["response_id"].startswith("canary-") and first["response_id"] != second["response_id"]


def test_a_usage_event_that_cannot_be_sent_does_not_change_the_verdict(monkeypatch, caplog):
    canary, table, metrics, gateway, bus = _load(monkeypatch)

    def refused(Entries):
        raise RuntimeError("bus refused: secret detail")

    monkeypatch.setattr(bus, "put_events", refused)
    with caplog.at_level(logging.WARNING):
        canary.handler({}, None)

    assert metrics == ["ServedCanaryOK"]
    assert gateway.lanes == list(ALL_LANES)
    assert [r.getMessage() for r in caplog.records] == [
        f"served canary: usage event for lane={lane} not sent (RuntimeError); the sweeper refunds its estimate"
        for lane in ALL_LANES
    ]


def test_a_usage_event_the_bus_refuses_is_logged_and_does_not_change_the_verdict(monkeypatch, caplog):
    """EventBridge answers an entry it refused with a count; it raises nothing."""
    canary, table, metrics, gateway, bus = _load(monkeypatch, {"messages": ALL_LANES["messages"]})
    monkeypatch.setattr(
        bus, "put_events", lambda Entries: {"FailedEntryCount": 1, "Entries": [{"ErrorCode": "ThrottlingException"}]}
    )

    with caplog.at_level(logging.WARNING):
        canary.handler({}, None)

    assert metrics == ["ServedCanaryOK"]
    assert [r.getMessage() for r in caplog.records] == [
        "served canary: usage event for lane=messages not sent (FailedEntry); the sweeper refunds its estimate"
    ]


@pytest.mark.parametrize("count", [-3, True, "14", 2.5, None])
def test_a_token_count_that_is_not_a_count_is_sent_as_zero(monkeypatch, count):
    reply = {**REPLIES["messages"], "id": 7, "usage": {"input_tokens": count, "output_tokens": 1}}
    canary, table, metrics, gateway, bus = _load(
        monkeypatch, {"messages": ALL_LANES["messages"]}, answers={"messages": (200, reply)}
    )

    canary.handler({}, None)

    [detail] = _details(bus)
    assert (detail["input_tokens"], detail["output_tokens"]) == (0, 1)
    assert detail["response_id"].startswith("canary-")  # an id that is not text is not a key


# ── Its settings, and a run that cannot reach a verdict ─────────────────────

@pytest.mark.parametrize(
    "lanes", ["", "not json", "[]", "{}", '{"embeddings": "m"}', '{"responses": ""}', '{"responses": 3}']
)
def test_lanes_that_are_not_lanes_fail_the_run_before_any_call(monkeypatch, lanes):
    canary, table, metrics, gateway, bus = _load(monkeypatch, lanes)

    with pytest.raises(ValueError, match="SERVED_LANES must be a JSON object"):
        canary.handler({}, None)

    assert metrics == ["ServedCanaryFailure"]
    assert gateway.requests == [] and runs.POLICY_KEY not in table.items


def test_a_run_that_cannot_sign_in_reports_failure_and_fails(monkeypatch):
    canary, table, metrics, gateway, bus = _load(monkeypatch)

    def refused(**kwargs):
        raise RuntimeError("sign-in refused")

    monkeypatch.setattr(canary.idp, "admin_initiate_auth", refused)

    with pytest.raises(RuntimeError, match="sign-in refused"):
        canary.handler({}, None)
    assert metrics == ["ServedCanaryFailure"] and gateway.requests == []


def test_a_mode_that_is_not_one_of_the_three_fails_before_it_makes_a_user(monkeypatch):
    canary, table, metrics = runs._load(monkeypatch, "other")

    with pytest.raises(KeyError):
        canary.handler({}, None)

    assert metrics == ["OtherCanaryFailure"] and canary.idp.users == {}
