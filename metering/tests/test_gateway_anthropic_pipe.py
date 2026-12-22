# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""pipe/gateway_anthropic_pipe.py: the usage it hands Open WebUI for a Messages
answer, whole and streamed, and what the metering filter makes of it. The
gateway is a double; nothing here opens a connection."""

import asyncio
import importlib.util
import json
import logging
import pathlib
import re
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

    async def text(self):
        return json.dumps(self.answer)

    def close(self):
        pass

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


# ── a chat that is cancelled, a 200 that is no reply, an error event inside
#    a stream. The gateway here counts its open sessions and the answers
#    that were let go of. ─────────────────────────────────────────────────

GATEWAY_URL = "https://gateway.example.com"
NOT_A_REPLY = "Claude gateway error 200: the answer was not a reply of the Messages API."
# Nothing of where the request went.
NOTHING_OF_THE_ADDRESS = re.compile(r"https?:|example\.com|amazonaws|arn:|\d{12}")


def _client_errors(connection_timeout=True):
    """aiohttp's error classes that a request can end in before any answer,
    each on the classes it has in aiohttp 3.14.5 (the HTTP client is Open
    WebUI's own and not a test requirement). Without `connection_timeout`,
    as an aiohttp from before that class had it."""

    class ClientError(Exception): ...
    class ClientConnectionError(ClientError): ...
    class ClientOSError(ClientConnectionError, OSError): ...
    class ClientConnectorError(ClientOSError): ...
    class ClientConnectorDNSError(ClientConnectorError): ...
    class ClientSSLError(ClientConnectorError): ...
    class ClientConnectorSSLError(ClientSSLError): ...
    class ServerConnectionError(ClientConnectionError): ...
    class ServerDisconnectedError(ServerConnectionError): ...
    class ServerTimeoutError(ServerConnectionError, asyncio.TimeoutError): ...
    class ConnectionTimeoutError(ServerTimeoutError): ...
    class InvalidURL(ClientError, ValueError): ...

    found = {name: value for name, value in locals().items() if isinstance(value, type)}
    if not connection_timeout:
        del found["ConnectionTimeoutError"]
    return types.SimpleNamespace(**found)


class _Gateway:
    def __init__(self):
        self.client_errors = _client_errors()
        self.no_answer = None  # of a POST's address, the error the client raises in place of any answer
        self.answer = None  # a whole answer: an object, or the body's text as it is
        self.lines = []  # the lines of a streamed answer
        self.hang = False  # a POST is read and never answered
        self.stall = False  # a streamed answer's lines are sent and no more comes
        self.stalled = False
        self.posts = []
        self.open = 0  # sessions made and not closed
        self.let_go = 0  # answers that were closed

    def events(self, events):
        self.lines = [f"data: {json.dumps(e)}\n".encode() for e in events]

    def aiohttp(self):
        gateway = self

        class Response:
            status = 200

            def __init__(self, url):
                self.url = url

            async def json(self):
                # As aiohttp's ContentTypeError reads: it names the request's address.
                raise ValueError(f"200, message='Attempt to decode JSON with unexpected mimetype: text/html', url='{self.url}'")

            async def text(self):
                return gateway.answer if isinstance(gateway.answer, str) else json.dumps(gateway.answer)

            def close(self):
                gateway.let_go += 1

            @property
            def content(self):
                async def lines():
                    for line in gateway.lines:
                        yield line
                    if gateway.stall:
                        gateway.stalled = True
                        await asyncio.Event().wait()

                return lines()

        class Session:
            def __init__(self, **kwargs):
                gateway.open += 1

            async def post(self, url, data=None, headers=None):
                gateway.posts.append(url)
                if gateway.no_answer:
                    raise gateway.no_answer(url)
                if gateway.hang:
                    await asyncio.Event().wait()
                return Response(url)

            async def close(self):
                gateway.open -= 1

        return types.SimpleNamespace(ClientSession=Session, ClientTimeout=lambda **k: None, **vars(gateway.client_errors))


@pytest.fixture
def gateway(monkeypatch):
    gateway = _Gateway()
    monkeypatch.setattr(gp, "aiohttp", gateway.aiohttp())
    return gateway


def _claude(monkeypatch):
    pipe = gp.Pipe()
    pipe.valves.GATEWAY_INFERENCE_URL = GATEWAY_URL

    async def bearer(user, request):
        return "a-token"

    monkeypatch.setattr(pipe, "_user_bearer", bearer)
    return pipe


def _call(pipe, stream):
    return pipe.pipe({**BODY, "stream": stream}, __user__={}, __request__=object())


async def _cancel(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _said(chunks):
    return "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if c["choices"])


@pytest.mark.parametrize("stream", [False, True])
def test_a_chat_cancelled_before_the_gateway_s_first_byte_leaves_no_session_open(monkeypatch, gateway, stream):
    gateway.hang = True

    async def go():
        task = asyncio.ensure_future(_call(_claude(monkeypatch), stream))
        while not gateway.posts:
            await asyncio.sleep(0)
        assert gateway.open == 1
        await _cancel(task)

    asyncio.run(go())
    assert gateway.open == 0


def test_a_stream_whose_reader_stops_lets_go_of_the_answer_and_closes_the_session(monkeypatch, gateway):
    gateway.events(_events(CACHED, {"output_tokens": 7}))
    gateway.stall = True

    async def go():
        chunks = await _call(_claude(monkeypatch), True)
        assert [(await chunks.__anext__())["choices"][0]["delta"].get("content") for _ in range(2)] == ["", "hi"]
        assert gateway.open == 1
        await chunks.aclose()

    asyncio.run(go())
    assert (gateway.open, gateway.let_go) == (0, 1)


def test_a_stream_whose_reader_is_cancelled_lets_go_of_the_answer_and_closes_the_session(monkeypatch, gateway):
    gateway.events(_events(CACHED, {"output_tokens": 7}))
    gateway.stall = True

    async def go():
        read = []

        async def reader():
            async for chunk in await _call(_claude(monkeypatch), True):
                read.append(chunk)

        task = asyncio.ensure_future(reader())
        while not gateway.stalled:  # every line the gateway had was read
            await asyncio.sleep(0)
        assert _said(read) == "hi" and gateway.open == 1
        await _cancel(task)

    asyncio.run(go())
    assert (gateway.open, gateway.let_go) == (0, 1)


def test_a_stream_read_to_its_end_lets_go_of_the_answer_and_closes_the_session(monkeypatch, gateway):
    gateway.events(_events(CACHED, {"output_tokens": 7}))
    assert _said(_answer(_claude(monkeypatch), True)) == "hi"
    assert (gateway.open, gateway.let_go) == (0, 1)


@pytest.mark.parametrize(
    "answer",
    [
        "<html><body>503 Service Unavailable</body></html>",  # not JSON
        '{"content": [',  # JSON that ends early
        ["not", "an", "answer"],
        {"message": "no model answered"},  # JSON with no content
        {"content": "hi"},  # content that is no list of blocks
        {"content": ["hi", 5]},
    ],
)
def test_a_200_that_is_no_reply_is_the_pipe_s_sentence_with_no_address_and_its_start_is_logged(
    monkeypatch, gateway, caplog, answer
):
    gateway.answer = answer
    with caplog.at_level(logging.INFO), pytest.raises(Exception) as raised:
        _answer(_claude(monkeypatch), False)
    assert str(raised.value) == NOT_A_REPLY
    assert not NOTHING_OF_THE_ADDRESS.search(str(raised.value))
    assert gateway.open == 0
    # The request did go to the address that must not be shown.
    assert gateway.posts == [f"{GATEWAY_URL}/v1/messages"]
    [line] = [r.getMessage() for r in caplog.records if "no reply of the Messages API" in r.getMessage()]
    assert line.startswith("gateway_anthropic: the gateway answered 200 with no reply of the Messages API: ")
    assert (answer if isinstance(answer, str) else json.dumps(answer)) in line
    assert "a-token" not in caplog.text


def test_a_long_200_that_is_no_reply_is_logged_in_part(monkeypatch, gateway, caplog):
    gateway.answer = "x" * 9000
    with caplog.at_level(logging.INFO), pytest.raises(Exception, match="error 200: the answer was not a reply"):
        _answer(_claude(monkeypatch), False)
    [line] = [r.getMessage() for r in caplog.records if "no reply of the Messages API" in r.getMessage()]
    assert 4000 < len(line) < 4200


def test_an_answer_whose_body_does_not_come_whole_is_the_client_s_error_and_no_session_stays_open(monkeypatch, gateway):
    class Broken(Exception):
        pass

    async def broken(self):
        raise Broken("the body ended early")

    pipe = _claude(monkeypatch)
    session = gp.aiohttp.ClientSession
    post = session.post

    async def post_then_break(self, url, data=None, headers=None):
        resp = await post(self, url, data=data, headers=headers)
        monkeypatch.setattr(type(resp), "text", broken)
        return resp

    monkeypatch.setattr(session, "post", post_then_break)
    with pytest.raises(Broken, match="the body ended early"):
        _answer(pipe, False)
    assert gateway.open == 0


@pytest.mark.parametrize(
    "lines",
    [
        [b"<html><body>503 Service Unavailable</body></html>\n"],
        [b'{"content": [{"type": "text", "text": "an answer that is whole where a stream was asked for"}]}\n'],
        [b"data: [DONE]\n", b"data: 5\n", b'data: "text"\n', b"\n"],
        # Objects that are no event of the Messages API: none has a `type`.
        [b'data: {"message": "Internal server error"}\n', b'data: {"type": 5}\n'],
        [],
    ],
)
def test_a_streamed_200_with_no_event_in_it_is_the_pipe_s_sentence_and_its_start_is_logged(
    monkeypatch, gateway, caplog, lines
):
    gateway.lines = lines
    with caplog.at_level(logging.INFO):
        chunks = _answer(_claude(monkeypatch), True)
    assert [c["choices"][0]["delta"].get("content") for c in chunks] == ["", NOT_A_REPLY]
    assert (gateway.open, gateway.let_go) == (0, 1)
    [line] = [r.getMessage() for r in caplog.records if "no event of the Messages API" in r.getMessage()]
    assert line.startswith("gateway_anthropic: the gateway answered 200 with no event of the Messages API: ")
    for sent in lines:
        assert sent.decode().strip() in line


EVENTS = _events(CACHED, {"output_tokens": 7})
ERROR_EVENT = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded at https://gateway.example.com"}}
CUT_OFF = "The reply was cut off: the gateway reported an error while it was being written"


@pytest.mark.parametrize(
    "before, error, reads",
    [
        (EVENTS[:2], ERROR_EVENT, f"hi\n\n{CUT_OFF} (overloaded_error)."),
        ([], ERROR_EVENT, f"{CUT_OFF} (overloaded_error)."),
        (EVENTS[:1], ERROR_EVENT, f"{CUT_OFF} (overloaded_error)."),
        # A kind that is not one plain word is not shown: it is the gateway's text, as the message is.
        (EVENTS[:2], {"type": "error", "error": {"type": "see https://gateway.example.com", "message": "no"}},
         f"hi\n\n{CUT_OFF}."),
        (EVENTS[:2], {"type": "error", "error": "a limit of https://gateway.example.com"}, f"hi\n\n{CUT_OFF}."),
    ],
)  # fmt: skip
def test_an_error_event_inside_a_stream_is_the_text_so_far_then_the_pipe_s_sentence_and_the_event_is_logged(
    monkeypatch, gateway, caplog, before, error, reads
):
    # What follows the error event is not read.
    gateway.events(before + [error] + EVENTS[1:])
    with caplog.at_level(logging.INFO):
        chunks = _answer(_claude(monkeypatch), True)
    assert _said(chunks) == reads
    assert not NOTHING_OF_THE_ADDRESS.search(_said(chunks))
    assert not any("usage" in c for c in chunks) and not any(c["choices"][0]["finish_reason"] for c in chunks)
    assert (gateway.open, gateway.let_go) == (0, 1)
    [line] = [r.getMessage() for r in caplog.records if "cut off" in r.getMessage()]
    assert line == f"gateway_anthropic: the reply was cut off by an error event: data: {json.dumps(error)}"


# ── A request that gets no answer: the pipe's own sentence, with nothing of
#    the HTTP client's error, whose text names where the request went. ─────

NOT_REACHED = "Claude gateway error: the gateway could not be reached."
NOT_IN_TIME = "Claude gateway error: the gateway did not answer in time."
FAILED = "Claude gateway error: the request to the gateway failed."


def _host(url):
    return url.split("/")[2]


# The first six with the client's text as aiohttp 3.14.5 gave it against local listeners.
NO_ANSWER = {
    "nothing listens on the port": (
        lambda e, url: e.ClientConnectorError(f"Cannot connect to host {_host(url)}:443 ssl:default [Connect call failed ('192.0.2.1', 443)]"),
        NOT_REACHED,
    ),
    "the name does not resolve": (
        lambda e, url: e.ClientConnectorDNSError(f"Cannot connect to host {_host(url)}:443 ssl:default [Name or service not known]"),
        NOT_REACHED,
    ),
    # The one whose text is the whole address.
    "connect timeout": (lambda e, url: e.ConnectionTimeoutError(f"Connection timeout to host {url}"), NOT_REACHED),
    "TLS fails": (
        lambda e, url: e.ClientConnectorSSLError(
            f"Cannot connect to host {_host(url)}:443 ssl:default [[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:992)]"
        ),
        NOT_REACHED,
    ),
    # No text at all: Open WebUI shows its own "Error submitting message" for it.
    "connected, no answer in time": (lambda e, url: asyncio.TimeoutError(), NOT_IN_TIME),
    "the server closes at once": (lambda e, url: e.ServerDisconnectedError("Server disconnected"), FAILED),
    # Not measured, and the text is made up: a timeout of the client's that is not the connection's.
    "a timeout of the server's that is not of the connection": (
        lambda e, url: e.ServerTimeoutError(f"Timeout on reading data from socket of {url}"),
        NOT_IN_TIME,
    ),
    # A connection that was made and then lost is not one that could not be made.
    "the connection is reset": (lambda e, url: e.ClientOSError(104, "Connection reset by peer"), FAILED),
    "any other error of the client's": (lambda e, url: e.InvalidURL(url), FAILED),
}
NOTHING_OF_WHERE_IT_WENT = re.compile(r"https?:|amazonaws|example\.com|us-east-1|arn:|\d{12}|:\d|/|192\.0\.2\.1|Cannot connect|ssl")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", NO_ANSWER)
def test_a_post_that_gets_no_answer_is_the_pipe_s_sentence_with_nothing_of_the_address_and_the_error_is_logged(
    monkeypatch, gateway, caplog, case, stream
):
    error, sentence = NO_ANSWER[case]
    raised_by_the_client = []

    def no_answer(url):
        raised_by_the_client.append(error(gateway.client_errors, url))
        return raised_by_the_client[-1]

    gateway.no_answer = no_answer
    with caplog.at_level(logging.INFO), pytest.raises(Exception) as raised:
        asyncio.run(_call(_claude(monkeypatch), stream))
    assert type(raised.value) is Exception
    assert str(raised.value) == sentence
    assert not NOTHING_OF_WHERE_IT_WENT.search(str(raised.value))
    # Nor does the chat's error hold the client's, for a caller that prints an error with what led to it.
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert gateway.open == 0
    # The request did go to the address that must not be shown.
    assert gateway.posts == [f"{GATEWAY_URL}/v1/messages"]
    [theirs] = raised_by_the_client
    [record] = [r for r in caplog.records if "got no answer" in r.getMessage()]
    assert record.getMessage() == f"gateway_anthropic: the request got no answer: {type(theirs).__name__}: {theirs}"
    assert record.levelno == logging.WARNING
    assert "a-token" not in caplog.text


def test_with_an_aiohttp_that_has_no_class_for_a_connect_timeout_a_timeout_is_still_the_pipe_s_sentence(monkeypatch, gateway):
    gateway.client_errors = _client_errors(connection_timeout=False)
    monkeypatch.setattr(gp, "aiohttp", gateway.aiohttp())
    gateway.no_answer = lambda url: gateway.client_errors.ServerTimeoutError(f"Connection timeout to host {url}")
    with pytest.raises(Exception) as raised:
        asyncio.run(_call(_claude(monkeypatch), False))
    assert str(raised.value) == NOT_IN_TIME
    assert gateway.open == 0


@pytest.mark.parametrize("theirs", [RuntimeError("not the HTTP client's"), ConnectionResetError(104, "not the HTTP client's")])
def test_an_error_of_the_post_that_is_neither_the_client_s_nor_a_timeout_is_raised_as_it_is_and_the_session_is_closed(monkeypatch, gateway, theirs):
    def no_answer(url):
        raise theirs

    gateway.no_answer = no_answer
    with pytest.raises(type(theirs)) as raised:
        asyncio.run(_call(_claude(monkeypatch), False))
    assert raised.value is theirs
    assert gateway.open == 0


MANTLE_MODELS = "https://bedrock-mantle.us-east-1.api.aws/v1/models"


def _requests_error(name, text):
    """An error of requests by its name and text (requests is the pipe's own and a double here)."""
    return type(name, (OSError,), {})(text)


class _Refused:
    def raise_for_status(self):
        raise _requests_error("HTTPError", f"403 Client Error: Forbidden for url: {MANTLE_MODELS}")


@pytest.mark.parametrize(
    "get, shown",
    [
        (
            lambda url, **k: (_ for _ in ()).throw(
                _requests_error(
                    "ConnectionError",
                    "HTTPSConnectionPool(host='bedrock-mantle.us-east-1.api.aws', port=443): Max retries exceeded with url: /v1/models",
                )
            ),
            "ConnectionError",
        ),
        (lambda url, **k: _Refused(), "HTTPError"),
    ],
)
def test_a_discovery_that_fails_names_the_class_of_the_error_and_its_text_goes_to_the_log(monkeypatch, caplog, get, shown):
    asked = []

    def got(url, **k):
        asked.append(url)
        return get(url, **k)

    credentials = types.SimpleNamespace(get_credentials=lambda: types.SimpleNamespace(get_frozen_credentials=lambda: None))
    monkeypatch.setattr(gp, "boto3", types.SimpleNamespace(Session=lambda: credentials))
    monkeypatch.setattr(gp, "AWSRequest", lambda **k: types.SimpleNamespace(headers={}))
    monkeypatch.setattr(gp, "SigV4Auth", lambda *a: types.SimpleNamespace(add_auth=lambda request: None))
    monkeypatch.setattr(gp, "requests", types.SimpleNamespace(get=got))
    with caplog.at_level(logging.INFO):
        listed = gp.Pipe().pipes()
    assert asked == [MANTLE_MODELS]
    assert listed == [{"id": "error", "name": f"Claude gateway discovery failed ({shown})"}]
    assert not NOTHING_OF_WHERE_IT_WENT.search(listed[0]["name"])
    [line] = [r.getMessage() for r in caplog.records if "discovery failed" in r.getMessage()]
    assert line.startswith("gateway_anthropic: discovery failed: ") and "bedrock-mantle.us-east-1.api.aws" in line


def test_the_pipe_says_its_version_twice_and_the_same():
    source = (ROOT / "pipe" / "gateway_anthropic_pipe.py").read_text()
    assert "\nversion: 1.2.1\n" in source and '\n__pipe_version__ = "1.2.1"\n' in source

