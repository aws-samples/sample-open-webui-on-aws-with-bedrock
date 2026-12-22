# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Model refresher tests (gateway/refresher): what a probe's answer decides,
that an undecided model keeps its state, and the diff, the collapse guard and
the apply of the scheduled run in both modes: the models filter's variable
(base sample) and the row of the metering table (metering module), where the
run touches no function, version or alias. Offline: the HTTP calls and the
Lambda, DynamoDB, AgentCore and SNS clients are doubles."""

import importlib.util
import json
import pathlib
import sys
import types

import pytest
import requests

REFRESHER = pathlib.Path(__file__).resolve().parents[2] / "gateway" / "refresher"
REGION = "eu-central-1"
CC, RS, MS = "chat_completions", "responses", "messages"
GATE = "Berm is not enabled for this account"
REFUSED = (400, "The model does not support the '/v1/responses' API")


def _load(name, filename):
    return _load_path(name, REFRESHER / filename)


def _load_path(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def core():
    return _load("model_refresher_probe_core", "probe_core.py")


def probes(cc=(REFUSED, REFUSED), rs=(REFUSED, REFUSED), ms=(REFUSED,)):
    return {CC: list(cc), RS: list(rs), MS: list(ms)}


# ── probe_core: one probe's answer ───────────────────────────────────────────

@pytest.mark.parametrize("status, expected", [
    (200, "yes"),
    ("timeout", "unknown"),
    ("unreached", "unknown"),
    (408, "unknown"),
    (429, "unknown"),
    (500, "unknown"),
    (502, "unknown"),
    (503, "unknown"),
    (599, "unknown"),
    (400, "no"),
    (401, "no"),
    (403, "no"),
    (404, "no"),
    (409, "no"),
    (499, "no"),
    ("anything else", "no"),
    (600, "no"),
    (201, "no"),
])
def test_only_a_timeout_a_429_or_a_5xx_is_unknown(core, status, expected):
    assert core.answer(status) == expected


# ── probe_core: one model's verdict per lane ─────────────────────────────────

def test_a_200_on_either_path_puts_the_model_in_the_lane(core):
    verdicts = core.classify(probes(cc=(REFUSED, (200, "")), rs=((200, ""), REFUSED)))
    assert verdicts == {CC: "yes", RS: "yes", MS: "no"}


def test_a_lane_every_path_refused_is_no(core):
    assert core.classify(probes()) == {CC: "no", RS: "no", MS: "no"}


@pytest.mark.parametrize("status", ["timeout", "unreached", 408, 429, 500, 503])
def test_a_lane_with_no_200_and_one_unanswered_path_is_unknown(core, status):
    verdicts = core.classify(probes(rs=(REFUSED, (status, ""))))
    assert verdicts == {CC: "no", RS: "unknown", MS: "no"}


def test_a_timeout_alone_is_not_support(core):
    # Before: a timeout read as "the model accepted" and the lane was supported.
    verdicts = core.classify(probes(cc=(("timeout", ""), ("timeout", ""))))
    assert verdicts[CC] == "unknown"


def test_a_200_beside_a_timeout_is_still_yes(core):
    verdicts = core.classify(probes(cc=((200, ""), ("timeout", "")), ms=(("timeout", ""),)))
    assert verdicts == {CC: "yes", RS: "no", MS: "unknown"}


@pytest.mark.parametrize("status", ["unreached", 408, 429, 500, 503])
def test_a_200_is_held_while_an_unanswered_probe_could_hide_the_gate(core, status):
    # The gate shows on some paths only (fact 2). The path that answered 429 or
    # 5xx, or was never reached, might have reported it, so the 200 on the
    # other lane decides nothing.
    verdicts = core.classify(probes(cc=((200, ""), REFUSED), ms=((status, ""),)))
    assert verdicts == {CC: "unknown", RS: "no", MS: "unknown"}


def test_the_gate_on_any_path_is_no_for_every_lane(core):
    verdicts = core.classify(probes(cc=((401, GATE), (200, "")), rs=((200, ""), (200, ""))))
    assert verdicts == {CC: "no", RS: "no", MS: "no"}


def test_the_gate_decides_even_when_other_probes_got_no_answer(core):
    verdicts = core.classify(probes(cc=((401, GATE), ("timeout", "")), ms=((503, ""),)))
    assert verdicts == {CC: "no", RS: "no", MS: "no"}


def test_the_gate_text_of_an_unanswered_probe_is_not_read(core):
    # A 5xx body is not the service's verdict on the account.
    verdicts = core.classify(probes(cc=((200, ""), (503, GATE))))
    assert verdicts[CC] == "unknown"


# ── probe_core: the signed request ───────────────────────────────────────────

class Creds:
    access_key = "testing"
    secret_key = "testing"
    token = None


class Response:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code))


def test_signed_returns_the_status_and_the_error_message(core, monkeypatch):
    seen = {}

    def request(method, url, data=None, headers=None, timeout=None):
        seen.update(method=method, url=url, body=json.loads(data), headers=headers, timeout=timeout)
        return Response(401, {"error": {"message": GATE}})

    monkeypatch.setattr(core.requests, "request", request)
    signed = core._signer(REGION, Creds())
    assert signed("POST", "/v1/responses", {"model": "m"}) == (401, GATE)
    assert seen["url"] == f"https://bedrock-mantle.{REGION}.api.aws/v1/responses"
    assert seen["body"] == {"model": "m"}
    assert seen["timeout"] == 45
    assert "Authorization" in seen["headers"]


@pytest.mark.parametrize("exc, status", [
    (requests.exceptions.ReadTimeout, "timeout"),
    (requests.exceptions.Timeout, "timeout"),
    # No connection: the request never reached the service, gate included.
    (requests.exceptions.ConnectTimeout, "unreached"),
])
def test_signed_returns_a_timeout_as_no_answer_not_as_support(core, monkeypatch, exc, status):
    def request(*args, **kwargs):
        raise exc("slow")

    monkeypatch.setattr(core.requests, "request", request)
    assert core._signer(REGION, Creds())("POST", "/v1/responses", {}) == (status, "")
    assert core.answer(status) == "unknown"


def test_signed_lets_any_other_failure_end_the_run(core, monkeypatch):
    # As before: the run fails, PROBE FAILED is sent and nothing is applied.
    def request(*args, **kwargs):
        raise requests.exceptions.ConnectionError("reset")

    monkeypatch.setattr(core.requests, "request", request)
    with pytest.raises(requests.exceptions.ConnectionError):
        core._signer(REGION, Creds())("POST", "/v1/responses", {})


@pytest.mark.parametrize("body", [None, [], {"error": "text"}, {"error": {"message": {"a": 1}}}])
def test_signed_reads_a_body_with_no_error_message_as_empty(core, monkeypatch, body):
    monkeypatch.setattr(core.requests, "request", lambda *a, **k: Response(502, body))
    assert core._signer(REGION, Creds())("POST", "/v1/responses", {}) == (502, "")


def test_fetch_catalog_keeps_available_models_and_raises_on_an_error(core, monkeypatch):
    listing = {"data": [{"id": "a"}, {"id": "b", "status": "available"}, {"id": "c", "status": "deprecated"}]}
    monkeypatch.setattr(core.requests, "get", lambda url, headers=None, timeout=None: Response(200, listing))
    assert core.fetch_catalog(REGION, Creds()) == ["a", "b"]
    monkeypatch.setattr(core.requests, "get", lambda url, headers=None, timeout=None: Response(503, {}))
    with pytest.raises(requests.exceptions.HTTPError):
        core.fetch_catalog(REGION, Creds())


# ── probe_core: the whole matrix ─────────────────────────────────────────────

def http(core, monkeypatch, table, catalog=None):
    """Serve probes from table[(model, path)]: a (status, message) pair or the
    word "timeout" or "unreached". A pair the table lacks is a 400 refusal. Returns the calls."""
    calls = []
    ids = catalog if catalog is not None else sorted({model for model, _ in table})

    def get(url, headers=None, timeout=None):
        return Response(200, {"data": [{"id": mid} for mid in ids]})

    def request(method, url, data=None, headers=None, timeout=None):
        path = url.split(".api.aws", 1)[1]
        model = json.loads(data)["model"]
        calls.append((model, path))
        reply = table.get((model, path), REFUSED)
        if reply == "timeout":
            raise requests.exceptions.ReadTimeout("slow")
        if reply == "unreached":
            raise requests.exceptions.ConnectTimeout("no route")
        return Response(reply[0], {"error": {"message": reply[1]}})

    monkeypatch.setattr(core.requests, "get", get)
    monkeypatch.setattr(core.requests, "request", request)
    return calls


def test_probe_matrix_lists_what_answered_and_names_what_did_not(core, monkeypatch):
    calls = http(core, monkeypatch, {
        ("open", "/v1/chat/completions"): (200, ""),
        ("open", "/v1/responses"): (200, ""),
        ("branded", "/openai/v1/chat/completions"): (200, ""),
        ("branded", "/openai/v1/responses"): (200, ""),
        ("claude", "/anthropic/v1/messages"): (200, ""),
        ("gated", "/v1/chat/completions"): (401, GATE),
        ("gated", "/openai/v1/chat/completions"): (200, ""),
        ("slow", "/v1/chat/completions"): "timeout",
        ("slow", "/openai/v1/chat/completions"): "timeout",
        ("throttled", "/v1/chat/completions"): (200, ""),
        ("throttled", "/anthropic/v1/messages"): (429, "Too many requests"),
        ("broken", "/v1/responses"): (503, "Service unavailable"),
    })
    lines = []
    matrix = core.probe_matrix(REGION, creds=Creds(), max_workers=2, log=lines.append)
    assert lines == [f"probing 7 models across 2+2+1 paths on bedrock-mantle.{REGION}"]
    assert matrix == {
        "region": REGION,
        CC: ["branded", "open"],
        RS: ["branded", "open"],
        MS: ["claude"],
        "unknown": {CC: ["slow", "throttled"], RS: ["broken"], MS: ["throttled"]},
    }
    # Every model on every path, a success or the gate ending nothing early.
    assert len(calls) == 7 * 5
    assert {path for model, path in calls if model == "gated"} == set(
        core.CHAT_PATHS + core.RESP_PATHS + core.MSG_PATHS)


def test_the_probes_of_the_two_openai_lanes_say_store_false(core, monkeypatch):
    """Without the field Amazon Bedrock keeps each answered Responses probe for
    30 days in the account that ran it. The Messages lane has no such field."""
    bodies = {}

    def request(method, url, data=None, headers=None, timeout=None):
        bodies[url.split(".api.aws", 1)[1]] = json.loads(data)
        return Response(200, {})

    monkeypatch.setattr(core.requests, "get", lambda url, headers=None, timeout=None: Response(
        200, {"data": [{"id": "m"}]}))
    monkeypatch.setattr(core.requests, "request", request)

    core.probe_matrix(REGION, creds=Creds(), max_workers=1)

    hi = [{"role": "user", "content": "hi"}]
    limit = core.PROBE_MAX_TOKENS
    chat = {"model": "m", "messages": hi, "max_tokens": limit, "store": False}
    responses = {"model": "m", "input": hi, "max_output_tokens": limit, "store": False}
    assert bodies == {
        "/v1/chat/completions": chat,
        "/openai/v1/chat/completions": chat,
        "/v1/responses": responses,
        "/openai/v1/responses": responses,
        "/anthropic/v1/messages": {
            "model": "m", "anthropic_version": core.ANTHROPIC_BEDROCK_VERSION, "max_tokens": limit,
            "messages": hi},
    }


def test_probe_matrix_fails_when_the_catalog_does(core, monkeypatch):
    monkeypatch.setattr(core.requests, "get", lambda url, headers=None, timeout=None: Response(500, {}))
    with pytest.raises(requests.exceptions.HTTPError):
        core.probe_matrix(REGION, creds=Creds())


# ── probe_core: an undecided model keeps its state ───────────────────────────

def matrix_of(cc=(), rs=(), ms=(), unknown=None):
    return {"region": REGION, CC: sorted(cc), RS: sorted(rs), MS: sorted(ms),
            "unknown": {CC: [], RS: [], MS: [], **(unknown or {})}}


def test_settle_keeps_an_undecided_model_in_if_in_and_out_if_out(core):
    caps, kept = core.settle(
        matrix_of(cc=["a"], unknown={CC: ["was-in", "was-out"], MS: ["claude"]}),
        {CC: ["a", "was-in", "gone"], RS: [], MS: ["claude"]})
    assert caps == {CC: ["a", "was-in"], RS: [], MS: ["claude"]}
    assert kept == {CC: {"in": ["was-in"], "out": ["was-out"]}, MS: {"in": ["claude"], "out": []}}


def test_settle_with_no_previous_state_leaves_every_undecided_model_out(core):
    for previous in ({}, None, {CC: None}):
        caps, kept = core.settle(matrix_of(cc=["a"], unknown={CC: ["u"]}), previous)
        assert caps == {CC: ["a"], RS: [], MS: []}
        assert kept == {CC: {"in": [], "out": ["u"]}}


def test_settle_does_not_bring_back_a_model_the_probe_refused(core):
    caps, kept = core.settle(matrix_of(cc=["a"]), {CC: ["a", "refused"], RS: ["refused"]})
    assert caps == {CC: ["a"], RS: [], MS: []}
    assert kept == {}


def test_settle_reads_a_matrix_with_no_unknown_key(core):
    matrix = {"region": REGION, CC: ["a"], RS: [], MS: []}
    assert core.settle(matrix, {CC: ["b"]}) == ({CC: ["a"], RS: [], MS: []}, {})


def test_kept_text_names_each_model_by_lane_and_state(core):
    text = core.kept_text({MS: {"in": ["claude"], "out": []}, CC: {"in": ["x", "y"], "out": ["z"]}})
    assert text == "[chat_completions] kept in: x, y; kept out: z\n[messages] kept in: claude"
    assert core.kept_text({}) == ""


# ── scripts/probe-model-capabilities.py: the snapshot is the previous state ──

@pytest.fixture
def cli(monkeypatch):
    # The script puts gateway/refresher on sys.path and imports probe_core by
    # bare name; both are undone after the test.
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "probe_core", raising=False)
    monkeypatch.setitem(sys.modules, "probe_core", _load("probe_core", "probe_core.py"))
    return _load_path("probe_model_capabilities_cli",
                      REFRESHER.parents[1] / "scripts" / "probe-model-capabilities.py")


def test_the_cli_takes_its_previous_state_from_a_snapshot_of_the_same_region(cli, tmp_path):
    path = tmp_path / "caps.json"
    assert cli.previous_snapshot(str(path), REGION) == {}
    path.write_text(json.dumps({"_comment": "c", "region": REGION, CC: ["a"], RS: [], MS: "bad"}))
    assert cli.previous_snapshot(str(path), REGION) == {CC: ["a"], RS: []}
    assert cli.previous_snapshot(str(path), "us-east-1") == {}
    path.write_text("not json")
    assert cli.previous_snapshot(str(path), REGION) == {}
    path.write_text("[]")
    assert cli.previous_snapshot(str(path), REGION) == {}


class FakeSession:
    def __init__(self, profile_name=None, region_name=None):
        pass

    def get_credentials(self):
        return types.SimpleNamespace(get_frozen_credentials=Creds)

    def client(self, name, region_name=None):
        return types.SimpleNamespace(get_caller_identity=lambda: {
            "Account": "111111111111", "Arn": "arn:aws:iam::111111111111:role/probe"})


def test_the_cli_writes_the_lanes_with_undecided_models_as_the_file_had_them(cli, monkeypatch, tmp_path, capsys):
    out = tmp_path / "caps.json"
    out.write_text(json.dumps({"_comment": "old", "region": REGION, CC: ["a", "was-in", "refused"], RS: [], MS: []}))
    monkeypatch.setattr(cli.boto3, "Session", FakeSession)
    monkeypatch.setattr(cli, "probe_matrix", lambda region, creds=None, log=None: matrix_of(
        cc=["a", "new"], unknown={CC: ["was-in", "was-out"]}))
    monkeypatch.setattr(sys, "argv", ["probe", "--region", REGION, "--out", str(out), "--yes"])
    cli.main()
    assert json.loads(out.read_text()) == {
        "_comment": cli.CAPS_COMMENT, "region": REGION,
        CC: ["a", "new", "was-in"], RS: [], MS: [],
    }
    err = capsys.readouterr().err
    assert "no answer from these probes (timeout, 429 or 5xx)" in err
    assert "[chat_completions] kept in: was-in; kept out: was-out" in err
    assert "chat_completions: 3" in err


def test_the_cli_names_nobody_when_every_probe_answered(cli, monkeypatch, tmp_path, capsys):
    out = tmp_path / "new.json"
    monkeypatch.setattr(cli.boto3, "Session", FakeSession)
    monkeypatch.setattr(cli, "probe_matrix", lambda region, creds=None, log=None: matrix_of(ms=["claude"]))
    monkeypatch.setattr(sys, "argv", ["probe", "--region", REGION, "--out", str(out), "--yes"])
    cli.main()
    assert json.loads(out.read_text())[MS] == ["claude"]
    assert "no answer" not in capsys.readouterr().err


# ── index.py: the scheduled run ──────────────────────────────────────────────

FUNCTION = "interceptor-fn"


class FakeLambda:
    """The models filter's configuration. Any call but the two the run makes
    is an AttributeError: it publishes no version and moves no alias."""

    def __init__(self, env):
        self.latest_env = dict(env)
        self.calls = []
        self.fail = {}

    def _call(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if name in self.fail:
            raise self.fail[name]

    def get_function_configuration(self, **kwargs):
        self._call("get_function_configuration", **kwargs)
        return {"Environment": {"Variables": dict(self.latest_env)}}

    def update_function_configuration(self, **kwargs):
        self._call("update_function_configuration", **kwargs)
        self.latest_env = dict(kwargs["Environment"]["Variables"])

    def names(self):
        return [name for name, _ in self.calls]


class FakeGateway:
    def __init__(self, targets=None):
        self.targets = [{"name": "bedrock", "targetId": "T1"}] if targets is None else targets
        self.updates = []
        self.fail = None
        self.fail_list = None
        self.page_size = 50
        self.lists = []
        self.repeat_token = None

    def list_gateway_targets(self, **kwargs):
        self.lists.append(kwargs)
        # A listing that does not end fails here, not by filling the memory.
        assert len(self.lists) <= 20, "list_gateway_targets called without end"
        if self.fail_list:
            raise self.fail_list
        if self.repeat_token:
            return {"items": [], "nextToken": self.repeat_token}
        start = int(kwargs.get("nextToken") or 0)
        page = {"items": list(self.targets[start:start + self.page_size])}
        if start + self.page_size < len(self.targets):
            page["nextToken"] = str(start + self.page_size)
        return page

    def update_gateway_target(self, **kwargs):
        if self.fail:
            raise self.fail
        self.updates.append(kwargs)


class FakeSNS:
    def __init__(self):
        self.published = []
        self.fail = None

    def publish(self, **kwargs):
        if self.fail:
            raise self.fail
        self.published.append(kwargs)


def _env(monkeypatch, ratio, topic):
    monkeypatch.setenv("GATEWAY_ID", "gw-1")
    monkeypatch.setenv("MANTLE_REGION", REGION)
    monkeypatch.setenv("SNS_TOPIC_ARN", topic)
    monkeypatch.delenv("INTERCEPTOR_ALIAS", raising=False)
    if ratio is None:
        monkeypatch.delenv("COLLAPSE_MIN_RATIO", raising=False)
    else:
        monkeypatch.setenv("COLLAPSE_MIN_RATIO", ratio)
    # index.py imports its sibling by bare name, as the Lambda package does.
    monkeypatch.setitem(sys.modules, "probe_core", _load("probe_core", "probe_core.py"))


class Run:
    """index.py loaded with doubles in the base sample's mode, and one probe
    result to hand it."""

    def __init__(self, monkeypatch, served, ratio=None, topic="arn:topic"):
        monkeypatch.setenv("INTERCEPTOR_FUNCTION_NAME", FUNCTION)
        monkeypatch.delenv("CAPS_TABLE", raising=False)
        _env(monkeypatch, ratio, topic)
        self.mod = _load("model_refresher_index", "index.py")
        variables = {"OTHER": "kept"}
        if served is not None:
            variables["MODEL_CAPS"] = json.dumps(served)
        self.lam = FakeLambda(variables)
        self.gateway = FakeGateway()
        self.sns = FakeSNS()
        assert self.mod._ddb is None
        self.mod._lambda = self.lam
        self.mod._agc = self.gateway
        if topic:
            self.mod._sns = self.sns
        self.probe_calls = []

    def handle(self, matrix):
        def probe_matrix(region, log=None):
            self.probe_calls.append(region)
            if isinstance(matrix, Exception):
                raise matrix
            return matrix
        self.mod.probe_matrix = probe_matrix
        return self.mod.handler({}, types.SimpleNamespace())

    def written(self):
        """MODEL_CAPS of each update of the function, in order."""
        return [json.loads(kwargs["Environment"]["Variables"]["MODEL_CAPS"])
                for name, kwargs in self.lam.calls if name == "update_function_configuration"]


SERVED = {CC: ["a", "b", "c", "d"], RS: ["a", "b"], MS: ["claude"]}


def test_diff_names_what_each_lane_gains_and_loses(monkeypatch):
    mod = Run(monkeypatch, SERVED).mod
    new = {CC: ["a", "b", "c", "new"], RS: ["a", "b"], MS: ["claude", "claude-2"]}
    assert mod._diff(SERVED, new) == (
        "[chat_completions] 4->4: +new; -d\n"
        "[messages] 1->2: +claude-2")
    assert mod._diff(SERVED, dict(SERVED)) == ""
    assert mod._diff({}, {CC: ["a"]}) == "[chat_completions] 0->1: +a"
    # Order within a lane is not a change.
    assert mod._diff({CC: ["a", "b"]}, {CC: ["b", "a"]}) == ""


def test_guard_trips_below_half_of_a_populated_lane_only(monkeypatch):
    mod = Run(monkeypatch, SERVED).mod
    assert mod._collapse_tripped({CC: ["a", "b", "c", "d"]}, {CC: ["a", "b"]}) == (False, "")
    tripped, why = mod._collapse_tripped({CC: ["a", "b", "c", "d"]}, {CC: ["a"]})
    assert tripped and why == "[chat_completions] 4->1 (< 50% of previous)"
    # A lane that was empty cannot collapse; a lane emptied from one model does.
    assert mod._collapse_tripped({}, {CC: []}) == (False, "")
    assert mod._collapse_tripped({MS: ["claude"]}, {})[0] is True


def test_guard_ratio_comes_from_the_environment(monkeypatch):
    mod = Run(monkeypatch, SERVED, ratio="0.8").mod
    assert mod._collapse_tripped({CC: ["a", "b", "c", "d"]}, {CC: ["a", "b", "c"]})[0] is True
    assert mod._collapse_tripped({CC: ["a", "b", "c", "d", "e"]}, {CC: ["a", "b", "c", "d"]})[0] is False


def test_no_change_writes_nothing_and_refreshes_the_target(monkeypatch):
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "region": REGION, "unknown": {}, "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.lam.names() == ["get_function_configuration"]
    assert len(run.gateway.updates) == 1
    assert run.sns.published == []
    assert run.probe_calls == [REGION]


def test_a_change_is_written_to_latest_with_the_other_variables_kept(monkeypatch):
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(cc=["a", "b", "c", "new"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is True and out["diff"] == "[chat_completions] 4->4: +new; -d"
    assert out["caps"] == {CC: 4, RS: 2, MS: 1} and out["unknown"] == {}
    assert run.lam.latest_env == {
        "OTHER": "kept",
        "MODEL_CAPS": json.dumps({CC: ["a", "b", "c", "new"], RS: ["a", "b"], MS: ["claude"]}),
    }
    assert run.lam.names() == ["get_function_configuration", "update_function_configuration"]
    assert run.gateway.updates == [{
        "gatewayIdentifier": "gw-1", "targetId": "T1", "name": "bedrock",
        "targetConfiguration": {"inference": {"connector": {"source": {"connectorId": "bedrock-mantle"}}}},
        "credentialProviderConfigurations": [{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
    }]
    [note] = run.sns.published
    assert note["TopicArn"] == "arn:topic"
    assert note["Subject"] == "model-refresher: model list updated"
    assert note["Message"] == f"Region {REGION}.\n\n[chat_completions] 4->4: +new; -d"


@pytest.mark.parametrize("reply", ["timeout", "unreached", (408, ""), (429, "Too many requests"),
                                   (500, "Internal error"), (503, "Service unavailable")])
def test_an_undecided_model_keeps_its_state_and_the_run_names_it(monkeypatch, capsys, reply):
    # The real probe over stubbed HTTP. "c" was in and "x" was out, and their
    # chat probes got no answer; "d" was in and is refused.
    run = Run(monkeypatch, SERVED)
    core = sys.modules["probe_core"]
    table = {(m, "/v1/chat/completions"): (200, "") for m in ("a", "b")}
    table.update({(m, "/v1/responses"): (200, "") for m in ("a", "b")})
    table[("claude", "/anthropic/v1/messages")] = (200, "")
    for model in ("c", "x"):
        table[(model, "/v1/chat/completions")] = reply
        table[(model, "/openai/v1/chat/completions")] = reply
    http(core, monkeypatch, table, catalog=["a", "b", "c", "claude", "d", "x"])
    out = run.handle(core.probe_matrix(REGION, creds=Creds()))
    assert run.written() == [{CC: ["a", "b", "c"], RS: ["a", "b"], MS: ["claude"]}]
    assert out["diff"] == "[chat_completions] 4->3: -d"
    assert out["unknown"] == {CC: {"in": ["c"], "out": ["x"]}}
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: model list updated"
    assert note["Message"].endswith(
        "No answer from these probes (timeout, 429 or 5xx); each model keeps the state it had:\n"
        "[chat_completions] kept in: c; kept out: x")
    assert ("model-refresher: undecided probes, state kept: "
            "[chat_completions] kept in: c; kept out: x\n") in capsys.readouterr().out


def test_a_run_of_unanswered_probes_changes_nothing_and_says_so(monkeypatch):
    # Before: every model read "not supported" and only the guard held the list.
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(unknown={CC: SERVED[CC] + ["x"], RS: SERVED[RS], MS: SERVED[MS]}))
    assert out["changed"] is False and "guard_tripped" not in out
    assert out["unknown"] == {
        CC: {"in": ["a", "b", "c", "d"], "out": ["x"]},
        RS: {"in": ["a", "b"], "out": []},
        MS: {"in": ["claude"], "out": []},
    }
    assert out["caps"] == {CC: 4, RS: 2, MS: 1}
    assert run.written() == []
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: no change; some probes got no answer"
    assert "[chat_completions] kept in: a, b, c, d; kept out: x" in note["Message"]
    assert "[messages] kept in: claude" in note["Message"]


def test_one_unanswered_probe_no_longer_takes_a_model_out_of_its_lane(monkeypatch):
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], unknown={MS: ["claude"]}))
    assert out["changed"] is False
    assert run.written() == []


def test_guard_holds_the_list_and_names_the_undecided(monkeypatch):
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(cc=["a"], rs=SERVED[RS], ms=SERVED[MS], unknown={RS: ["x"]}))
    assert out == {"changed": False, "guard_tripped": True,
                   "reason": "[chat_completions] 4->1 (< 50% of previous)",
                   "unknown": {RS: {"in": [], "out": ["x"]}}}
    assert run.written() == [] and run.gateway.updates == []
    [note] = run.sns.published
    assert "COLLAPSE GUARD TRIPPED" in note["Subject"]
    assert "[chat_completions] 4->1: -b, -c, -d" in note["Message"]
    assert "[responses] kept out: x" in note["Message"]


def test_guard_counts_an_undecided_model_as_still_in(monkeypatch):
    # 4 -> 1 answered would trip; two more that were in and got no answer make it 3.
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(cc=["a"], rs=SERVED[RS], ms=SERVED[MS], unknown={CC: ["b", "c"]}))
    assert out["changed"] is True
    assert run.written() == [{CC: ["a", "b", "c"], RS: ["a", "b"], MS: ["claude"]}]


def test_a_failed_probe_run_applies_nothing_and_raises(monkeypatch):
    run = Run(monkeypatch, SERVED)
    with pytest.raises(RuntimeError):
        run.handle(RuntimeError("catalog 503"))
    assert run.lam.calls == [] and run.gateway.updates == []
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: PROBE FAILED"
    assert "catalog 503" in note["Message"]


def test_a_failed_target_refresh_is_reported_and_the_list_still_applies(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.fail = RuntimeError("throttled")
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS], unknown={RS: ["x"]}))
    assert out == {"changed": True, "resnapshot_failed": True,
                   "diff": "[chat_completions] 4->3: -d", "unknown": {RS: {"in": [], "out": ["x"]}}}
    assert run.written() == [{CC: ["a", "b", "c"], RS: ["a", "b"], MS: ["claude"]}]
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: connector re-snapshot FAILED"
    assert "throttled" in note["Message"] and "[responses] kept out: x" in note["Message"]


UNCHANGED_SUBJECT = "model-refresher: connector re-snapshot FAILED; the list is unchanged"
NOT_FOUND = "connector target 'bedrock' not found on gateway gw-1"


def _fail_refresh(run):
    run.gateway.fail = RuntimeError("throttled")
    return "throttled"


def _lose_target(run):
    run.gateway.targets = [{"name": "other", "targetId": "T9"}]
    return NOT_FOUND


FAILURES = pytest.mark.parametrize("fail", [_fail_refresh, _lose_target], ids=["call failed", "target not found"])


def _assert_unchanged_failure_note(run, error):
    """One notification, which says what failed, that nothing changed and
    what to check."""
    [note] = run.sns.published
    assert note["Subject"] == UNCHANGED_SUBJECT and len(note["Subject"]) <= 100
    assert f"Error: {error}" in note["Message"]
    assert "unchanged" in note["Message"]
    assert "What to check: that gateway gw-1 has a target named 'bedrock'" in note["Message"]
    assert "bedrock-agentcore:ListGatewayTargets and UpdateGatewayTarget" in note["Message"]
    return note


@FAILURES
def test_a_failed_target_refresh_with_no_change_is_not_fatal_and_notifies_once(monkeypatch, fail):
    # Before: only logged, so a re-snapshot that failed on every run was seen by nobody.
    run = Run(monkeypatch, SERVED)
    error = fail(run)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "resnapshot_failed": True, "region": REGION, "unknown": {},
                   "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.written() == [] and run.gateway.updates == []
    note = _assert_unchanged_failure_note(run, error)
    assert "MODEL_CAPS unchanged." in note["Message"] and "No answer from these probes" not in note["Message"]


def test_a_failed_target_refresh_and_undecided_probes_with_no_change_are_one_notification(monkeypatch):
    run = Run(monkeypatch, SERVED)
    _fail_refresh(run)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS], unknown={RS: ["x"]}))
    assert out["changed"] is False and out["resnapshot_failed"] is True
    note = _assert_unchanged_failure_note(run, "throttled")
    assert "[responses] kept out: x" in note["Message"]


def test_a_missing_target_is_a_failed_refresh(monkeypatch):
    run = Run(monkeypatch, SERVED)
    _lose_target(run)
    with pytest.raises(run.mod.TargetNotFound, match=NOT_FOUND):
        run.mod._resnapshot_connector()
    assert run.gateway.updates == []


def test_a_missing_target_is_reported_and_the_list_still_applies(monkeypatch):
    # Before: the run published "model list updated" and nothing about the target.
    run = Run(monkeypatch, SERVED)
    _lose_target(run)
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": True, "resnapshot_failed": True,
                   "diff": "[chat_completions] 4->3: -d", "unknown": {}}
    assert run.written() == [{CC: ["a", "b", "c"], RS: ["a", "b"], MS: ["claude"]}]
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: connector re-snapshot FAILED"
    assert NOT_FOUND in note["Message"]


def test_the_target_is_found_on_a_later_page_of_the_gateways_targets(monkeypatch):
    # A target past the first page is not "not found".
    run = Run(monkeypatch, SERVED)
    run.gateway.targets = [{"name": f"other-{i}", "targetId": f"O{i}"} for i in range(3)] + [
        {"name": "bedrock", "targetId": "T1"}, {"name": "after", "targetId": "O9"}]
    run.gateway.page_size = 2
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert "resnapshot_failed" not in out and run.sns.published == []
    assert [u["targetId"] for u in run.gateway.updates] == ["T1"]
    # It stops at the page that has it.
    assert [k.get("nextToken") for k in run.gateway.lists] == [None, "2"]
    assert all(k["gatewayIdentifier"] == "gw-1" for k in run.gateway.lists)


def test_a_target_on_no_page_is_not_found_after_every_page(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.targets = [{"name": f"other-{i}", "targetId": f"O{i}"} for i in range(5)]
    run.gateway.page_size = 2
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["resnapshot_failed"] is True and run.gateway.updates == []
    assert [k.get("nextToken") for k in run.gateway.lists] == [None, "2", "4"]
    _assert_unchanged_failure_note(run, NOT_FOUND)


def test_an_empty_page_with_a_token_does_not_end_the_listing(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.targets = [None, {"name": "bedrock", "targetId": "T1"}]
    run.gateway.page_size = 1
    listing = run.gateway.list_gateway_targets
    run.gateway.list_gateway_targets = lambda **kw: {
        k: ([t for t in v if t] if k == "items" else v) for k, v in listing(**kw).items()}
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert "resnapshot_failed" not in out and [u["targetId"] for u in run.gateway.updates] == ["T1"]


def test_a_token_given_twice_ends_the_listing_as_not_found(monkeypatch):
    # Before: a listing whose answer always carried a token never ended.
    run = Run(monkeypatch, SERVED)
    run.gateway.repeat_token = "again"
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["resnapshot_failed"] is True
    assert [k.get("nextToken") for k in run.gateway.lists] == [None, "again"]
    _assert_unchanged_failure_note(run, NOT_FOUND)


def test_a_failed_listing_of_the_targets_is_a_failed_refresh(monkeypatch, capsys):
    run = Run(monkeypatch, SERVED)
    run.gateway.fail_list = RuntimeError("AccessDeniedException")
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["resnapshot_failed"] is True and run.gateway.updates == []
    _assert_unchanged_failure_note(run, "AccessDeniedException")
    assert "model-refresher: connector re-snapshot failed: AccessDeniedException" in capsys.readouterr().out


def test_a_failed_notification_does_not_fail_the_run(monkeypatch, capsys):
    run = Run(monkeypatch, SERVED)
    run.sns.fail = RuntimeError("topic gone")
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is True
    assert "SNS publish failed: topic gone" in capsys.readouterr().out


def test_with_no_topic_the_run_has_no_sns_client_and_still_reports(monkeypatch, capsys):
    run = Run(monkeypatch, SERVED, topic="")
    assert run.mod._sns is None
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS], unknown={MS: ["m"]}))
    assert out["changed"] is True
    logged = capsys.readouterr().out
    assert "model list updated" in logged and "SNS publish failed" not in logged


def test_the_base_sample_run_reads_and_writes_one_unqualified_function(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert [kwargs["FunctionName"] for _, kwargs in run.lam.calls] == [FUNCTION, FUNCTION]
    assert all("Qualifier" not in kwargs for _, kwargs in run.lam.calls)
    assert run.lam.names() == ["get_function_configuration", "update_function_configuration"]


def test_exactly_one_store_is_configured(monkeypatch):
    _env(monkeypatch, None, "")
    monkeypatch.delenv("INTERCEPTOR_FUNCTION_NAME", raising=False)
    monkeypatch.delenv("CAPS_TABLE", raising=False)
    with pytest.raises(RuntimeError, match="exactly one"):
        _load("model_refresher_index", "index.py")
    monkeypatch.setenv("INTERCEPTOR_FUNCTION_NAME", FUNCTION)
    monkeypatch.setenv("CAPS_TABLE", "metering")
    with pytest.raises(RuntimeError, match="exactly one"):
        _load("model_refresher_index", "index.py")


# ── index.py: the scheduled run with the metering module (the row) ───────────

TABLE = "metering"
ROW = ("CONFIG#MODEL_CAPS", "CURRENT")
BUNDLED = {"_comment": "packaged", "region": REGION, **SERVED}


class Refused(Exception):
    """What botocore raises for a condition that does not hold."""
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeTable:
    """The metering table as the refresher uses it: one consistent GetItem and
    one conditional PutItem of the row. It evaluates the two conditions the
    refresher sends and nothing else: another one is an error."""

    def __init__(self, item=None):
        self.items = {} if item is None else {ROW: item}
        self.calls = []
        self.fail = {}
        self.before_put = None

    def get_item(self, **kwargs):
        self.calls.append(("get_item", kwargs))
        if "get_item" in self.fail:
            raise self.fail["get_item"]
        key = (kwargs["Key"]["pk"]["S"], kwargs["Key"]["sk"]["S"])
        item = self.items.get(key)
        return {"Item": json.loads(json.dumps(item))} if item is not None else {}

    def _holds(self, current, kwargs):
        expr = kwargs["ConditionExpression"]
        names = kwargs.get("ExpressionAttributeNames")
        values = kwargs.get("ExpressionAttributeValues")
        if expr == "attribute_not_exists(pk)":
            assert names is None and values is None
            return current is None
        assert names == {"#h": "hold", "#r": "rev"}
        not_held = "(attribute_not_exists(#h) OR #h = :f)"
        assert values[":f"] == {"BOOL": False}
        if current is None:
            return False
        free = "hold" not in current or current["hold"] == values[":f"]
        if expr == f"#r = :r AND {not_held}":
            return current.get("rev") == values[":r"] and free
        if expr == f"attribute_not_exists(#r) AND {not_held}":
            assert set(values) == {":f"}
            return "rev" not in current and free
        raise AssertionError(f"a condition the refresher was not expected to send: {expr}")

    def put_item(self, **kwargs):
        if self.before_put:
            self.before_put(self)
        self.calls.append(("put_item", kwargs))
        if "put_item" in self.fail:
            raise self.fail["put_item"]
        assert kwargs["TableName"] == TABLE
        key = (kwargs["Item"]["pk"]["S"], kwargs["Item"]["sk"]["S"])
        if not self._holds(self.items.get(key), kwargs):
            raise Refused()
        self.items[key] = kwargs["Item"]

    def names(self):
        return [name for name, _ in self.calls]

    @property
    def row(self):
        return self.items.get(ROW)


def row_item(caps, rev=1, previous=None, **extra):
    item = {"pk": {"S": ROW[0]}, "sk": {"S": ROW[1]}, "rev": {"N": str(rev)},
            "updated_at": {"N": "1"}, **extra}
    if caps is not None:
        item["caps"] = {"S": caps if isinstance(caps, str) else json.dumps(caps)}
    if previous is not None:
        item["previous"] = {"S": json.dumps(previous)}
    return item


class RowRun(Run):
    """index.py in the metering module's mode: a table, and no Lambda client."""

    def __init__(self, monkeypatch, item=None, bundled=BUNDLED, ratio=None, topic="arn:topic"):
        monkeypatch.delenv("INTERCEPTOR_FUNCTION_NAME", raising=False)
        monkeypatch.setenv("CAPS_TABLE", TABLE)
        _env(monkeypatch, ratio, topic)
        self.mod = _load("model_refresher_index", "index.py")
        assert self.mod._lambda is None
        self.mod.BUNDLED_CAPS = bundled
        self.mod.time.time = lambda: 1_800_000_000
        self.table = FakeTable(item)
        self.gateway = FakeGateway()
        self.sns = FakeSNS()
        self.mod._ddb = self.table
        self.mod._agc = self.gateway
        if topic:
            self.mod._sns = self.sns
        self.probe_calls = []

    def caps(self):
        return json.loads(self.table.row["caps"]["S"])


