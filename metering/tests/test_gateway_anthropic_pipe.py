# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""pipe/gateway_anthropic_pipe.py: the usage it hands Open WebUI for a Messages
answer, whole and streamed, and what the metering filter makes of it. The
gateway is a double; nothing here opens a connection."""

import asyncio
import importlib.util
import json
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load(name):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "pipe" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_pipe():
    # aiohttp is Open WebUI's own and not a test requirement: the module is
    # loaded with a stand-in, and each test gives it the session it answers with.
    stand_in = "aiohttp" not in sys.modules
    if stand_in:
        sys.modules["aiohttp"] = types.ModuleType("aiohttp")
    try:
        return _load("gateway_anthropic_pipe")
    finally:
        if stand_in:
            del sys.modules["aiohttp"]


gp = _load_pipe()
mf = _load("metering_filter")


class _Response:
    status = 200

    def __init__(self, answer=None, events=()):
        self.answer = answer
        self.lines = [f"data: {json.dumps(e)}\n".encode() for e in events]

    async def json(self):
        return self.answer

    @property
    def content(self):
        async def lines():
            for line in self.lines:
                yield line

        return lines()


def _pipe(monkeypatch, response, **valves):
    class Session:
        def __init__(self, **kwargs):
            pass

        async def post(self, url, data=None, headers=None):
            return response

        async def close(self):
            pass

    monkeypatch.setattr(gp, "aiohttp", types.SimpleNamespace(ClientSession=Session, ClientTimeout=lambda **k: None))
    pipe = gp.Pipe()
    pipe.valves.GATEWAY_INFERENCE_URL = "https://gateway.example.com"
    for name, value in valves.items():
        setattr(pipe.valves, name, value)

    async def bearer(user, request):
        return "a-token"

    monkeypatch.setattr(pipe, "_user_bearer", bearer)
    return pipe


BODY = {"model": "gateway_anthropic.anthropic.claude-sonnet-5", "messages": [{"role": "user", "content": "hello"}]}


def _answer(pipe, stream):
    async def go():
        out = await pipe.pipe({**BODY, "stream": stream}, __user__={}, __request__=object())
        if not stream:
            return out
        return [chunk async for chunk in out]

    return asyncio.run(go())


def _stream_usage(pipe):
    return [chunk["usage"] for chunk in _answer(pipe, True) if "usage" in chunk]


def _whole(inp, out, read=0, written=0):
    return {
        "prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out,
        "input_tokens": inp, "output_tokens": out,
        "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": written},
    }  # fmt: skip


# The Messages API counts cache reads and cache writes beside input_tokens.
CACHED = {"input_tokens": 20, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80, "output_tokens": 7}


@pytest.mark.parametrize(
    "usage, expected",
    [
        (CACHED, _whole(1000, 7, read=900, written=80)),
        ({"input_tokens": 20, "output_tokens": 7}, _whole(20, 7)),
        ({"input_tokens": 20, "output_tokens": 7, "cache_read_input_tokens": None,
          "cache_creation_input_tokens": 0}, _whole(20, 7)),
        ({}, _whole(0, 0)),
    ],
)  # fmt: skip
def test_an_answer_that_is_not_streamed_reports_the_whole_input_with_its_cache_counts_inside(
    monkeypatch, usage, expected
):
    answer = {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": usage}
    out = _answer(_pipe(monkeypatch, _Response(answer=answer)), False)
    assert out["usage"] == expected


def _events(start_usage, delta_usage):
    return [
        {"type": "message_start", "message": {"usage": start_usage}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": delta_usage},
        {"type": "message_stop"},
    ]


@pytest.mark.parametrize(
    "start, delta, expected",
    [
        # the input side is in message_start only
        ({"input_tokens": 20, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80, "output_tokens": 1},
         {"output_tokens": 7}, _whole(1000, 7, read=900, written=80)),
        # message_delta holds it too: the later count of each is the one sent
        ({"input_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 1},
         {"input_tokens": 25, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80, "output_tokens": 7},
         _whole(1005, 7, read=900, written=80)),
        # it holds one of them: the others stay message_start's
        ({"input_tokens": 20, "cache_read_input_tokens": 900, "output_tokens": 1},
         {"cache_creation_input_tokens": 80, "output_tokens": 7}, _whole(1000, 7, read=900, written=80)),
        # a count message_delta leaves empty does not take message_start's away
        ({"input_tokens": 20, "cache_read_input_tokens": 900, "output_tokens": 1},
         {"input_tokens": None, "cache_read_input_tokens": None, "output_tokens": 7}, _whole(920, 7, read=900)),
        ({"input_tokens": 20, "output_tokens": 1}, {"output_tokens": 7}, _whole(20, 7)),
    ],
)  # fmt: skip
def test_a_streamed_answer_reports_the_counts_of_message_delta_and_otherwise_of_message_start(
    monkeypatch, start, delta, expected
):
    assert _stream_usage(_pipe(monkeypatch, _Response(events=_events(start, delta)))) == [expected]


def test_a_stream_without_a_message_start_reports_what_message_delta_holds(monkeypatch):
    events = _events({}, {"input_tokens": 5, "output_tokens": 7})[1:]
    assert _stream_usage(_pipe(monkeypatch, _Response(events=events))) == [_whole(5, 7)]


def test_no_usage_is_sent_with_the_valve_off(monkeypatch):
    pipe = _pipe(monkeypatch, _Response(events=_events(CACHED, {"output_tokens": 7})), EMIT_USAGE=False)
    assert _stream_usage(pipe) == []


@pytest.mark.parametrize("stream", [False, True])
def test_the_metering_filter_reads_the_pipes_usage_as_one_whole_input(monkeypatch, stream):
    """What the pipe reports is what the filter sends: the input once, with
    the reads and the writes inside it."""
    if stream:
        (usage,) = _stream_usage(_pipe(monkeypatch, _Response(events=_events(CACHED, {"output_tokens": 7}))))
    else:
        usage = _answer(_pipe(monkeypatch, _Response(answer={"content": [], "usage": CACHED})), False)["usage"]
    assert mf._input_counts(usage) == (1000, 900, 80)
