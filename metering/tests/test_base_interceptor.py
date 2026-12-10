# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The base gateway interceptor (gateway/interceptor/index.py, metering off):
the model listing is answered here, everything else is passed on, and each
answer is in the shape of its event: under `http`, or under `mcp` for a
request the gateway hands over for an MCP target.

Run: uv run --no-project --with pytest pytest metering/tests/test_base_interceptor.py -q
"""

import base64
import importlib.util
import json
import pathlib
from unittest import mock

import pytest

HERE = pathlib.Path(__file__).resolve().parent
CAPS = {"chat_completions": ["b.model", "a.model"], "responses": ["r.model"], "messages": []}


@pytest.fixture()
def mod():
    spec = importlib.util.spec_from_file_location(
        "base_interceptor", HERE.parent.parent / "gateway" / "interceptor" / "index.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict("os.environ", {"MODEL_CAPS": json.dumps(CAPS), "TARGET_PREFIX": "bedrock/"}):
        spec.loader.exec_module(module)
    return module


def http_event(path, body=None, headers=None, response=None):
    return {
        "interceptorInputVersion": "1.0",
        "http": {"gatewayRequest": {
            "path": path, "httpMethod": "POST", "headers": headers or {},
            "body": base64.b64encode(json.dumps(body).encode()).decode() if body is not None else None,
        }, "gatewayResponse": response},
    }


def mcp_event(body=None, response=None):
    """An MCP event with the keys the gateway sends: the request's `body` is a
    JSON object, and `gatewayResponse` is None in the request phase."""
    body = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"} if body is None else body
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "rawGatewayRequest": {"body": json.dumps(body)},
            "gatewayRequest": {
                "path": "/mcp", "httpMethod": "POST", "context": None, "body": body,
                "headers": {"Content-Type": "application/json", "authorization": "Bearer x"},
            },
            "gatewayResponse": response,
        },
    }


MCP_RESPONSE = {"statusCode": 200, "headers": {"Mcp-Session-Id": "s-1"},
                "body": {"jsonrpc": "2.0", "id": 7, "result": {"tools": []}}}


@pytest.mark.parametrize("body", [
    {"jsonrpc": "2.0", "id": 7, "method": "tools/list"},
    {"jsonrpc": "2.0", "id": "a-1", "method": "tools/call", "params": {"name": "t", "arguments": {"q": "x"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
], ids=["tools/list", "tools/call", "a notification"])
def test_an_mcp_request_is_passed_on_in_the_mcp_shape(mod, body):
    r = mod.lambda_handler(mcp_event(body), None)
    assert r == {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": {"body": body}}}
    json.dumps(r)


def test_an_mcp_request_with_no_body_is_passed_on_with_an_empty_object(mod):
    for ev in ({"mcp": {}}, {"mcp": {"gatewayRequest": {"path": "/mcp", "body": None}, "gatewayResponse": None}},
               {"mcp": {"gatewayRequest": "not-a-map"}}, {"mcp": {"gatewayRequest": {"path": "/mcp"}}, "http": {}}):
        assert mod.lambda_handler(ev, None) == {
            "interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": {"body": {}}}}


@pytest.mark.parametrize("body", [[], "", 0, False], ids=repr)
def test_an_mcp_body_that_is_empty_but_present_is_passed_on_as_it_came(mod, body):
    ev = mcp_event()
    ev["mcp"]["gatewayRequest"]["body"] = body
    passed = mod.lambda_handler(ev, None)["mcp"]["transformedGatewayRequest"]["body"]
    assert passed == body and type(passed) is type(body)


@pytest.mark.parametrize("empty", [None, {}, "", 0, False], ids=repr)
def test_an_mcp_event_with_an_empty_response_is_in_the_request_phase(mod, empty):
    ev = mcp_event(response=empty)
    assert mod.lambda_handler(ev, None) == {"interceptorOutputVersion": "1.0", "mcp": {
        "transformedGatewayRequest": {"body": ev["mcp"]["gatewayRequest"]["body"]}}}


@pytest.mark.parametrize("response, passed", [
    ({"statusCode": 200}, {"statusCode": 200, "body": {}}),
    ({"statusCode": None, "body": {"a": 1}}, {"statusCode": 200, "body": {"a": 1}}),
    ({"statusCode": True, "body": {"a": 1}}, {"statusCode": 200, "body": {"a": 1}}),
    ({"statusCode": 404, "body": {"a": 1}}, {"statusCode": 404, "body": {"a": 1}}),
    ("not-a-map", {"statusCode": 200, "body": {}}),
], ids=["no body", "a status of null", "a status that is no number", "another status", "a response that is not a map"])
def test_an_mcp_response_that_lacks_a_part_is_still_passed_on_in_the_mcp_shape(mod, response, passed):
    r = mod.lambda_handler(mcp_event(response=response), None)
    assert r == {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": passed}}


def test_the_response_phase_of_an_mcp_event_is_passed_on(mod):
    r = mod.lambda_handler(mcp_event(response=dict(MCP_RESPONSE)), None)
    assert r == {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": {
        "statusCode": 200, "body": MCP_RESPONSE["body"]}}}
    r = mod.lambda_handler(mcp_event(response={"statusCode": 202, "body": {}}), None)
    assert r["mcp"] == {"transformedGatewayResponse": {"statusCode": 202, "body": {}}}
    # a later event of a streamed response carries no status of its own
    r = mod.lambda_handler(mcp_event(response={"isStreamingResponse": True, "body": MCP_RESPONSE["body"]}), None)
    assert r["mcp"] == {"transformedGatewayResponse": {"statusCode": 200, "body": MCP_RESPONSE["body"]}}


def test_the_http_answers_are_as_before(mod):
    # the listing, by flavor
    r = mod.lambda_handler(http_event("/v1/models"), None)
    resp = r["http"]["transformedGatewayResponse"]
    assert resp["statusCode"] == 200 and resp["contentType"] == "application/json"
    assert [m["id"] for m in json.loads(base64.b64decode(resp["body"]))["data"]] == [
        "bedrock/a.model", "bedrock/b.model"]
    r = mod.lambda_handler(http_event("/v1/models/", headers={"X-Models-Flavor": "responses"}), None)
    listed = json.loads(base64.b64decode(r["http"]["transformedGatewayResponse"]["body"]))["data"]
    assert [m["id"] for m in listed] == ["bedrock/r.model"]
    # any other path is passed on with its body, or with nothing when it has none
    ev = http_event("/v1/chat/completions", {"model": "bedrock/a.model", "messages": []})
    assert mod.lambda_handler(ev, None) == {"interceptorOutputVersion": "1.0", "http": {
        "transformedGatewayRequest": {"body": ev["http"]["gatewayRequest"]["body"]}}}
    assert mod.lambda_handler(http_event("/v1/files"), None) == {"interceptorOutputVersion": "1.0", "http": {}}
    # the response phase, and an event with neither part
    ev = http_event("/v1/models", response={"statusCode": 200})
    assert mod.lambda_handler(ev, None) == {"interceptorOutputVersion": "1.0", "http": {}}
    assert mod.lambda_handler({}, None) == {"interceptorOutputVersion": "1.0", "http": {}}
    assert mod.lambda_handler({"mcp": None}, None) == {"interceptorOutputVersion": "1.0", "http": {}}


def test_an_answer_is_in_the_shape_of_its_event_and_no_other(mod):
    for ev in (mcp_event(), mcp_event(response=dict(MCP_RESPONSE)), {"mcp": {}}):
        assert set(mod.lambda_handler(ev, None)) == {"interceptorOutputVersion", "mcp"}
    both = http_event("/v1/files", {"a": 1})
    both["mcp"] = mcp_event()["mcp"]
    for ev in (http_event("/v1/models"), http_event("/v1/chat/completions", {"a": 1}), http_event("/v1/files"),
               http_event("/v1/models", response={"statusCode": 200}), {}, both):
        assert set(mod.lambda_handler(ev, None)) == {"interceptorOutputVersion", "http"}