NEW = {CC: ["a", "b", "c", "new"], RS: ["a", "b"], MS: ["claude"]}


def test_row_mode_has_no_lambda_client_at_all(monkeypatch):
    run = RowRun(monkeypatch)
    # No client of any service is built during a run, and none of Lambda exists.
    monkeypatch.setattr(run.mod.boto3, "client", lambda *a, **k: pytest.fail(f"client built during the run: {a}"))
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["changed"] is True
    assert run.mod._lambda is None
    assert not hasattr(run.mod, "_promote_to_alias") and not hasattr(run.mod, "INTERCEPTOR_ALIAS")


def test_an_absent_row_is_compared_against_the_packaged_file_and_written(monkeypatch):
    # Before: the diff base was empty, so the first run "added" every model,
    # an undecided model stayed out and the guard had nothing to protect.
    run = RowRun(monkeypatch)
    out = run.handle(matrix_of(cc=["a", "b", "new"], rs=SERVED[RS], ms=SERVED[MS], unknown={CC: ["c", "x"]}))
    assert out == {"changed": True, "region": REGION, "rev": 1,
                   "diff": "[chat_completions] 4->4: +new; -d",
                   "unknown": {CC: {"in": ["c"], "out": ["x"]}}, "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.table.names() == ["get_item", "put_item"]
    assert run.table.calls[0][1] == {
        "TableName": TABLE, "Key": {"pk": {"S": ROW[0]}, "sk": {"S": ROW[1]}}, "ConsistentRead": True}
    put = run.table.calls[1][1]
    assert put["ConditionExpression"] == "attribute_not_exists(pk)"
    assert "ExpressionAttributeNames" not in put and "ExpressionAttributeValues" not in put
    assert run.table.row == {
        "pk": {"S": ROW[0]}, "sk": {"S": ROW[1]},
        "caps": {"S": json.dumps(NEW)}, "rev": {"N": "1"},
        "updated_at": {"N": "1800000000"},
        # The first write keeps the packaged list, so `SET caps = previous` works.
        "previous": {"S": json.dumps(SERVED)},
    }
    assert len(run.gateway.updates) == 1
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: model list updated"
    assert note["Message"].startswith(
        f"Region {REGION}. Table metering, row CONFIG#MODEL_CAPS / CURRENT, rev 1.\n\n"
        "[chat_completions] 4->4: +new; -d")


def test_a_valid_row_is_the_diff_base_and_its_write_is_conditional_on_its_rev(monkeypatch):
    old = {CC: ["a", "b", "c", "row-only"], RS: ["a"], MS: ["claude"]}
    run = RowRun(monkeypatch, row_item(old, rev=7))
    out = run.handle(matrix_of(cc=["a", "b", "c", "new"], rs=["a", "b"], ms=["claude"],
                               unknown={CC: ["row-only", "d"]}))
    # "row-only" is in the row and stays; "d" is only in the packaged file and stays out.
    assert out["unknown"] == {CC: {"in": ["row-only"], "out": ["d"]}}
    assert out["diff"] == "[chat_completions] 4->5: +new\n[responses] 1->2: +b" and out["rev"] == 8
    put = run.table.calls[1][1]
    assert put["ConditionExpression"] == "#r = :r AND (attribute_not_exists(#h) OR #h = :f)"
    assert put["ExpressionAttributeValues"] == {":r": {"N": "7"}, ":f": {"BOOL": False}}
    assert run.caps() == {CC: ["a", "b", "c", "new", "row-only"], RS: ["a", "b"], MS: ["claude"]}
    assert run.table.row["rev"] == {"N": "8"}
    assert json.loads(run.table.row["previous"]["S"]) == old


def test_no_change_against_the_row_writes_nothing_and_refreshes_the_target(monkeypatch):
    run = RowRun(monkeypatch, row_item(SERVED, rev=3))
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "region": REGION, "unknown": {}, "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.table.names() == ["get_item"]
    assert len(run.gateway.updates) == 1 and run.sns.published == []


def test_no_change_against_the_packaged_file_writes_no_row(monkeypatch):
    run = RowRun(monkeypatch)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is False
    assert run.table.names() == ["get_item"] and run.table.row is None


def test_the_target_is_refreshed_before_the_row_is_written(monkeypatch):
    run = RowRun(monkeypatch)
    seen = []
    run.table.before_put = lambda table: seen.append(len(run.gateway.updates))
    run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert seen == [1] and len(run.gateway.updates) == 1


def client_error(code, message):
    """An error shaped as botocore raises it: the code is in `response`."""
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": message}}, "GetItem")


@pytest.mark.parametrize("error", [
    client_error("ResourceNotFoundException", "Requested resource not found"),
    client_error("AccessDeniedException", "not authorized to perform: dynamodb:GetItem"),
    client_error("ConditionalCheckFailedException", "not a read's error, and still not an absent row"),
    RuntimeError("timed out"),
], ids=["no table yet", "denied", "odd code", "timeout"])
def test_a_failed_read_ends_the_run_with_no_write_and_a_notification(monkeypatch, error):
    # The table not existing yet is one of these: Gateway deploys before Metering.
    run = RowRun(monkeypatch, row_item(SERVED))
    run.table.fail["get_item"] = error
    with pytest.raises(type(error)):
        run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert run.table.names() == ["get_item"]
    assert len(run.gateway.updates) == 1          # the target does not depend on the row
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: LIST READ FAILED — nothing written"
    assert str(error) in note["Message"] and "metering stack is not deployed yet" in note["Message"]


@pytest.mark.parametrize("hold", [{"BOOL": True}, {"S": "yes"}])
def test_a_held_row_is_never_written_and_every_run_says_so(monkeypatch, hold):
    held = row_item(SERVED, rev=2, hold=hold)
    run = RowRun(monkeypatch, held)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS], unknown={MS: ["m"]}))
    assert out == {"changed": False, "held": True, "diff": "[chat_completions] 4->4: +new; -d",
                   "unknown": {MS: {"in": [], "out": ["m"]}}}
    assert run.table.names() == ["get_item"] and run.table.row == held
    assert len(run.gateway.updates) == 1          # runs under hold too
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: list HELD by an operator — nothing written"
    assert "serves the row's list" in note["Message"]
    assert "Proposed diff (NOT applied):\n[chat_completions] 4->4: +new; -d" in note["Message"]
    assert "[messages] kept out: m" in note["Message"]
    # A run with nothing to propose still names the hold.
    again = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert again["held"] is True and again["diff"] == ""
    assert "This run proposes no change." in run.sns.published[-1]["Message"]
    assert len(run.sns.published) == 2


