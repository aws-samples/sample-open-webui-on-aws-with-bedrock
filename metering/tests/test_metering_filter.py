# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""pipe/metering_filter.py: the event the outlet builds from each usage shape
it reads, that neither hook holds the event loop, the retry, and the logged
drop. EventBridge and DynamoDB are doubles; nothing here calls AWS."""

import asyncio
import importlib.util
import json
import logging
import pathlib
import subprocess
import sys
import threading
import time
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BUS = "test-bus"


def _load():
    spec = importlib.util.spec_from_file_location("metering_filter_under_test", ROOT / "pipe" / "metering_filter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mf = _load()
# No Open WebUI in a test: the version the filter reads is this one unless a
# test sets another.
mf._open_webui_version = lambda: "0.13.5"


class ClientError(Exception):
    """botocore's shape, without importing it: an answer with a code and a status."""

    def __init__(self, code, status):
        super().__init__(f"{code}: text the drop line must not carry")
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class Events:
    """put_events answers from a script: a dict is returned, an exception is
    raised, a callable is called with the entries. Past the script's end the
    call succeeds."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.threads = []

    def put_events(self, Entries):
        self.calls.append([json.loads(e["Detail"]) for e in Entries])
        self.threads.append(threading.current_thread())
        step = self.script.pop(0) if self.script else None
        if callable(step):
            step = step(Entries)
        if isinstance(step, BaseException):
            raise step
        return step or {"FailedEntryCount": 0, "Entries": [{"EventId": "1"} for _ in Entries]}


def _filter(events=None, **valves):
    f = mf.Filter()
    f.valves.METERING_BUS = BUS
    f.valves.METERING_TABLE = "test-table"
    for name, value in valves.items():
        setattr(f.valves, name, value)
    f._events = events if events is not None else Events()
    f.slept = []
    f.clock = 5000.0  # the filter's monotonic clock: only a sleep moves it

    async def no_sleep(seconds):
        f.slept.append(seconds)
        f.clock += seconds

    f._sleep = no_sleep
    f._now = lambda: f.clock
    return f


USER = {
    "id": "user-1",
    "email": "person@example.com",
    "name": "A Person",
    "oauth": {"oidc": {"sub": "sub-abc"}},
}


def _body(usage, **message):
    msg = {"id": "msg-2", "role": "assistant", "content": "THE REPLY TEXT", "usage": usage, **message}
    return {
        "model": "gw.model-a",
        "chat_id": "chat-1",
        "messages": [{"id": "msg-1", "role": "user", "content": "THE PROMPT TEXT"}, msg],
    }


async def _settle(f):
    """Run the outlet's delivery tasks to their end."""
    for _ in range(50):
        if not f._deliveries:
            return
        await asyncio.gather(*list(f._deliveries), return_exceptions=True)
        await asyncio.sleep(0)
    raise AssertionError("a finished delivery is still held by the filter")


def _run_outlet(f, body, user=USER, metadata=None, model=None):
    async def go():
        out = await f.outlet(body, __user__=user, __metadata__=metadata, __model__=model)
        await _settle(f)
        return out

    return asyncio.run(go())


def _drops(caplog):
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith(mf.DROP_MARKER)]
    return [json.loads(line[len(mf.DROP_MARKER) + 1 :]) for line in lines]


# ── the event built from each usage shape ───────────────────────────────────

# Chat Completions counts the cached tokens inside the input and names them in a map.
OPENAI = {"prompt_tokens": 120, "completion_tokens": 30, "prompt_tokens_details": {"cached_tokens": 100}}
# The Messages API counts them beside the input.
ANTHROPIC = {"input_tokens": 70, "output_tokens": 9, "cache_read_input_tokens": 50}


@pytest.mark.parametrize(
    "usage, expected",
    [
        (OPENAI, (120, 30, 100)),
        (ANTHROPIC, (120, 9, 50)),  # sent whole: the reads are added to the input
        ({"prompt_tokens": 5, "completion_tokens": 0}, (5, 0, 0)),
        ({"input_tokens": 0, "output_tokens": 4}, (0, 4, 0)),
        # Open WebUI sums input_tokens and output_tokens over a turn's model
        # calls and leaves the last call's in the OpenAI names: the sums win
        ({"prompt_tokens": 11, "completion_tokens": 3, "input_tokens": 99, "output_tokens": 99}, (99, 99, 0)),
        ({"prompt_tokens": 11, "completion_tokens": 3, "input_tokens": 0, "output_tokens": 99}, (0, 99, 0)),
        ({"prompt_tokens": 11, "completion_tokens": 3, "input_tokens": None, "output_tokens": None}, (11, 3, 0)),
        ({"prompt_tokens": 8, "completion_tokens": 2, "prompt_tokens_details": None}, (8, 2, 0)),
    ],
)
def test_token_counts_of_each_usage_shape(usage, expected):
    events = Events()
    _run_outlet(_filter(events), _body(usage))
    (detail,) = events.calls[0]
    assert (detail["input_tokens"], detail["output_tokens"], detail["cached_tokens"]) == expected


def _counts(detail):
    return detail["input_tokens"], detail["cached_tokens"], detail["cache_write_tokens"]


