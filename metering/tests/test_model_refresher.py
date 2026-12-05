# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Model refresher tests (gateway/refresher): what a probe's answer decides,
that an undecided model keeps its state, and the diff, the collapse guard and
the apply of the scheduled run. Offline: the HTTP calls and the Lambda,
AgentCore and SNS clients are doubles."""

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
    """The interceptor's configuration: $LATEST, and what the alias serves."""

    def __init__(self, latest_env, served_env=None):
        self.latest_env = dict(latest_env)
        self.served_env = None if served_env is None else dict(served_env)
        self.calls = []
        self.fail = {}

    def _call(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if name in self.fail:
            raise self.fail[name]

    def get_function_configuration(self, **kwargs):
        self._call("get_function_configuration", **kwargs)
        env = self.served_env if kwargs.get("Qualifier") else self.latest_env
        return {"Environment": {"Variables": dict(env)}}

    def update_function_configuration(self, **kwargs):
        self._call("update_function_configuration", **kwargs)
        self.latest_env = dict(kwargs["Environment"]["Variables"])

    def get_waiter(self, name):
        calls = self.calls

        class Waiter:
            def wait(self, **kwargs):
                calls.append(("wait:" + name, kwargs))
        return Waiter()

    def publish_version(self, **kwargs):
        self._call("publish_version", **kwargs)
        return {"Version": "8"}

    def update_alias(self, **kwargs):
        self._call("update_alias", **kwargs)
        self.served_env = dict(self.latest_env)

    def names(self):
        return [name for name, _ in self.calls]


class FakeGateway:
    def __init__(self, targets=None):
        self.targets = [{"name": "bedrock", "targetId": "T1"}] if targets is None else targets
        self.updates = []
        self.fail = None

    def list_gateway_targets(self, **kwargs):
        return {"items": list(self.targets)}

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


class Run:
    """index.py loaded with doubles, and one probe result to hand it."""

    def __init__(self, monkeypatch, served, alias="", latest=None, ratio=None, topic="arn:topic"):
        monkeypatch.setenv("INTERCEPTOR_FUNCTION_NAME", FUNCTION)
        monkeypatch.setenv("GATEWAY_ID", "gw-1")
        monkeypatch.setenv("MANTLE_REGION", REGION)
        monkeypatch.setenv("INTERCEPTOR_ALIAS", alias)
        monkeypatch.setenv("SNS_TOPIC_ARN", topic)
        if ratio is None:
            monkeypatch.delenv("COLLAPSE_MIN_RATIO", raising=False)
        else:
            monkeypatch.setenv("COLLAPSE_MIN_RATIO", ratio)
        # index.py imports its sibling by bare name, as the Lambda package does.
        monkeypatch.setitem(sys.modules, "probe_core", _load("probe_core", "probe_core.py"))
        self.mod = _load("model_refresher_index", "index.py")

        def env(caps):
            variables = {"OTHER": "kept"}
            if caps is not None:
                variables["MODEL_CAPS"] = json.dumps(caps)
            return variables

        if alias:
            self.lam = FakeLambda(env(served if latest is None else latest), env(served))
        else:
            self.lam = FakeLambda(env(served))
        self.gateway = FakeGateway()
        self.sns = FakeSNS()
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
        """MODEL_CAPS of each update of $LATEST, in order."""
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


def test_with_an_alias_the_served_version_is_the_previous_state(monkeypatch):
    # $LATEST already holds the new list (a run that failed to promote); the
    # alias still serves the old one, and that is what the run compares to.
    # An undecided model is in only if the served version has it.
    new = {CC: ["a", "b", "c", "new"], RS: ["a", "b"], MS: ["claude"]}
    latest = {**new, CC: new[CC] + ["only-in-latest"]}
    run = Run(monkeypatch, SERVED, alias="live", latest=latest)
    out = run.handle(matrix_of(cc=["a", "b", "new"], rs=SERVED[RS], ms=SERVED[MS],
                               unknown={CC: ["c", "only-in-latest"]}))
    assert out["unknown"] == {CC: {"in": ["c"], "out": ["only-in-latest"]}}
    assert out["changed"] is True and out["diff"] == "[chat_completions] 4->4: +new; -d"
    assert run.lam.calls[:2] == [
        ("get_function_configuration", {"FunctionName": FUNCTION}),
        ("get_function_configuration", {"FunctionName": FUNCTION, "Qualifier": "live"}),
    ]
    assert run.lam.names()[2:] == [
        "update_function_configuration", "wait:function_updated_v2", "publish_version", "update_alias"]
    assert run.lam.calls[-1] == (
        "update_alias", {"FunctionName": FUNCTION, "Name": "live", "FunctionVersion": "8"})
    assert json.loads(run.lam.served_env["MODEL_CAPS"]) == new
    assert len(run.gateway.updates) == 1


def test_a_failed_promote_is_reported_after_the_target_refresh(monkeypatch):
    run = Run(monkeypatch, SERVED, alias="live")
    run.lam.fail["publish_version"] = RuntimeError("denied")
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS], unknown={MS: ["m"]}))
    assert out == {"changed": True, "alias_promote_failed": True, "resnapshot_failed": False,
                   "diff": "[chat_completions] 4->3: -d", "unknown": {MS: {"in": [], "out": ["m"]}}}
    assert len(run.gateway.updates) == 1
    assert "update_alias" not in run.lam.names()
    assert json.loads(run.lam.served_env["MODEL_CAPS"]) == SERVED
    [note] = run.sns.published
    assert "ALIAS PROMOTE FAILED" in note["Subject"]
    assert "[messages] kept out: m" in note["Message"]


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


def test_a_failed_target_refresh_with_no_change_is_not_fatal(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.fail = RuntimeError("throttled")
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is False and run.sns.published == []


def test_a_missing_target_is_skipped(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.targets = [{"name": "other", "targetId": "T9"}]
    assert run.mod._resnapshot_connector() == "connector-target-not-found"
    assert run.gateway.updates == []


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


def test_with_metering_on_the_previous_state_is_empty_until_a_run_writes_it(monkeypatch):
    """Today's behaviour with metering on, fixed here so that the item that
    gives the refresher the list the interceptor serves changes it on purpose.

    As deployed, the metering interceptor has no MODEL_CAPS variable and serves
    the file in its package, so the refresher reads an empty served list: a
    model with an unanswered probe stays out whatever the file holds, and the
    collapse guard has nothing to protect. The variable the run then writes is
    the previous state of the runs after it."""
    run = Run(monkeypatch, None, alias="live")
    first = run.handle(matrix_of(cc=["a"], ms=["claude"], unknown={CC: ["in-the-file"], RS: ["r"]}))
    assert first["changed"] is True
    assert first["diff"] == "[chat_completions] 0->1: +a\n[messages] 0->1: +claude"
    assert first["unknown"] == {CC: {"in": [], "out": ["in-the-file"]}, RS: {"in": [], "out": ["r"]}}
    assert "guard_tripped" not in first
    assert run.written() == [{CC: ["a"], RS: [], MS: ["claude"]}]
    assert run.lam.latest_env["OTHER"] == "kept"
    assert run.lam.names().count("publish_version") == 1

    second = run.handle(matrix_of(ms=["claude"], unknown={CC: ["a", "in-the-file"]}))
    assert second["changed"] is False
    assert second["unknown"] == {CC: {"in": ["a"], "out": ["in-the-file"]}}
    assert len(run.written()) == 1