def test_a_held_row_without_caps_holds_the_packaged_file(monkeypatch):
    # The operator's "put the packaged list back and keep it".
    held = row_item(None, rev=4, hold={"BOOL": True}, previous=SERVED)
    run = RowRun(monkeypatch, held)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["held"] is True and out["diff"] == "[chat_completions] 4->4: +new; -d"
    assert run.table.row == held
    assert "serves the packaged file" in run.sns.published[0]["Message"]


def test_hold_false_is_not_a_hold(monkeypatch):
    run = RowRun(monkeypatch, row_item(SERVED, rev=2, hold={"BOOL": False}))
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["changed"] is True and run.caps() == NEW and "hold" not in run.table.row


@pytest.mark.parametrize("caps", ["not json", "[]", json.dumps({CC: [], RS: [], MS: []}),
                                  json.dumps({CC: ["a"]}), json.dumps({CC: ["a", 3], RS: [], MS: []})])
def test_a_malformed_row_nobody_holds_is_replaced_even_with_no_change(monkeypatch, caps):
    run = RowRun(monkeypatch, row_item(caps, rev=5))
    # The diff base is the packaged file, and the probe agrees with it.
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is True and out["diff"] == "" and out["rev"] == 6
    assert run.caps() == SERVED
    assert json.loads(run.table.row["previous"]["S"]) == SERVED
    [note] = run.sns.published
    assert "held no valid list and was replaced" in note["Message"]