@pytest.mark.parametrize(
    "usage, expected",
    [
        # Chat Completions: reads and writes inside the input, named in prompt_tokens_details
        ({"prompt_tokens": 1000, "completion_tokens": 5,
          "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 80}}, (1000, 900, 80)),
        ({"prompt_tokens": 1000, "completion_tokens": 5,
          "prompt_tokens_details": {"cache_write_tokens": 80}}, (1000, 0, 80)),
        # Responses: named in input_tokens_details, which Open WebUI copies to
        # prompt_tokens_details. One count held twice, never their sum
        ({"input_tokens": 1000, "output_tokens": 5,
          "input_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 80},
          "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 80}}, (1000, 900, 80)),
        ({"input_tokens": 1000, "output_tokens": 5,
          "input_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 80}}, (1000, 900, 80)),
        # the two maps differ: the larger of each count
        ({"input_tokens": 1000, "output_tokens": 5,
          "input_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 10},
          "prompt_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 80}}, (1000, 900, 80)),
        ({"input_tokens": 1000, "output_tokens": 5,
          "input_tokens_details": None, "prompt_tokens_details": {"cached_tokens": None}}, (1000, 0, 0)),
        # the Messages names, beside the input: added to it
        ({"input_tokens": 20, "output_tokens": 5,
          "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80}, (1000, 900, 80)),
        ({"input_tokens": 20, "output_tokens": 5, "cache_creation_input_tokens": 80}, (100, 0, 80)),
        ({"input_tokens": 20, "output_tokens": 5,
          "cache_read_input_tokens": None, "cache_creation_input_tokens": 0}, (20, 0, 0)),
        # a map with no cache count in it does not keep the Messages names from being read
        ({"input_tokens": 20, "output_tokens": 5, "prompt_tokens_details": {"cached_tokens": 0},
          "cache_read_input_tokens": 900}, (920, 900, 0)),
        # a map holds a cache count: the input is whole already, and the
        # Messages names beside it are the same tokens under another name
        ({"input_tokens": 1000, "output_tokens": 5, "prompt_tokens_details": {"cached_tokens": 900},
          "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80}, (1000, 900, 0)),
        ({"input_tokens": 1000, "output_tokens": 5, "input_tokens_details": {"cache_write_tokens": 80},
          "cache_read_input_tokens": 900}, (1000, 0, 80)),
    ],
)  # fmt: skip
def test_the_input_is_sent_whole_with_its_cache_reads_and_writes(usage, expected):
    events = Events()
    _run_outlet(_filter(events), _body(usage))
    (detail,) = events.calls[0]
    assert _counts(detail) == expected


def test_a_usage_of_cache_tokens_alone_is_an_event():
    """Nothing but the Messages cache names: the input they add up to is sent."""
    events = Events()
    _run_outlet(_filter(events), _body({"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 900}))
    (detail,) = events.calls[0]
    assert _counts(detail) == (900, 900, 0)


def test_the_whole_event():
    events = Events()
    f = _filter(events)
    before = int(time.time())
    out = _run_outlet(f, _body(OPENAI))
    assert out["chat_id"] == "chat-1"  # the body goes on unchanged
    (detail,) = events.calls[0]
    assert before <= detail.pop("ts") <= int(time.time())
    assert detail == {
        "sub": "sub-abc",
        "user_id": "user-1",
        "groups": [],  # no Open WebUI to ask in a test: unassigned
        "model": "gw.model-a",
        "lane": "chat/completions",
        "chat_id": "chat-1",
        "message_id": "msg-2",
        "response_id": "",
        "input_tokens": 120,
        "output_tokens": 30,
        "cached_tokens": 100,
        "cache_write_tokens": 0,
        "usage_scope": "message",
        "source": "FILTER",
    }


# What Open WebUI stores on the message (utils/response.py merge_usage, read at
# v0.11.0 and v0.13.5): input_tokens and output_tokens summed over the model
# calls, the OpenAI names holding the last call's, the cached count summed.
# A turn of three calls, two of them with tool results: 1000/50, 1200/80, 1500/300.
TOOL_TURN = {
    "input_tokens": 3700, "output_tokens": 430, "total_tokens": 1800,
    "prompt_tokens": 1500, "completion_tokens": 300,
    "prompt_tokens_details": {"cached_tokens": 2000, "cache_write_tokens": 700},
}
# A reply of 1000/400, continued on the same message by a call of 1450/250.
CONTINUED_FROM_0_12_5 = {  # the continuation starts from the message's stored usage
    "input_tokens": 2450, "output_tokens": 650, "total_tokens": 1700,
    "prompt_tokens": 1450, "completion_tokens": 250, "incomplete": False,
}
CONTINUED_BEFORE_0_12_5 = {  # it starts from nothing
    "input_tokens": 1450, "output_tokens": 250, "total_tokens": 1700,
    "prompt_tokens": 1450, "completion_tokens": 250,
}


def _detail_of(usage, version, monkeypatch):
    monkeypatch.setattr(mf, "_open_webui_version", lambda: version)
    events = Events()
    _run_outlet(_filter(events), _body(usage))
    (detail,) = events.calls[0]
    return detail


def test_a_turn_with_tool_calls_is_sent_as_the_sum_of_its_model_calls(monkeypatch):
    detail = _detail_of(TOOL_TURN, "0.13.5", monkeypatch)
    assert (detail["input_tokens"], detail["output_tokens"], detail["cached_tokens"]) == (3700, 430, 2000)
    assert detail["cache_write_tokens"] == 700


@pytest.mark.parametrize(
    "usage, version, expected",
    [
        (CONTINUED_FROM_0_12_5, "0.13.5", (2450, 650, "message")),
        (CONTINUED_BEFORE_0_12_5, "0.11.0", (1450, 250, "turn")),
    ],
)
def test_a_continued_reply_is_sent_with_what_its_usage_sums(usage, version, expected, monkeypatch):
    detail = _detail_of(usage, version, monkeypatch)
    assert (detail["input_tokens"], detail["output_tokens"], detail["usage_scope"]) == expected


@pytest.mark.parametrize(
    "usage, expected",
    [
        ({"prompt_tokens": 1500, "completion_tokens": 300}, (1500, 300)),
        ({"prompt_tokens": 1500}, (1500, 0)),
        ({"input_tokens": 3700, "prompt_tokens": 1500, "completion_tokens": 300}, (3700, 300)),  # each count by itself
    ],
)
def test_a_usage_without_a_summed_name_is_sent_from_the_openai_name(usage, expected, monkeypatch):
    detail = _detail_of(usage, "0.13.5", monkeypatch)
    assert (detail["input_tokens"], detail["output_tokens"], detail["cached_tokens"]) == (*expected, 0)


@pytest.mark.parametrize(
    "version, scope",
    [
        ("0.12.5", "message"), ("v0.12.5", "message"), ("0.13.5", "message"), ("1.0.0", "message"),
        ("0.12.10", "message"), ("0.12.5-dev", "message"),
        ("0.12.4", "turn"), ("0.11.0", "turn"), ("0.10.0", "turn"), ("0.9.12", "turn"),
    ],
)
def test_the_scope_is_the_message_from_0_12_5_and_the_turn_before(version, scope, monkeypatch):
    assert _detail_of(OPENAI, version, monkeypatch)["usage_scope"] == scope


@pytest.mark.parametrize("version", ["", "main", "0.12", None])
def test_a_version_that_cannot_be_read_is_the_message_scope_with_one_line(version, monkeypatch, caplog):
    monkeypatch.setattr(mf, "_open_webui_version", lambda: version)
    events = Events()
    f = _filter(events)
    with caplog.at_level("WARNING"):
        _run_outlet(f, _body(OPENAI))
        _run_outlet(f, _body(OPENAI, id="msg-3"))
    assert [d["usage_scope"] for (d,) in events.calls] == ["message", "message"]
    assert len([r for r in caplog.records if "version could not be read" in r.getMessage()]) == 1


def test_no_open_webui_to_ask_is_the_message_scope_with_one_line(monkeypatch, caplog):
    def absent():
        raise ImportError("No module named 'open_webui'")

    monkeypatch.setattr(mf, "_open_webui_version", absent)
    events = Events()
    with caplog.at_level("WARNING"):
        _run_outlet(_filter(events), _body(OPENAI))
    assert events.calls[0][0]["usage_scope"] == "message"
    assert len([r for r in caplog.records if "version could not be read" in r.getMessage()]) == 1


def test_the_version_is_read_once_and_only_for_a_usage_event(monkeypatch):
    reads = []
    monkeypatch.setattr(mf, "_open_webui_version", lambda: reads.append(1) or "0.13.5")
    f = _filter(Events())
    _run_outlet(f, _body(None))
    assert reads == []
    _run_outlet(f, _body(OPENAI))
    _run_outlet(f, _body(OPENAI, id="msg-3"))
    assert reads == [1]


def test_the_entry_names_the_bus_source_and_type():
    seen = []
    events = Events(lambda entries: seen.extend(entries))
    _run_outlet(_filter(events), _body(OPENAI))
    assert [(e["EventBusName"], e["Source"], e["DetailType"]) for e in seen] == [(BUS, "openwebui.metering", "usage")]


@pytest.mark.parametrize(
    "usage, message, expected",
    [
        ({**OPENAI, "id": "resp-usage"}, {}, "resp-usage"),
        (OPENAI, {"info": {"id": "resp-info"}}, "resp-info"),
        ({**OPENAI, "id": "resp-usage"}, {"info": {"id": "resp-info"}}, "resp-usage"),
        (OPENAI, {"info": "not a dict"}, ""),
        (OPENAI, {}, ""),
    ],
)
def test_response_id(usage, message, expected):
    events = Events()
    _run_outlet(_filter(events), _body(usage, **message))
    assert events.calls[0][0]["response_id"] == expected


def test_ids_fall_back_to_the_message_the_metadata_and_the_user_row():
    events = Events()
    body = _body(OPENAI, model="msg-model")
    del body["model"], body["chat_id"]
    _run_outlet(_filter(events), body, user={"id": "user-9"}, metadata={"chat_id": "chat-meta"})
    (detail,) = events.calls[0]
    assert (detail["sub"], detail["user_id"], detail["model"], detail["chat_id"]) == (
        "user-9",
        "user-9",
        "msg-model",
        "chat-meta",
    )


def test_only_the_last_assistant_message_is_sent():
    events = Events()
    body = _body(OPENAI)
    body["messages"] = [
        {"id": "old", "role": "assistant", "usage": {"prompt_tokens": 999, "completion_tokens": 999}},
        *body["messages"],
    ]
    _run_outlet(_filter(events), body)
    assert [[d["message_id"] for d in call] for call in events.calls] == [["msg-2"]]


@pytest.mark.parametrize("usage", [None, {}, {"prompt_tokens": 0, "completion_tokens": 0}, {"total_tokens": 7}])
def test_nothing_is_sent_without_nonzero_usage(usage):
    events = Events()
    _run_outlet(_filter(events), _body(usage))
    assert events.calls == []


def test_nothing_is_sent_without_a_bus():
    events = Events()
    _run_outlet(_filter(events, METERING_BUS=""), _body(OPENAI))
    assert events.calls == []


def test_a_usage_the_outlet_cannot_read_leaves_the_chat_alone(caplog):
    events = Events()
    with caplog.at_level(logging.WARNING):
        out = _run_outlet(_filter(events), _body({"prompt_tokens": "many"}))
    assert out["chat_id"] == "chat-1" and events.calls == []
    assert any("outlet failed (chat unaffected)" in r.getMessage() for r in caplog.records)


# ── a router model: the reply is the chosen model's ─────────────────────────
#
# Read at Open WebUI v0.14.0. A router (utils/models.py: `owned_by: "router"`)
# is resolved in utils/middleware.py process_chat_payload before the inlet
# filters run; outlet_filter_handler hands the outlet the router's id and
# record. _turn makes the two calls as that release was seen to make them, so
# a filter that stops reading one of these names fails here. A release that
# renames one is not seen by these tests: docs/UPGRADE_RUNBOOK.md has the
# line for it. The outlet's metadata is
# given as a call without a chat gives it, the choice taken out
# (utils/chat.py generate_chat_completion); a chat from the browser leaves it
# in, and the filter does not read it there.

ROUTER = {"id": "my-router", "name": "My router", "object": "model", "created": 0, "owned_by": "router",
          "router": True, "info": {"meta": {}}}  # fmt: skip
ROUTER_LINE = "a reply through a router model whose choice the outlet was not given"


def _record(model_id, base_model_id=None):
    """A model's record as Open WebUI hands it to a filter: a connection's
    model, or with a base model a workspace model."""
    record = {"id": model_id, "name": model_id, "object": "model", "created": 0, "owned_by": "openai"}
    if base_model_id is not None:
        record |= {"preset": True, "info": {"id": model_id, "base_model_id": base_model_id, "params": {}}}
    return record


def _lines(caplog):
    """What the filter logged."""
    return [r.getMessage() for r in caplog.records if r.name == mf.log.name]


def _sent_models(model_id, **outlet):
    events = Events()
    body = _body(OPENAI)
    body["model"] = model_id
    out = _run_outlet(_filter(events), body, **outlet)
    assert out is body  # the body goes on unchanged
    return [d["model"] for call in events.calls for d in call]


# ── a workspace model: the reply is its base model's ────────────────────────
#
# Run at Open WebUI v0.14.0: a chat through a workspace model calls the
# connection with the base model's id, and both hooks are handed the workspace
# model's id and its record, whose `info.base_model_id` names the base.

GW_MODELS = ["gw.bedrock/example.model-a", "gwr.bedrock/example.model-a", "gateway_anthropic.anthropic.example-claude-a",
             "example.model-a"]  # fmt: skip


def _sent(model_id, **outlet):
    events = Events()
    body = _body(OPENAI)
    body["model"] = model_id
    _run_outlet(_filter(events), body, **outlet)
    return [d for call in events.calls for d in call]


@pytest.mark.parametrize("base", GW_MODELS)
def test_a_workspace_model_is_sent_under_its_base_model_and_named_beside_it(base, caplog):
    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        (detail,) = _sent("my-assistant", model=_record("my-assistant", base_model_id=base))
        (plain,) = _sent(base, model=_record(base))
    assert (detail["model"], detail["workspace_model"]) == (base, "my-assistant")
    # but for that one name it is the event of the base model picked itself
    assert "workspace_model" not in plain
    assert {k: v for k, v in detail.items() if k != "workspace_model"} == plain | {"ts": detail["ts"]}
    assert _lines(caplog) == []


@pytest.mark.parametrize("base", [None, "", 7, ["gw.model-a"], {"id": "gw.model-a"}, "my-assistant"])
def test_a_record_that_names_no_other_base_model_leaves_the_event_as_it_was(base):
    """An edited model's row has an empty base; a base that is the model's
    own id says nothing either."""
    record = {"id": "my-assistant", "info": {"id": "my-assistant", "base_model_id": base}}
    (detail,) = _sent("my-assistant", model=record)
    assert detail["model"] == "my-assistant" and "workspace_model" not in detail


def test_a_workspace_models_name_is_sent_no_longer_than_its_bound():
    name = "a" * (mf.WORKSPACE_MODEL_ID_MAX + 50)
    (detail,) = _sent(name, model=_record(name, base_model_id="gw.model-a"))
    assert (detail["model"], detail["workspace_model"]) == ("gw.model-a", "a" * mf.WORKSPACE_MODEL_ID_MAX)


def test_a_dropped_event_of_a_workspace_model_names_both_models(caplog):
    """The line is what an operator sends again: it settles as the event would have."""
    events = Events(ClientError("AccessDeniedException", 400))
    body = _body(OPENAI)
    body["model"] = "my-assistant"
    with caplog.at_level(logging.ERROR, logger=mf.log.name):
        _run_outlet(_filter(events), body, model=_record("my-assistant", base_model_id="gw.model-a"))
    (line,) = [line for line in _lines(caplog) if line.startswith(mf.DROP_MARKER)]
    detail = json.loads(line.split(" ", 1)[1])["detail"]
    assert (detail["model"], detail["workspace_model"]) == ("gw.model-a", "my-assistant")


async def _call(handler, body, extra_params):
    """utils/filter.py get_filter_params: a filter gets the parameters its
    signature names, and no others."""
    import inspect

    names = inspect.signature(handler).parameters
    return await handler(body, **{k: v for k, v in extra_params.items() if k in names})


async def _turn(f, model, chosen=None, *, chat_id="chat-1", message_id="msg-2", user=USER, between=None, outlet=True,
                names_the_called=True, inlet_record=...):  # fmt: skip
    """One chat turn's filter calls. `model` is the record the person picked;
    `chosen` is the record a router passes the chat to. `between` runs after
    the inlet, where the model is called. `names_the_called=False` is an Open
    WebUI whose metadata does not name the model it called; `inlet_record`
    is one whose inlet is handed another record than the called model's."""
    metadata = {"user_id": user.get("id"), "chat_id": chat_id, "message_id": message_id, "filter_ids": [],
                "model_id": model["id"]}  # fmt: skip
    form_data = {"model": model["id"], "messages": [{"role": "user", "content": "THE PROMPT TEXT"}]}
    called = model
    if model.get("owned_by") == "router":  # process_chat_payload
        called = chosen
        form_data["model"] = chosen["id"]
        metadata["selected_model_id"] = chosen["id"]
        metadata["strategy"] = "default"
    extra = {"__event_emitter__": None, "__event_call__": None, "__user__": user, "__metadata__": metadata,
             "__oauth_token__": None, "__request__": object(), "__chat_id__": chat_id, "__message_id__": message_id}  # fmt: skip
    assert await _call(f.inlet, form_data, {**extra, "__model__": called if inlet_record is ... else inlet_record}) is form_data
    metadata.pop("selected_model_id", None)  # the stricter of the two (above)
    metadata.pop("strategy", None)
    metadata["model_id"] = called["id"]  # process_chat_payload, after the inlet filters
    if not names_the_called:
        del metadata["model_id"]
    if between is not None:
        await between()
    if not outlet:
        return
    body = _body(OPENAI, id=message_id or "msg-made-by-the-handler")  # outlet_filter_handler
    body |= {"model": model["id"], "chat_id": chat_id}
    assert await _call(f.outlet, body, {**extra, "__model__": model}) is body
    await _settle(f)


def _turn_models(model, chosen=None, f=None, **turn):
    f = f or _filter(Events())
    asyncio.run(_turn(f, model, chosen, **turn))
    return [d["model"] for call in f._events.calls for d in call]


@pytest.mark.parametrize(
    "chosen",
    [
        _record("gw.bedrock/example.model-a"),
        _record("gateway_anthropic.anthropic.example-claude-a"),
        _record("my-assistant", base_model_id="gw.bedrock/example.model-a"),  # sent under its base
    ],
)
def test_a_reply_through_a_router_is_sent_under_the_model_it_chose(chosen, caplog):
    f = _filter(Events())
    base = chosen.get("info", {}).get("base_model_id")
    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        # a workspace model under its base model, as when it is picked itself
        assert _turn_models(ROUTER, chosen, f) == [base or chosen["id"]]
    assert _lines(caplog) == []
    # the rest of the event is the turn's, as for any model
    (detail,) = f._events.calls[0]
    assert detail.get("workspace_model") == (chosen["id"] if base else None)
    assert (detail["chat_id"], detail["message_id"], detail["sub"]) == ("chat-1", "msg-2", "sub-abc")
    assert (detail["input_tokens"], detail["output_tokens"]) == (120, 30)
    assert f._router_choices == {}  # taken out with the reply


def test_a_temporary_chat_and_a_saved_one_are_told_apart_by_their_ids():
    """Both have a message id (main.py sets `message_id` in the metadata
    before the payload is processed); a temporary chat's id is `temporary:`
    and a session. Neither turn's metadata names the model that was called,
    so each reply stands on what its own inlet kept."""
    f = _filter(Events())
    a, b = _record("gw.model-a"), _record("gw.model-b")

    async def go():
        async def the_other_turn():
            await _turn(f, ROUTER, b, chat_id="temporary:session-1", message_id="msg-9", names_the_called=False)

        await _turn(f, ROUTER, a, between=the_other_turn, names_the_called=False)

    asyncio.run(go())
    assert [(d["chat_id"], d["model"]) for call in f._events.calls for d in call] == [
        ("temporary:session-1", "gw.model-b"),
        ("chat-1", "gw.model-a"),
    ]


def test_two_people_with_the_same_ids_do_not_get_each_others_choice():
    """A message id is the browser's; a chat without an id is the empty text."""
    f = _filter(Events())
    other = {"id": "user-2", "oauth": {"oidc": {"sub": "sub-other"}}}

    async def go():
        async def the_other_turn():
            await _turn(f, ROUTER, _record("gw.model-b"), chat_id="", user=other, outlet=False)

        await _turn(f, ROUTER, _record("gw.model-a"), chat_id="", between=the_other_turn, names_the_called=False)

    asyncio.run(go())
    assert [d["model"] for call in f._events.calls for d in call] == ["gw.model-a"]
    assert list(f._router_choices) == [("user-2", "", "msg-2")]


def test_a_reply_whose_choice_was_not_kept_is_sent_under_the_model_its_metadata_names(caplog):
    """The outlet's metadata names the model that was called (`model_id`),
    also in a call without a chat, where nothing can be kept for the turn.
    The base model is then the one the same call's inlet read for that id."""
    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        for message_id in (None, "", "msg-2"):
            keep = {"message_id": message_id} | ({} if message_id else {"chat_id": ""})
            assert _turn_models(ROUTER, _record("gw.model-a"), **keep) == ["gw.model-a"]
            f = _filter(Events())
            assert _turn_models(ROUTER, _record("my-assistant", base_model_id="gw.model-a"), f, **keep) == ["gw.model-a"]
            assert f._events.calls[0][0]["workspace_model"] == "my-assistant"
    assert _lines(caplog) == []


BASE_LINE = "a reply through a router model whose chosen model's record no inlet of this task kept"


def _outlet_alone(f, called, caplog, message_id=None):
    """The outlet of a reply through a router, in a task whose inlet did not
    run for it: the metadata names the model that was called, nothing more."""
    body = _body(OPENAI)
    body["model"] = "my-router"
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        _run_outlet(f, body, model=ROUTER, metadata={"chat_id": "", "message_id": message_id, "model_id": called})
    sent, f._events.calls[:] = [d for call in f._events.calls for d in call], []
    return sent, _lines(caplog)


def test_a_chosen_model_whose_record_no_inlet_kept_is_sent_under_its_own_id_with_one_line(caplog):
    """Whether it is a workspace model is then not known. An event under a
    name without a price is seen; an event left out is not."""
    f = _filter(Events())
    (detail,), lines = _outlet_alone(f, "my-assistant", caplog)
    assert detail["model"] == "my-assistant" and "workspace_model" not in detail
    assert len(lines) == 1 and BASE_LINE in lines[0]


def test_the_base_of_a_chosen_model_is_the_last_one_an_inlet_read(caplog):
    f = _filter(Events())

    def read(record):  # a turn whose outlet does not come
        asyncio.run(_turn(f, ROUTER, record, message_id=None, chat_id="", outlet=False))

    read(_record("my-assistant", base_model_id="gw.model-a"))
    (detail,), lines = _outlet_alone(f, "my-assistant", caplog)
    assert (detail["model"], detail["workspace_model"], lines) == ("gw.model-a", "my-assistant", [])
    read(_record("my-assistant", base_model_id="gw.model-b"))  # its maker changed the base
    assert _outlet_alone(f, "my-assistant", caplog)[0][0]["model"] == "gw.model-b"
    read(_record("my-assistant"))  # and a model of that id with no base: known, so no line
    (detail,), lines = _outlet_alone(f, "my-assistant", caplog)
    assert detail["model"] == "my-assistant" and "workspace_model" not in detail and lines == []
    assert _bases(f) == {"my-assistant": ""}
    # a record that is not the chosen model's says nothing of it
    asyncio.run(f.inlet({}, __user__=USER, __metadata__={"selected_model_id": "other"}, __model__=_record("my-assistant", base_model_id="gw.model-c")))
    assert _bases(f) == {"my-assistant": ""}


def _bases(f):
    return {model: reading[0] for model, reading in f._router_bases.items()}


@pytest.mark.parametrize("handed", [None, {}, _record("another-model", base_model_id="gw.model-c"), ROUTER])
def test_an_inlet_not_handed_the_chosen_models_record_leaves_its_base_unknown(caplog, handed):
    """Open WebUI v0.14.0 hands the inlet the chosen model's record. Where a
    release does not, the reply is not taken for a model without a base."""

    def turn(f):
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=mf.log.name):
            asyncio.run(_turn(f, ROUTER, _record("my-assistant", base_model_id="gw.model-a"), inlet_record=handed))
        sent, f._events.calls[:] = [d for call in f._events.calls for d in call], []
        return sent, _lines(caplog)

    f = _filter(Events())
    (detail,), lines = turn(f)
    assert detail["model"] == "my-assistant" and "workspace_model" not in detail
    assert len(lines) == 1 and BASE_LINE in lines[0]
    assert f._router_bases == {} and f._router_choices == {}
    # an earlier inlet of the task that was handed it is then what is known
    asyncio.run(_turn(f, ROUTER, _record("my-assistant", base_model_id="gw.model-a"), message_id=None, chat_id="", outlet=False))
    (detail,), lines = turn(f)
    assert (detail["model"], detail["workspace_model"], lines) == ("gw.model-a", "my-assistant", [])


def test_a_base_read_longer_ago_than_its_age_is_not_charged_on(caplog, monkeypatch):
    """A workspace model can be given another base model. Without a reading
    of this call's own the reply goes under its own id, with the line."""
    f = _filter(Events())
    asyncio.run(_turn(f, ROUTER, _record("my-assistant", base_model_id="gw.model-a"), message_id=None, chat_id="", outlet=False))
    asyncio.run(_turn(f, ROUTER, _record("another-assistant", base_model_id="gw.model-b"), message_id=None, chat_id="", outlet=False))
    clock = mf.time.monotonic()
    monkeypatch.setattr(mf.time, "monotonic", lambda: clock + mf.ROUTER_BASE_AGE_SECONDS - 1)
    assert _outlet_alone(f, "my-assistant", caplog)[0][0]["model"] == "gw.model-a"
    assert _outlet_alone(f, "another-assistant", caplog)[0][0]["model"] == "gw.model-b"
    monkeypatch.setattr(mf.time, "monotonic", lambda: clock + mf.ROUTER_BASE_AGE_SECONDS + 1)
    for model in ("my-assistant", "another-assistant"):
        (detail,), lines = _outlet_alone(f, model, caplog)
        assert detail["model"] == model and "workspace_model" not in detail
        assert len(lines) == 1 and BASE_LINE in lines[0]
    # the same call's inlet reads it again
    assert _turn_models(ROUTER, _record("my-assistant", base_model_id="gw.model-a"), f, message_id=None, chat_id="") == ["gw.model-a"]


def test_a_fault_in_the_kept_bases_stops_neither_hook(caplog):
    f = _filter(Events())
    f._router_bases = None  # anything the code does with it raises
    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        sent = _turn_models(ROUTER, _record("my-assistant", base_model_id="gw.model-a"), f, message_id=None, chat_id="")
    assert sent == ["my-router"]  # as a reply whose choice the outlet was not given
    assert any(ROUTER_LINE in line for line in _lines(caplog))


@pytest.mark.parametrize("blank", [" ", "\t", "  \n"])
def test_a_base_that_is_blank_is_no_base(blank):
    (detail,) = _sent("my-assistant", model=_record("my-assistant", base_model_id=blank))
    assert detail["model"] == "my-assistant" and "workspace_model" not in detail


def test_a_turn_that_is_no_routers_keeps_no_base(caplog):
    f = _filter(Events())
    assert _turn_models(_record("my-assistant", base_model_id="gw.model-a"), f=f) == ["gw.model-a"]
    assert f._router_bases == {} and f._router_choices == {}


def test_the_kept_bases_have_an_end_and_the_oldest_goes_first(caplog, monkeypatch):
    monkeypatch.setattr(mf, "ROUTER_BASES_KEPT", 2)
    f = _filter(Events())
    for n in (0, 1, 0, 2):  # 0 is read again, so 1 is the oldest
        asyncio.run(_turn(f, ROUTER, _record(f"assistant-{n}", base_model_id=f"gw.model-{n}"), message_id=None, outlet=False))
    assert _bases(f) == {"assistant-0": "gw.model-0", "assistant-2": "gw.model-2"}
    sent, lines = _outlet_alone(f, "assistant-1", caplog)
    assert [d["model"] for d in sent] == ["assistant-1"] and len(lines) == 1 and BASE_LINE in lines[0]


def test_a_kept_choice_of_the_turn_stands_before_the_base_kept_by_id(caplog):
    """Two inlets read the same workspace model with two bases (its maker
    changed it between): each reply in a chat is its own turn's."""
    f = _filter(Events())

    async def go():
        async def a_later_turn():
            await _turn(f, ROUTER, _record("my-assistant", base_model_id="gw.model-b"), message_id="msg-9", outlet=False)

        await _turn(f, ROUTER, _record("my-assistant", base_model_id="gw.model-a"), between=a_later_turn)

    asyncio.run(go())
    assert [d["model"] for call in f._events.calls for d in call] == ["gw.model-a"]


def test_what_was_kept_of_another_model_is_not_this_replys(caplog):
    """Two turns of one person under the same ids: the metadata is the
    reply's own, and it is the one that names the model."""
    f = _filter(Events())

    async def go():
        async def another_turn_keeps_its_choice_under_the_same_ids():
            await _turn(f, ROUTER, _record("gw.model-b"), outlet=False)

        await _turn(f, ROUTER, _record("gw.model-a"), between=another_turn_keeps_its_choice_under_the_same_ids)

    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        asyncio.run(go())
    assert [d["model"] for call in f._events.calls for d in call] == ["gw.model-a"]
    assert _lines(caplog) == [] and f._router_choices == {}


def test_a_metadata_that_names_no_called_model_leaves_the_outlet_what_the_inlet_kept(caplog):
    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        assert _turn_models(ROUTER, _record("gw.model-a"), names_the_called=False) == ["gw.model-a"]
        for named in (None, 7, ["gw.model-a"], "", "my-router"):  # nothing, or the router itself
            f = _filter(Events())
            f._router_choices[("user-1", "chat-1", "msg-2")] = ("gw.model-b", "")
            meta = {"chat_id": "chat-1", "message_id": "msg-2", "model_id": named}
            assert f._router_choice(USER, meta, ROUTER) == ("gw.model-b", "")
            assert f._router_choice(USER, meta, ROUTER) is None
    assert _lines(caplog) == []


def _unlearned(caplog, **turn):
    """A turn whose outlet's metadata does not name the model that was called."""
    turn.setdefault("names_the_called", False)
    f = _filter(Events())
    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        sent = _turn_models(ROUTER, turn.pop("chosen", _record("gw.model-a")), f, **turn)
    lines = _lines(caplog)
    caplog.clear()
    return sent, lines


def test_a_choice_the_outlet_cannot_find_is_sent_under_the_router_with_one_line(caplog, monkeypatch):
    """An event under an id that has no price is seen (a row at USD 0 and the
    alarm). An event left out is not."""

    def one_line(found):
        sent, lines = found
        assert sent == ["my-router"]
        assert len(lines) == 1 and ROUTER_LINE in lines[0] and "sent under the router's id" in lines[0]

    # no message id: a call that is not a chat's (the handler makes an id for the outlet alone)
    one_line(_unlearned(caplog, message_id=None))
    one_line(_unlearned(caplog, message_id=""))
    # a user the two calls cannot name alike
    one_line(_unlearned(caplog, user={"oauth": {"oidc": {"sub": "sub-abc"}}}))
    # the choice is gone from the metadata before the inlet: the name this stands on
    real_keep = mf.Filter._keep_router_choice

    def inlet_without_the_name(self, user, meta, model):
        real_keep(self, user, {k: v for k, v in (meta or {}).items() if k != mf.ROUTER_CHOICE_KEY}, model)

    monkeypatch.setattr(mf.Filter, "_keep_router_choice", inlet_without_the_name)
    one_line(_unlearned(caplog))
    monkeypatch.setattr(mf.Filter, "_keep_router_choice", real_keep)
    # and the outlet of a turn whose inlet ran in no filter of this process
    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        assert _sent_models("my-router", model=ROUTER, metadata={"chat_id": "chat-1", "message_id": "msg-2"}) == ["my-router"]
        assert _sent_models("my-router", model=ROUTER) == ["my-router"]
        # and a metadata that names the router itself as the model that was called
        assert _sent_models("my-router", model=ROUTER, metadata={"chat_id": "chat-1", "message_id": "msg-2", "model_id": "my-router"}) == ["my-router"]
    assert len(_lines(caplog)) == 3


def test_the_kept_choices_have_an_end_and_the_oldest_goes_first(caplog, monkeypatch):
    monkeypatch.setattr(mf, "ROUTER_CHOICES_KEPT", 2)
    f = _filter(Events())

    async def go():
        for n in range(4):  # turns that never reach their outlet
            await _turn(f, ROUTER, _record(f"gw.model-{n}"), message_id=f"left-{n}", outlet=False)
        assert [key[2] for key in f._router_choices] == ["left-2", "left-3"]

        async def two_more():
            for n in range(2):
                await _turn(f, ROUTER, _record("gw.model-x"), message_id=f"more-{n}", outlet=False)

        await _turn(f, ROUTER, _record("gw.model-a"), between=two_more, names_the_called=False)  # its choice went

    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        asyncio.run(go())
    assert [d["model"] for call in f._events.calls for d in call] == ["my-router"]
    assert len(_lines(caplog)) == 1 and len(f._router_choices) == 2


def test_a_choice_is_used_once_and_the_newest_inlet_is_the_one_kept(caplog):
    f = _filter(Events())

    async def go():
        # the turn is run again before its outlet (a paused turn that resumes): one entry, the newest
        await _turn(f, ROUTER, _record("gw.model-a"), outlet=False)
        await _turn(f, ROUTER, _record("gw.model-b"), names_the_called=False)
        # a second outlet under the same ids has nothing kept
        body = _body(OPENAI)
        body["model"] = "my-router"
        await f.outlet(body, __user__=USER, __metadata__={"chat_id": "chat-1", "message_id": "msg-2"}, __model__=ROUTER)
        await _settle(f)

    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        asyncio.run(go())
    assert [d["model"] for call in f._events.calls for d in call] == ["gw.model-b", "my-router"]
    assert len(_lines(caplog)) == 1


def test_a_model_that_is_no_router_is_sent_as_before_whatever_was_kept_or_named(caplog):
    """The choice and the metadata's `model_id` are used only where the
    outlet's record is a router's, and a turn without one keeps nothing."""
    f = _filter(Events())
    meta = {"chat_id": "chat-1", "message_id": "msg-2", "model_id": "gw.model-c"}
    with caplog.at_level(logging.DEBUG, logger=mf.log.name):
        assert _turn_models(_record("gw.model-a"), f=f) == ["gw.model-a"]
        assert f._router_choices == {}
        f._router_choices[("user-1", "chat-1", "msg-2")] = ("gw.model-b", "")
        assert _turn_models(_record("gw.model-a"), f=f) == ["gw.model-a", "gw.model-a"]
        assert f._router_choices == {}  # taken out all the same
        for record in (None, {}, {"id": "my-router"}, {"owned_by": "Router"}, {"owned_by": ["router"]}, "router",
                       {"id": "my-router", "owned_by": "openai", "router": True}):  # fmt: skip
            f._router_choices[("user-1", "chat-1", "msg-2")] = ("gw.model-b", "")
            assert _sent_models("gw.model-a", model=record, metadata=dict(meta)) == ["gw.model-a"]
        assert _sent_models("gw.model-a", metadata=dict(meta)) == ["gw.model-a"]  # a caller that hands no record
    assert _lines(caplog) == []


def test_the_record_at_the_inlet_is_read_only_where_it_is_the_chosen_models():
    """A record that is not the chosen model's says nothing of its base model."""
    f = _filter(Events())

    async def go():
        for n, record in enumerate([_record("another", base_model_id="gw.model-b"), None, "text", {"id": 7}]):
            meta = {"chat_id": "chat-1", "message_id": f"msg-{n}", "selected_model_id": "gw.model-a"}
            await f.inlet({"model": "gw.model-a"}, __user__=USER, __metadata__=meta, __model__=record)

    asyncio.run(go())
    assert set(f._router_choices.values()) == {("gw.model-a", None)}  # None: not read


@pytest.mark.parametrize(
    "metadata",
    [None, "text", 7, [], {}, {"selected_model_id": None}, {"selected_model_id": 7, "message_id": "m"},
     {"selected_model_id": ["gw.a"], "message_id": "m"}, {"selected_model_id": "", "message_id": "m"},
     {"selected_model_id": "gw.a"}, {"selected_model_id": "gw.a", "message_id": 7},
     {"selected_model_id": "gw.a", "message_id": "m", "chat_id": 7},
     {"selected_model_id": "gw.a", "message_id": ["m"], "chat_id": {"a": 1}}],
)  # fmt: skip
@pytest.mark.parametrize("user", [None, "text", {}, {"id": 7}, {"id": ["user-1"]}, {"id": ""}, USER])
def test_a_turn_the_filter_cannot_read_raises_nothing_and_keeps_nothing(metadata, user, caplog):
    f = _filter(Events())
    body = _body(OPENAI)
    body["model"] = "my-router"

    async def go():
        assert await f.inlet({"model": "gw.a"}, __user__=user, __metadata__=metadata) is not None
        assert f._router_choices == {}
        out = await f.outlet(body, __user__=user if isinstance(user, dict) else None, __metadata__=metadata if isinstance(metadata, dict) else None, __model__=ROUTER)
        await _settle(f)
        return out

    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        assert asyncio.run(go()) is body
    assert [d["model"] for call in f._events.calls for d in call] == ["my-router"]
    assert len(_lines(caplog)) == 1 and ROUTER_LINE in _lines(caplog)[0]


def test_the_choice_is_kept_whatever_becomes_of_the_warning():
    """Before the warning, and not inside its catch: a counter read that
    fails, or no table at all, keeps the choice."""
    meta = {"chat_id": "chat-1", "message_id": "msg-2", "selected_model_id": "gw.model-a"}

    async def emitter(event):
        raise RuntimeError("no socket")

    for f in (_filter(METERING_TABLE=""), _filter()):
        f._read_counter = lambda sub, window: (_ for _ in ()).throw(RuntimeError("no table"))
        asyncio.run(f.inlet({"model": "gw.model-a"}, __user__=USER, __event_emitter__=emitter, __metadata__=dict(meta), __model__=_record("gw.model-a")))
        assert f._router_choices == {("user-1", "chat-1", "msg-2"): ("gw.model-a", "")}


def test_keeping_a_choice_calls_nothing_and_waits_for_nothing():
    """Both halves are plain functions on a dict: no client, no thread, no
    await, so nothing of Open WebUI's loop is held."""
    import inspect

    for half in (mf.Filter._keep_router_choice, mf.Filter._router_choice):
        assert not inspect.iscoroutinefunction(half)
    f = _filter(Events())
    f._client = lambda service: (_ for _ in ()).throw(AssertionError("a client was made"))
    f._events = f._ddb = None
    meta = {"chat_id": "chat-1", "message_id": "msg-2", "selected_model_id": "gw.model-a"}
    assert f._keep_router_choice(USER, meta, _record("gw.model-a")) is None
    assert f._router_choice(USER, meta, ROUTER) == ("gw.model-a", "")
    assert not f._event_pool._threads and not f._snapshot_pool._threads


def test_an_outlet_without_usage_leaves_the_choice_for_the_one_that_has_it(caplog):
    """The choice is taken out where an event is built. An outlet that comes
    with no usage sends nothing and takes nothing; neither does one with no
    bus to send to."""
    f = _filter(Events())

    async def go():
        async def an_outlet_with_no_usage():
            body = {"model": "my-router", "chat_id": "chat-1", "messages": [{"role": "assistant", "id": "msg-2", "content": "…"}]}
            meta = {"chat_id": "chat-1", "message_id": "msg-2"}
            assert await f.outlet(body, __user__=USER, __metadata__=meta, __model__=ROUTER) is body
            bus, f.valves.METERING_BUS = f.valves.METERING_BUS, ""
            assert await f.outlet(_body(OPENAI), __user__=USER, __metadata__=meta, __model__=ROUTER) is not None
            f.valves.METERING_BUS = bus
            assert list(f._router_choices.values()) == [("gw.model-a", "")]

        await _turn(f, ROUTER, _record("gw.model-a"), between=an_outlet_with_no_usage, names_the_called=False)

    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        asyncio.run(go())
    assert [d["model"] for call in f._events.calls for d in call] == ["gw.model-a"]
    assert _lines(caplog) == [] and f._router_choices == {}


def test_a_router_reply_that_counts_no_token_sends_nothing_and_writes_no_line(caplog):
    f = _filter(Events())
    body = _body(OPENAI)
    body["model"] = "my-router"
    body["messages"][-1]["usage"] = {"prompt_tokens": 0, "completion_tokens": 0}
    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        asyncio.run(f.outlet(body, __user__=USER, __metadata__={"chat_id": "chat-1", "message_id": "msg-2"}, __model__=ROUTER))
        asyncio.run(_settle(f))
    assert f._events.calls == [] and _lines(caplog) == []


def test_a_router_is_known_by_its_owner_alone():
    """utils/models.py gives a router `owned_by: "router"`; the flag beside
    it is not what the filter reads."""
    no_flag = {"id": "my-router", "owned_by": "router"}
    assert mf._is_router(no_flag) and mf._is_router(ROUTER)
    assert not mf._is_router({"id": "my-router", "owned_by": "openai", "router": True})
    assert _turn_models({**ROUTER, "router": False}, _record("gw.model-a")) == ["gw.model-a"]


def test_a_turn_without_a_chat_id_is_kept_under_an_empty_one_and_a_turn_run_again_is_the_newest():
    f = _filter(Events())
    for chat_id, message_id in ((None, "msg-1"), ("chat-1", "msg-2"), (None, "msg-1")):
        meta = {"message_id": message_id, "selected_model_id": "gw.model-a"} | ({"chat_id": chat_id} if chat_id else {})
        f._keep_router_choice(USER, meta, None)
    assert list(f._router_choices) == [("user-1", "chat-1", "msg-2"), ("user-1", "", "msg-1")]
    assert f._router_choice(USER, {"chat_id": "", "message_id": "msg-1"}, ROUTER) == ("gw.model-a", None)
    # a chat id that is there and empty of anything (None) is the empty one too
    f._keep_router_choice(USER, {"chat_id": None, "message_id": "msg-3", "selected_model_id": "gw.model-b"}, None)
    assert f._router_choice(USER, {"message_id": "msg-3"}, ROUTER) == ("gw.model-b", None)


def test_a_user_without_an_id_keeps_nothing_and_is_given_nothing():
    """Two people the filter cannot name would share what was kept."""
    meta = {"chat_id": "chat-1", "message_id": "msg-2", "selected_model_id": "gw.model-a"}
    for user in ({"id": ""}, {"id": None}, {}):
        f = _filter(Events())
        f._keep_router_choice(user, dict(meta), None)
        assert f._router_choices == {}
        f._router_choices[("", "chat-1", "msg-2")] = ("gw.model-b", "")
        assert f._router_choice(user, {"chat_id": "chat-1", "message_id": "msg-2"}, ROUTER) is None


def test_the_guide_gives_the_number_of_choices_kept():
    doc = (ROOT / "docs" / "METERING.md").read_text(encoding="utf-8")
    assert mf.ROUTER_CHOICES_KEPT == 4096 and f"up to {mf.ROUTER_CHOICES_KEPT:,} turns" in doc


@pytest.mark.parametrize("half", ["inlet", "outlet", "both"])
def test_a_fault_in_the_keeping_reaches_neither_hook(half, monkeypatch, caplog):
    """Each half has its own catch: the inlet still returns the body and the
    outlet still sends, under the router's id where nothing else names the
    model."""
    f = _filter(Events())
    real = mf._turn_key
    calls = []

    def faulty(user, meta):
        calls.append(1)
        nth = len(calls)  # the inlet's call is the first, the outlet's the second
        if half == "both" or (half == "inlet") == (nth == 1):
            raise RuntimeError("no key")
        return real(user, meta)

    monkeypatch.setattr(mf, "_turn_key", faulty)
    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        assert _turn_models(ROUTER, _record("gw.model-a"), f=f, names_the_called=False) == ["my-router"]
    lines = _lines(caplog)
    assert len(calls) == 2 and len([line for line in lines if ROUTER_LINE in line]) == 1
    assert len([line for line in lines if "(router choice) failed (chat unaffected): RuntimeError" in line]) == (2 if half == "both" else 1)


def test_a_fault_while_the_choice_is_taken_out_leaves_the_routers_id_and_relabels_nothing(caplog):
    """Whatever fails in there, the answer is "not known": the router's id for
    a router, and a reply of another model is its own."""

    class Broken(dict):
        def pop(self, *args):
            raise RuntimeError("no dict")

    f = _filter(Events())
    f._router_choices = Broken({("user-1", "chat-1", "msg-2"): ("gw.model-c", "")})
    meta = {"chat_id": "chat-1", "message_id": "msg-2", "model_id": "gw.model-b"}

    async def go():
        for model in (ROUTER, _record("gw.model-a")):
            body = _body(OPENAI)
            body["model"] = model["id"]
            assert await f.outlet(body, __user__=USER, __metadata__=dict(meta), __model__=model) is body
            await _settle(f)

    with caplog.at_level(logging.WARNING, logger=mf.log.name):
        asyncio.run(go())
    assert [d["model"] for call in f._events.calls for d in call] == ["my-router", "gw.model-a"]
    assert len([line for line in _lines(caplog) if ROUTER_LINE in line]) == 1


def test_the_two_places_that_name_the_filters_version_agree():
    source = (ROOT / "pipe" / "metering_filter.py").read_text(encoding="utf-8")
    assert [line for line in source.splitlines() if line.startswith("version: ")] == [f"version: {mf.__filter_version__}"]
    assert mf.__filter_version__ == "1.6.0"


def test_the_hooks_take_what_they_read_by_the_names_open_webui_gives():
    """Open WebUI passes a filter the parameters its signature names: the
    outlet reads the record and the metadata, the inlet the metadata (the
    choice, for a router)."""
    import inspect

    assert {"__model__", "__metadata__"} <= set(inspect.signature(mf.Filter.outlet).parameters)
    assert "__metadata__" in inspect.signature(mf.Filter.inlet).parameters


# ── neither hook holds the event loop ───────────────────────────────────────


async def _ticks_while(awaitable):
    """Await it beside a ticker; how often the loop ran the ticker meanwhile."""
    ticks = 0
    done = False

    async def ticker():
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0.005)

    task = asyncio.ensure_future(ticker())
    try:
        result = await awaitable
    finally:
        done = True
        await task
    return result, ticks


def test_the_outlet_returns_before_the_bus_answers_and_the_call_is_off_the_loop():
    release = threading.Event()
    events = Events(lambda entries: release.wait(5) and None)
    f = _filter(events)

    async def go():
        loop_thread = threading.current_thread()
        started = time.monotonic()
        await f.outlet(_body(OPENAI), __user__=USER)
        returned_after = time.monotonic() - started
        assert len(f._deliveries) == 1  # still being sent
        _, ticks = await _ticks_while(asyncio.sleep(0.5))
        release.set()
        await _settle(f)
        return returned_after, ticks, loop_thread

    returned_after, ticks, loop_thread = asyncio.run(go())
    assert returned_after < 1
    assert ticks >= 5  # of about 100: the loop ran while put_events was blocked
    assert events.threads and all(t is not loop_thread for t in events.threads)
    assert not f._deliveries


class Table:
    def __init__(self, item=None, block=None, error=None):
        self.item, self.block, self.error = item, block, error
        self.calls = []
        self.threads = []

    def get_item(self, **kwargs):
        self.calls.append(kwargs)
        self.threads.append(threading.current_thread())
        if self.block is not None:
            self.block.wait(5)
        if self.error is not None:
            raise self.error
        return {"Item": self.item} if self.item else {}


def _counter(used, est, soft, hard):
    return {
        "used_usd": {"N": str(used)},
        "est_usd": {"N": str(est)},
        "soft_limit_usd": {"N": str(soft)},
        "hard_limit_usd": {"N": str(hard)},
    }


def _run_inlet(f, times=1, release=None, user=USER):
    """Returns the toasts, the ticker's count, the loop's thread and the
    seconds the turns took. `release` is set before the loop closes, for a
    read the test blocked."""
    notes = []

    async def emitter(event):
        notes.append(event)

    async def go():
        loop_thread = threading.current_thread()
        body = {"model": "m"}
        ticks = 0
        started = time.monotonic()
        try:
            for _ in range(times):
                out, n = await _ticks_while(f.inlet(body, __user__=user, __event_emitter__=emitter))
                assert out is body
                ticks += n
            took = time.monotonic() - started
        finally:
            if release is not None:
                release.set()
        return ticks, loop_thread, took

    ticks, loop_thread, took = asyncio.run(go())
    return notes, ticks, loop_thread, took


def test_the_inlet_reads_the_callers_own_row_off_the_loop_and_warns_once():
    f = _filter()
    f._ddb = Table(_counter(3.5, 0.75, 4, 5))
    notes, _, loop_thread, _ = _run_inlet(f, times=2)
    window = time.strftime("%Y-%m")
    assert [c["Key"] for c in f._ddb.calls] == [{"pk": {"S": f"USE#sub-abc#{window}"}, "sk": {"S": "COUNTER"}}]
    assert f._ddb.threads[0] is not loop_thread
    assert len(notes) == 1  # the second turn is inside the snooze: no read, no toast
    assert notes[0]["type"] == "notification" and "85%" in notes[0]["data"]["content"]


def test_the_inlet_says_nothing_below_the_soft_limit_or_without_a_row():
    for table in (Table(_counter(1, 0, 4, 5)), Table(None)):
        f = _filter()
        f._ddb = table
        notes, *_ = _run_inlet(f)
        assert notes == [] and len(table.calls) == 1


def test_a_negative_estimate_does_not_hold_the_warning_back():
    # A counter an earlier version left below 0 (docs/METERING.md, Counter
    # reset): recorded spend alone decides, as in the gateway's check and the
    # admin API's totals.
    f = _filter()
    f._ddb = Table(_counter(4, -0.5, 4, 5))
    notes, *_ = _run_inlet(f)
    assert len(notes) == 1

    # Below the soft limit on recorded spend, a negative estimate changes nothing.
    f = _filter()
    f._ddb = Table(_counter(3.9, -0.5, 4, 5))
    notes, *_ = _run_inlet(f)
    assert notes == []


def test_the_percentage_with_a_negative_estimate_is_that_of_recorded_spend():
    for used, est, shown in ((4, -0.5, "80%"), (4.5, -2, "90%")):
        f = _filter()
        f._ddb = Table(_counter(used, est, 4, 5))
        notes, *_ = _run_inlet(f)
        assert len(notes) == 1 and shown in notes[0]["data"]["content"]


def test_a_positive_estimate_alone_brings_the_warning():
    f = _filter()
    f._ddb = Table(_counter(3.5, 0.5, 4, 5))
    notes, *_ = _run_inlet(f)
    assert len(notes) == 1 and "80%" in notes[0]["data"]["content"]

    f = _filter()
    f._ddb = Table(_counter(3.5, 0.25, 4, 5))
    notes, *_ = _run_inlet(f)
    assert notes == []


def test_the_inlet_warns_again_after_the_snooze_and_at_100_percent_without_a_hard_limit():
    f = _filter()
    f._ddb = Table(_counter(9, 0, 4, 0))
    notes, *_ = _run_inlet(f, times=2)
    assert len(notes) == 1 and "100%" in notes[0]["data"]["content"]
    f._warned_at["sub-abc"] -= f.valves.WARN_SNOOZE_SECONDS + 1
    notes, *_ = _run_inlet(f)
    assert len(notes) == 1 and len(f._ddb.calls) == 2


def test_the_inlet_reads_nothing_for_a_user_it_cannot_name_or_without_boto3(monkeypatch):
    f = _filter()
    f._ddb = Table(_counter(9, 0, 4, 5))
    notes, *_ = _run_inlet(f, user={"name": "no id, no subject"})
    assert notes == [] and f._ddb.calls == []
    monkeypatch.setattr(mf, "boto3", None)
    notes, *_ = _run_inlet(f)
    assert notes == [] and f._ddb.calls == []


def test_a_table_that_does_not_answer_costs_one_turn_the_timeout_and_the_loop_nothing(caplog):
    block = threading.Event()
    f = _filter(WARN_READ_TIMEOUT_SECONDS=0.5)
    f._ddb = Table(_counter(9, 0, 4, 5), block=block)
    with caplog.at_level(logging.WARNING):
        notes, ticks, _, took = _run_inlet(f, times=3, release=block)
    assert notes == []
    assert ticks >= 5  # of about 100: the loop ran while get_item was blocked
    assert took < 4  # the timeout, not the blocked call's five seconds
    assert len(f._ddb.calls) == 1  # one timeout, not three: the next turns do not read again for a while
    assert sum("inlet failed (chat unaffected)" in r.getMessage() for r in caplog.records) == 1


def test_a_refused_read_is_swallowed_and_not_repeated_at_once(caplog):
    f = _filter()
    f._ddb = Table(error=ClientError("AccessDeniedException", 400))
    with caplog.at_level(logging.WARNING):
        notes, *_ = _run_inlet(f, times=2)
    assert notes == [] and len(f._ddb.calls) == 1
    # and read again once the pause is over
    f._snapshot_retry_at -= mf.SNAPSHOT_RETRY_SECONDS + 1
    f._ddb.error = None
    f._ddb.item = _counter(9, 0, 4, 5)
    notes, *_ = _run_inlet(f)
    assert len(notes) == 1 and len(f._ddb.calls) == 2


# ── retry and the logged drop ───────────────────────────────────────────────


def _three_entries():
    def entry(n):
        return {"Source": "s", "DetailType": "t", "EventBusName": BUS, "Detail": json.dumps({"message_id": n})}

    return [entry("a"), entry("b"), entry("c")]


def test_only_the_refused_entries_are_sent_again(caplog):
    partial = {"FailedEntryCount": 2, "Entries": [{"ErrorCode": "ThrottlingException"}, {"EventId": "1"}, {"ErrorCode": "InternalFailure"}]}
    events = Events(partial, {"FailedEntryCount": 1, "Entries": [{"EventId": "2"}, {"ErrorCode": "InternalFailure"}]})
    f = _filter(events)

    async def go():
        await f._deliver(_three_entries())

    with caplog.at_level(logging.ERROR):
        asyncio.run(go())
    assert [[d["message_id"] for d in call] for call in events.calls] == [["a", "b", "c"], ["a", "c"], ["c"]]
    assert _drops(caplog) == []


def test_only_the_entries_still_refused_are_logged_with_the_entrys_code(caplog):
    refused_b = {"FailedEntryCount": 1, "Entries": [{"EventId": "1"}, {"ErrorCode": "InternalFailure"}, {"EventId": "2"}]}
    events = Events(refused_b, *[{"FailedEntryCount": 1, "Entries": [{"ErrorCode": "ThrottlingException"}]}] * 3)
    f = _filter(events)

    async def go():
        await f._deliver(_three_entries())

    with caplog.at_level(logging.ERROR):
        asyncio.run(go())
    assert [[d["message_id"] for d in call] for call in events.calls] == [["a", "b", "c"], ["b"], ["b"], ["b"]]
    assert _drops(caplog) == [{"reason": "ThrottlingException", "attempts": 4, "detail": {"message_id": "b"}}]


@pytest.mark.parametrize(
    "error, retried",
    [
        (ConnectionError(), True),
        (TimeoutError(), True),
        (ClientError("InternalFailure", 500), True),
        (ClientError("ServiceUnavailable", 503), True),
        (ClientError("ThrottlingException", 400), True),
        (ClientError("TooManyRequestsException", 400), True),
        (ClientError("SomethingElse", 429), True),
        (ClientError("NoStatusInTheAnswer", None), True),
        (ClientError("AccessDeniedException", 400), False),
        (ClientError("ValidationException", 400), False),
        (ClientError("ResourceNotFoundException", 404), False),
        (ClientError("UnrecognizedClientException", 403), False),
        (mf._DeadlinePassed(), False),
    ],
)
def test_which_failures_are_retried(error, retried):
    assert mf._retryable(error) is retried


def test_a_failure_is_retried_with_growing_backoff_and_then_delivered(caplog):
    events = Events(ConnectionError("no route"), ClientError("ThrottlingException", 400), ClientError("InternalFailure", 500))
    f = _filter(events)
    with caplog.at_level(logging.ERROR):
        _run_outlet(f, _body(OPENAI))
    assert len(events.calls) == 4
    assert all(call == events.calls[0] for call in events.calls)  # the same event each time
    assert len(f.slept) == 3
    for n, slept in enumerate(f.slept):
        full = mf.BACKOFF_BASE_SECONDS * 2**n
        assert full / 2 <= slept <= full
    assert _drops(caplog) == []


def test_an_event_still_refused_is_logged_whole_on_one_line(caplog):
    events = Events(*[ClientError("InternalFailure", 500)] * 10)
    f = _filter(events)
    with caplog.at_level(logging.ERROR):
        _run_outlet(f, _body({**OPENAI, "id": "resp-1"}))
    assert len(events.calls) == f.valves.USAGE_EVENT_ATTEMPTS == 4
    (record,) = [r for r in caplog.records if r.getMessage().startswith(mf.DROP_MARKER)]
    line = record.getMessage()
    assert record.levelno == logging.ERROR and "\n" not in line
    (drop,) = _drops(caplog)
    assert drop == {"reason": "InternalFailure", "attempts": 4, "detail": events.calls[0][0]}
    # ids, group names, the model and token counts: nothing a person wrote
    assert set(drop["detail"]) == {
        "sub", "user_id", "groups", "model", "lane", "chat_id", "message_id", "response_id",
        "input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens", "usage_scope", "source", "ts",
    }  # fmt: skip
    for private in ("THE PROMPT TEXT", "THE REPLY TEXT", "person@example.com", "A Person", "must not carry"):
        assert private not in line


def test_a_refusal_the_service_would_repeat_is_not_retried(caplog):
    for error in (ClientError("AccessDeniedException", 400), ClientError("ResourceNotFoundException", 404)):
        caplog.clear()
        events = Events(error, error)
        f = _filter(events)
        with caplog.at_level(logging.ERROR):
            _run_outlet(f, _body(OPENAI))
        assert len(events.calls) == 1 and f.slept == []
        (drop,) = _drops(caplog)
        assert (drop["reason"], drop["attempts"]) == (error.response["Error"]["Code"], 1)


def test_a_failed_count_with_no_entry_to_match_is_retried_whole(caplog):
    events = Events({"FailedEntryCount": 1, "Entries": []}, {"FailedEntryCount": 1})
    f = _filter(events, USAGE_EVENT_ATTEMPTS=2)
    with caplog.at_level(logging.ERROR):
        _run_outlet(f, _body(OPENAI))
    assert len(events.calls) == 2
    assert [(d["reason"], d["attempts"]) for d in _drops(caplog)] == [("FailedEntry", 2)]


def test_no_attempt_starts_after_the_deadline(caplog):
    events = Events(*[ConnectionError()] * 10)
    f = _filter(events, USAGE_EVENT_DEADLINE_SECONDS=0.2, USAGE_EVENT_ATTEMPTS=50)
    with caplog.at_level(logging.ERROR):
        _run_outlet(f, _body(OPENAI))
    # the first backoff is at least 0.25 s: it would end past the deadline
    assert len(events.calls) == 1 and f.slept == []
    assert [(d["reason"], d["attempts"]) for d in _drops(caplog)] == [("ConnectionError", 1)]


def test_the_backoff_stops_doubling_at_its_cap(caplog):
    events = Events(*[ConnectionError()] * 20)
    f = _filter(events, USAGE_EVENT_ATTEMPTS=8, USAGE_EVENT_DEADLINE_SECONDS=10**6)
    _run_outlet(f, _body(OPENAI))
    assert len(f.slept) == 7 and len(events.calls) == 8
    assert all(slept <= mf.BACKOFF_CAP_SECONDS for slept in f.slept)
    assert all(mf.BACKOFF_CAP_SECONDS / 2 <= slept for slept in f.slept[5:])  # 16 s and 32 s uncapped


def test_the_deadline_ends_a_retry_that_has_attempts_left(caplog):
    events = Events(*[ConnectionError()] * 20)
    f = _filter(events, USAGE_EVENT_ATTEMPTS=50, USAGE_EVENT_DEADLINE_SECONDS=3)
    with caplog.at_level(logging.ERROR):
        _run_outlet(f, _body(OPENAI))
    # waits of at most 0.5, 1 and 2 s: the fourth, at least 2 s, would end past 3 s
    assert 2 <= len(events.calls) <= 4 and len(f.slept) == len(events.calls) - 1
    assert sum(f.slept) < 3
    assert [(d["reason"], d["attempts"]) for d in _drops(caplog)] == [("ConnectionError", len(events.calls))]


def test_a_send_that_waited_for_a_thread_past_its_deadline_is_not_made(caplog):
    events = Events()
    f = _filter(events, USAGE_EVENT_DEADLINE_SECONDS=20)
    pool = f._event_pool

    class BusyPool:
        def submit(self, fn, *args):
            f.clock += 21  # the send waits for a thread until its deadline is behind it
            return pool.submit(fn, *args)

    f._event_pool = BusyPool()

    async def go():
        await f.outlet(_body(OPENAI), __user__=USER)
        await _settle(f)

    with caplog.at_level(logging.ERROR):
        asyncio.run(go())
    assert events.calls == []
    assert [(d["reason"], d["attempts"]) for d in _drops(caplog)] == [("Deadline", 1)]


def test_the_retry_is_bounded_by_the_shipped_numbers():
    """The waits between the shipped attempts fit inside the shipped deadline,
    and the deadline plus one call's timeouts is half a minute at most."""
    f = mf.Filter()
    worst = sum(min(mf.BACKOFF_CAP_SECONDS, mf.BACKOFF_BASE_SECONDS * 2**n) for n in range(f.valves.USAGE_EVENT_ATTEMPTS - 1))
    assert worst < f.valves.USAGE_EVENT_DEADLINE_SECONDS
    per_call = mf.CONNECT_TIMEOUT_SECONDS + mf.READ_TIMEOUT_SECONDS
    assert f.valves.USAGE_EVENT_DEADLINE_SECONDS + per_call <= 30


def test_a_delivery_cancelled_while_it_waits_logs_what_it_held(caplog):
    events = Events(*[ConnectionError()] * 10)
    f = _filter(events)
    waiting = asyncio.Event()

    async def sleep_until_cancelled(seconds):
        waiting.set()
        await asyncio.sleep(60)

    f._sleep = sleep_until_cancelled

    async def go():
        await f.outlet(_body(OPENAI), __user__=USER)
        (task,) = f._deliveries
        await asyncio.wait_for(waiting.wait(), 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return task

    with caplog.at_level(logging.ERROR):
        task = asyncio.run(go())
    assert task.cancelled()
    (drop,) = _drops(caplog)
    assert (drop["reason"], drop["attempts"], drop["detail"]) == ("Cancelled", 1, events.calls[0][0])


def test_a_delivery_cancelled_while_the_bus_has_the_call_logs_what_it_held(caplog):
    release = threading.Event()
    called = threading.Event()
    events = Events(lambda entries: (called.set(), release.wait(5)) and None)
    f = _filter(events)

    async def go():
        await f.outlet(_body(OPENAI), __user__=USER)
        (task,) = f._deliveries
        await asyncio.get_running_loop().run_in_executor(None, called.wait, 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        release.set()
        return task

    with caplog.at_level(logging.ERROR):
        task = asyncio.run(go())
    assert task.cancelled()
    assert [(d["reason"], d["attempts"]) for d in _drops(caplog)] == [("Cancelled", 1)]


def test_an_event_no_task_could_be_made_for_is_logged(caplog, monkeypatch):
    f = _filter()

    class NoTasks:
        def create_task(self, coro):
            raise RuntimeError("the loop is closing")

    async def go():
        monkeypatch.setattr(mf.asyncio, "get_running_loop", lambda: NoTasks())
        try:
            return await f.outlet(_body(OPENAI), __user__=USER)
        finally:
            monkeypatch.undo()

    with caplog.at_level(logging.ERROR):
        out = asyncio.run(go())
    assert out["chat_id"] == "chat-1" and not f._deliveries
    assert [(d["reason"], d["attempts"], d["detail"]["message_id"]) for d in _drops(caplog)] == [("RuntimeError", 0, "msg-2")]


def test_a_detail_that_cannot_be_read_back_is_logged_as_such(caplog):
    with caplog.at_level(logging.ERROR):
        mf.Filter._log_dropped([{"Detail": "not json"}], "x", 1)
    assert [r.getMessage() for r in caplog.records] == [
        "metering_filter: a dropped usage event could not be logged: JSONDecodeError"
    ]


def test_the_groups_are_the_names_open_webui_holds_for_the_user(monkeypatch):
    asked = []

    class Groups:
        @staticmethod
        async def get_groups_by_member_id(user_id):
            asked.append(user_id)
            return [types.SimpleNamespace(name="power-users"), types.SimpleNamespace(name="team-a")]

    package = types.ModuleType("open_webui")
    models = types.ModuleType("open_webui.models")
    groups = types.ModuleType("open_webui.models.groups")
    groups.Groups = Groups
    for name, module in (("open_webui", package), ("open_webui.models", models), ("open_webui.models.groups", groups)):
        monkeypatch.setitem(sys.modules, name, module)
    events = Events()
    _run_outlet(_filter(events), _body(OPENAI))
    assert asked == ["user-1"]
    assert events.calls[0][0]["groups"] == ["power-users", "team-a"]


def test_nothing_is_sent_without_boto3(monkeypatch):
    monkeypatch.setattr(mf, "boto3", None)
    f = _filter()
    out = _run_outlet(f, _body(OPENAI))
    assert out["chat_id"] == "chat-1" and f._events.calls == [] and not f._deliveries


def test_past_the_backlog_an_event_is_logged_not_queued(caplog, monkeypatch):
    monkeypatch.setattr(mf, "MAX_PENDING_DELIVERIES", 1)
    release = threading.Event()
    events = Events(lambda entries: release.wait(5) and None)
    f = _filter(events)

    async def go():
        await f.outlet(_body(OPENAI), __user__=USER)
        await f.outlet(_body(ANTHROPIC, id="msg-3"), __user__=USER)
        held = len(f._deliveries)
        release.set()
        await _settle(f)
        return held

    with caplog.at_level(logging.ERROR):
        held = asyncio.run(go())
    assert held == 1 and len(events.calls) == 1
    (drop,) = _drops(caplog)
    assert (drop["reason"], drop["attempts"], drop["detail"]["message_id"]) == ("Backlog", 0, "msg-3")


def test_a_valve_that_is_no_number_drops_with_a_line_and_raises_nothing(caplog):
    events = Events()
    f = _filter(events, USAGE_EVENT_ATTEMPTS="many")
    with caplog.at_level(logging.ERROR):
        _run_outlet(f, _body(OPENAI))
    assert events.calls == []
    assert [(d["reason"], d["attempts"]) for d in _drops(caplog)] == [("ValueError", 0)]


# ── the client and the doc ──────────────────────────────────────────────────


def test_the_clients_make_one_short_attempt():
    f = mf.Filter()
    for client in (f._events_client(), f._ddb_client()):
        config = client.meta.config
        assert (config.connect_timeout, config.read_timeout) == (mf.CONNECT_TIMEOUT_SECONDS, mf.READ_TIMEOUT_SECONDS)
        assert config.retries["total_max_attempts"] == 1


def test_the_docs_replay_sends_what_the_filter_logged(caplog, tmp_path, monkeypatch):
    """Runs the script of docs/METERING.md on lines the filter wrote, as
    CloudWatch Logs returns them, with `aws events put-events` replaced."""
    doc = (ROOT / "docs" / "METERING.md").read_text()
    section = doc.split("### Send a dropped usage event again", 1)[1].split("\n### ", 1)[0]
    assert f"'\"{mf.DROP_MARKER}\"'" in section  # the log filter pattern
    assert mf.__filter_version__ in section
    script = section.split("<<'REPLAY'\n", 1)[1].split("\nREPLAY\n", 1)[0]

    events = Events(*[ClientError("InternalFailure", 500)] * 48)
    f = _filter(events)

    async def go():
        for n in range(12):
            await f.outlet(_body(OPENAI, id=f"msg-{n}"), __user__=USER)
        await _settle(f)

    with caplog.at_level(logging.ERROR):
        asyncio.run(go())
    written = [r.getMessage() for r in caplog.records if r.getMessage().startswith(mf.DROP_MARKER)]
    sent = [detail for call in events.calls for detail in call]
    assert len(written) == 12
    lines = [f"2026-01-01 00:00:00.000 | ERROR    | function_metering:_log_dropped:1 - {line}" for line in written]
    lines[3] += ' - {"trace_id": "abc"}'  # a log format that puts more after the message
    lines.append("an unrelated line that says METERING_USAGE_DROP and no more")
    lines.append('{"message": "METERING_USAGE_DROP {\\"attempts\\":4}"}')  # LOG_FORMAT=json
    (tmp_path / "dropped.json").write_text(json.dumps(lines))

    batches = []

    def fake_run(command, **kwargs):
        assert command[:4] == ["aws", "events", "put-events", "--entries"]
        batches.append(json.loads(command[4]))
        return types.SimpleNamespace(stdout=json.dumps({"FailedEntryCount": 0, "Entries": []}))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["-", BUS])
    exec(compile(script, "docs/METERING.md replay", "exec"), {"__name__": "__main__"})

    assert [len(batch) for batch in batches] == [10, 2]  # PutEvents takes ten
    entries = [entry for batch in batches for entry in batch]
    assert {(e["EventBusName"], e["Source"], e["DetailType"]) for e in entries} == {(BUS, mf.EVENT_SOURCE, mf.EVENT_DETAIL_TYPE)}
    replayed = [json.loads(e["Detail"]) for e in entries]
    assert sorted(d["message_id"] for d in replayed) == sorted(f"msg-{n}" for n in range(12))
    assert all(d in sent for d in replayed)  # each is a detail the filter sent, unchanged