def test_a_malformed_row_that_is_held_stays(monkeypatch):
    held = row_item("not json", rev=5, hold={"BOOL": True})
    run = RowRun(monkeypatch, held)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["held"] is True and run.table.row == held


def test_a_row_without_rev_is_written_only_while_it_still_has_none(monkeypatch):
    item = row_item(SERVED)
    del item["rev"]
    run = RowRun(monkeypatch, item)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    put = run.table.calls[1][1]
    assert put["ConditionExpression"] == "attribute_not_exists(#r) AND (attribute_not_exists(#h) OR #h = :f)"
    assert put["ExpressionAttributeValues"] == {":f": {"BOOL": False}}
    assert out["rev"] == 1 and run.caps() == NEW


@pytest.mark.parametrize("meanwhile", [
    lambda table: table.items.__setitem__(ROW, row_item({CC: ["operator"], RS: [], MS: []}, rev=3)),
    lambda table: table.items[ROW].__setitem__("hold", {"BOOL": True}),
    lambda table: table.items.pop(ROW),
])
def test_a_row_changed_between_read_and_write_refuses_the_write(monkeypatch, meanwhile):
    run = RowRun(monkeypatch, row_item(SERVED, rev=2))
    run.table.before_put = meanwhile
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out == {"changed": False, "write_refused": True,
                   "diff": "[chat_completions] 4->4: +new; -d", "unknown": {}}
    after = run.table.row
    assert after is None or json.loads(after["caps"]["S"]) != NEW
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: the list changed during the run — nothing written"


def test_a_row_created_between_read_and_write_refuses_the_first_write(monkeypatch):
    run = RowRun(monkeypatch)
    theirs = row_item({CC: ["operator"], RS: [], MS: []}, hold={"BOOL": True})
    run.table.before_put = lambda table: table.items.__setitem__(ROW, theirs)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["write_refused"] is True and run.table.row == theirs


def test_a_failed_write_leaves_the_row_notifies_and_raises(monkeypatch):
    before = row_item(SERVED, rev=2)
    run = RowRun(monkeypatch, before)
    run.table.fail["put_item"] = RuntimeError("ProvisionedThroughputExceededException")
    with pytest.raises(RuntimeError):
        run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert run.table.row == before
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: LIST WRITE FAILED — nothing written"
    assert "still serves the row's list" in note["Message"]
    assert "re-snapshot" not in note["Message"]


@FAILURES
def test_a_failed_target_refresh_is_named_when_the_write_fails(monkeypatch, fail):
    run = RowRun(monkeypatch, row_item(SERVED, rev=2))
    error = fail(run)
    run.table.fail["put_item"] = RuntimeError("ProvisionedThroughputExceededException")
    with pytest.raises(RuntimeError, match="ProvisionedThroughputExceededException"):
        run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: LIST WRITE FAILED — nothing written"
    assert "re-snapshot of this run FAILED" in note["Message"] and error in note["Message"]


def test_the_guard_compares_against_the_packaged_file_when_the_row_is_absent(monkeypatch):
    run = RowRun(monkeypatch)
    out = run.handle(matrix_of(cc=["a"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "guard_tripped": True,
                   "reason": "[chat_completions] 4->1 (< 50% of previous)", "unknown": {}}
    assert run.table.names() == ["get_item"]
    [note] = run.sns.published
    assert "COLLAPSE GUARD TRIPPED" in note["Subject"] and "the packaged file" in note["Message"]
    assert "delete the row" not in note["Message"]
    # The way out when the probe is right and the packaged file is not.
    assert "probe-model-capabilities.py" in note["Message"]


def test_the_guard_compares_against_the_row_and_not_the_packaged_file(monkeypatch):
    # Against the packaged file (4 chat models) three would pass; against the
    # row (8) it is a collapse.
    wide = {CC: [f"w{i}" for i in range(8)], RS: SERVED[RS], MS: SERVED[MS]}
    run = RowRun(monkeypatch, row_item(wide, rev=2))
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["guard_tripped"] is True and out["reason"] == "[chat_completions] 8->3 (< 50% of previous)"
    assert run.table.names() == ["get_item"]
    # And the other way: a row narrower than the packaged file is the base.
    narrow = {CC: ["a", "b"], RS: [], MS: []}
    run = RowRun(monkeypatch, row_item(narrow, rev=2))
    out = run.handle(matrix_of(cc=["a"]))
    assert out["changed"] is True and run.caps() == {CC: ["a"], RS: [], MS: []}


def test_a_released_row_without_caps_is_left_alone_when_the_probe_agrees(monkeypatch):
    # After "put the packaged list back" and then "release": not malformed,
    # so with no diff there is nothing to write.
    released = row_item(None, rev=4, previous=SERVED)
    run = RowRun(monkeypatch, dict(released))
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is False
    assert run.table.names() == ["get_item"] and run.table.row == released and run.sns.published == []
    # With a diff it is written, on the condition of its rev.
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["rev"] == 5 and run.caps() == NEW


@FAILURES
def test_a_failed_target_refresh_is_named_in_what_a_held_run_publishes(monkeypatch, fail):
    run = RowRun(monkeypatch, row_item(SERVED, rev=2, hold={"BOOL": True}))
    error = fail(run)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["held"] is True and out["resnapshot_failed"] is True
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: list HELD by an operator — nothing written"
    assert "re-snapshot of this run FAILED" in note["Message"] and error in note["Message"]


@FAILURES
def test_a_failed_target_refresh_with_no_change_against_the_row_notifies_once(monkeypatch, fail):
    # Before: only logged. Most runs change nothing, so nobody saw it.
    run = RowRun(monkeypatch, row_item(SERVED, rev=3))
    error = fail(run)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "resnapshot_failed": True, "region": REGION, "unknown": {},
                   "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.table.names() == ["get_item"] and run.gateway.updates == []
    note = _assert_unchanged_failure_note(run, error)
    assert "The list is unchanged." in note["Message"] and "No answer from these probes" not in note["Message"]


def test_a_failed_target_refresh_and_undecided_probes_against_the_row_are_one_notification(monkeypatch):
    run = RowRun(monkeypatch, row_item(SERVED, rev=3))
    _fail_refresh(run)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS], unknown={MS: ["m"]}))
    assert out["changed"] is False and out["resnapshot_failed"] is True
    note = _assert_unchanged_failure_note(run, "throttled")
    assert "[messages] kept out: m" in note["Message"]


@FAILURES
def test_a_failed_target_refresh_is_named_when_the_row_cannot_be_read(monkeypatch, fail):
    run = RowRun(monkeypatch, row_item(SERVED))
    error = fail(run)
    run.table.fail["get_item"] = RuntimeError("timed out")
    with pytest.raises(RuntimeError, match="timed out"):
        run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: LIST READ FAILED — nothing written"
    assert "re-snapshot of this run FAILED" in note["Message"] and error in note["Message"]


@FAILURES
def test_a_failed_target_refresh_is_named_when_the_guard_trips_against_the_row(monkeypatch, fail):
    run = RowRun(monkeypatch, row_item(SERVED, rev=3))
    error = fail(run)
    out = run.handle(matrix_of(cc=["a"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["guard_tripped"] is True and out["resnapshot_failed"] is True
    [note] = run.sns.published
    assert "COLLAPSE GUARD TRIPPED" in note["Subject"]
    assert "re-snapshot of this run FAILED" in note["Message"] and error in note["Message"]


@FAILURES
def test_a_failed_target_refresh_is_named_when_the_list_is_not_servable(monkeypatch, fail):
    run = RowRun(monkeypatch, bundled={})
    error = fail(run)
    out = run.handle(matrix_of(ms=["claude"]))
    assert out["refused"] is True and out["resnapshot_failed"] is True
    [note] = run.sns.published
    assert "not a servable list" in note["Subject"]
    assert "re-snapshot of this run FAILED" in note["Message"] and error in note["Message"]


@FAILURES
def test_a_failed_target_refresh_is_named_when_the_write_is_refused(monkeypatch, fail):
    run = RowRun(monkeypatch, row_item(SERVED, rev=3))
    error = fail(run)
    run.table.before_put = lambda table: table.items[ROW].update(rev={"N": "4"})
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["write_refused"] is True and out["resnapshot_failed"] is True
    [note] = run.sns.published
    assert "changed during the run" in note["Subject"]
    assert "re-snapshot of this run FAILED" in note["Message"] and error in note["Message"]


def test_a_guard_trip_against_a_row_says_how_to_drop_a_leftover_row(monkeypatch):
    stale = {CC: ["o1", "o2", "o3", "o4"], RS: [], MS: []}
    run = RowRun(monkeypatch, row_item(stale, rev=9))
    # The guard counts: a row left from an earlier period that lists more
    # than twice what the Region answers now trips it.
    out = run.handle(matrix_of(cc=["a"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["guard_tripped"] is True and run.table.names() == ["get_item"]
    assert json.loads(run.table.row["caps"]["S"]) == stale
    [note] = run.sns.published
    assert "the row's list" in note["Message"] and "delete the row" in note["Message"]


def test_a_list_the_rule_would_not_serve_is_never_written(monkeypatch):
    # No chat model: possible only where the guard has no populated chat lane
    # to protect (a package without the file).
    run = RowRun(monkeypatch, bundled={})
    out = run.handle(matrix_of(ms=["claude"]))
    assert out == {"changed": False, "refused": True, "diff": "[messages] 0->1: +claude", "unknown": {}}
    assert run.table.names() == ["get_item"] and run.table.row is None
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: probe result is not a servable list — nothing written"


@FAILURES
def test_a_failed_target_refresh_is_reported_and_the_row_still_written(monkeypatch, fail):
    run = RowRun(monkeypatch)
    error = fail(run)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out == {"changed": True, "resnapshot_failed": True, "rev": 1,
                   "diff": "[chat_completions] 4->4: +new; -d", "unknown": {}}
    assert run.caps() == NEW
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: connector re-snapshot FAILED" and error in note["Message"]


def test_the_package_in_the_source_tree_finds_the_repository_file(monkeypatch):
    monkeypatch.delenv("INTERCEPTOR_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("CAPS_TABLE", TABLE)
    _env(monkeypatch, None, "")
    mod = _load("model_refresher_index", "index.py")
    config = json.loads((REFRESHER.parents[1] / "config" / "model-capabilities.json").read_text())
    assert mod.BUNDLED_CAPS == config and config[CC]


@pytest.mark.parametrize("summary, sent", [
    # the stack's own target (AWS::BedrockAgentCore::GatewayTarget)
    ({"description": "Inference target of Gateway"}, {"description": "Inference target of Gateway"}),
    ({}, {}),  # a target with no description: none is invented
    ({"description": ""}, {}),
])
def test_the_update_sends_the_target_s_description_back(monkeypatch, summary, sent):
    """The refresher sends the target's whole configuration again; the
    description must be in it as it was read: it is a property of the stack's
    target, and an update without it could clear it."""
    run = Run(monkeypatch, SERVED)
    run.gateway.targets = [{"targetId": "T001", "name": "bedrock", **summary}]

    assert run.mod._resnapshot_connector() == "connector-resnapshotted"

    (update,) = run.gateway.updates
    assert {k: v for k, v in update.items() if k == "description"} == sent
    assert update["targetId"] == "T001" and update["name"] == "bedrock"
