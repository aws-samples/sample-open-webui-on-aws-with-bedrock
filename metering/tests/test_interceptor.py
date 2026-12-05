# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Interceptor v2 unit tests against the REAL gateway event shape (spike S1).

DynamoDB is stubbed with a tiny in-memory double; JWT verification is
exercised with a locally-generated RSA keypair so the RS256 path is really
tested (not mocked out).

Run: uv run --no-project --with pytest --with boto3 --with cryptography pytest metering/tests/test_interceptor.py -q
"""

import base64
import importlib.util
import json
import os
import pathlib
import sys
import time
from unittest import mock

import pytest

HERE = pathlib.Path(__file__).resolve().parent

# ── local RSA keypair + JWKS for real RS256 verification ────────────────────
from cryptography.hazmat.primitives.asymmetric import rsa, padding
from cryptography.hazmat.primitives import hashes

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUB = KEY.public_key().public_numbers()


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _int_b64url(i: int, length: int | None = None) -> str:
    b = i.to_bytes(length or (i.bit_length() + 7) // 8, "big")
    return _b64url(b)


JWKS = {"keys": [{"kid": "test-kid", "kty": "RSA", "alg": "RS256",
                  "n": _int_b64url(PUB.n), "e": _int_b64url(PUB.e)}]}


def mint_jwt(sub="user-1", groups=("engineering",), exp_delta=3600, kid="test-kid"):
    header = {"alg": "RS256", "kid": kid}
    claims = {"sub": sub, "cognito:groups": list(groups),
              "exp": int(time.time()) + exp_delta, "token_use": "access"}
    signing = f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    sig = KEY.sign(signing.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing}.{_b64url(sig)}"


# ── in-memory DynamoDB double (only the ops the interceptor uses) ───────────
class FakeDdb:
    class exceptions:
        class ConditionalCheckFailedException(Exception):
            pass

    def __init__(self):
        self.items: dict = {}
        self.fail = False

    def _k(self, key):
        return (key["pk"]["S"], key["sk"]["S"])

    def batch_get_item(self, RequestItems):
        if self.fail:
            raise RuntimeError("store down")
        (table, spec), = RequestItems.items()
        found = [self.items[self._k(k)] for k in spec["Keys"] if self._k(k) in self.items]
        return {"Responses": {table: found}}

    def put_item(self, TableName, Item, ConditionExpression=None):
        if self.fail:
            raise RuntimeError("store down")
        k = self._k(Item)
        if ConditionExpression and k in self.items:
            raise self.exceptions.ConditionalCheckFailedException()
        self.items[k] = Item
        return {}

    def update_item(self, TableName, Key, **kw):
        if self.fail:
            raise RuntimeError("store down")
        k = self._k(Key)
        item = self.items.setdefault(k, dict(Key))
        vals = kw.get("ExpressionAttributeValues", {})
        expr = kw.get("UpdateExpression", "")
        # minimal ADD handling for est_usd / n
        if "est_usd" in expr and ":e" in vals:
            cur = float(item.get("est_usd", {"N": "0"})["N"])
            item["est_usd"] = {"N": str(cur + float(vals[":e"]["N"]))}
        if "ADD n" in expr and ":one" in vals:
            cur = int(item.get("n", {"N": "0"})["N"])
            item["n"] = {"N": str(cur + 1)}
        return {}


# ── module load with env + stubs ────────────────────────────────────────────
def load_interceptor(fake_ddb, enforce="ENFORCE", **env_over):
    env = {
        "MODEL_CAPS": json.dumps({"chat_completions": ["qwen.qwen3-32b"], "messages": ["anthropic.claude-haiku-4-5"]}),
        "TABLE": "metering",
        "JWKS_URL": "https://example.invalid/jwks.json",
        "ENFORCE_MODE": enforce,
        "MAX_TOKENS_CLAMP": "8192",
        "RPM_LIMIT_DEFAULT": "30",
        "GRACE_REQUESTS": "2",
        "HARD_DEFAULT_USD": "5",
        "PROJECT_MAP": json.dumps({"engineering": "proj_eng", "*": "proj_default"}),
    }
    env.update(env_over)
    os.environ.pop("PRICE_MAP", None)  # removed: estimates read the DynamoDB catalog
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location(
        "metering_interceptor", HERE.parent.parent / "gateway" / "metering-interceptor" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch("boto3.client") as bc:
        bc.side_effect = lambda svc, **kw: fake_ddb if svc == "dynamodb" else mock.MagicMock()
        sys.modules["metering_interceptor"] = mod
        spec.loader.exec_module(mod)
    mod._jwks["keys"] = {k["kid"]: k for k in JWKS["keys"]}
    mod._jwks["fetched"] = time.time()
    mod._fetch_jwks = lambda: None  # no network in tests
    return mod


def gw_event(path, body: dict | None, token: str | None, extra_headers=None):
    """The exact interceptor event shape observed live (spike S1)."""
    headers = {"Content-Type": "application/json", **(extra_headers or {})}
    if token:
        headers["authorization"] = f"Bearer {token}"
    return {
        "interceptorInputVersion": "1.0",
        "http": {"gatewayRequest": {
            "path": path,
            "httpMethod": "POST",
            "headers": headers,
            "body": base64.b64encode(json.dumps(body).encode()).decode() if body is not None else None,
        }, "gatewayResponse": None},
    }


CHAT_BODY = {"model": "bedrock/qwen.qwen3-32b",
             "messages": [{"role": "user", "content": "hi"}],
             "stream": True}


def seed_pricing(ddb, model="qwen.qwen3-32b", input_1m="0.15", output_1m="0.6"):
    """A PUBLISHED catalog row in the current contract (per-1M rates grid)."""
    ddb.items[(f"PRICING#{model}", "PUBLISHED")] = {
        "pk": {"S": f"PRICING#{model}"}, "sk": {"S": "PUBLISHED"},
        "model_id": {"S": model}, "_UNIT": {"S": "USD/1M-tokens"},
        "offer_version": {"S": "20260728133434"},
        "rates": {"M": {"in_region": {"M": {"standard": {"M": {"default": {"M": {
            "input": {"N": input_1m}, "output": {"N": output_1m}}}}}}}}},
    }


def _resp_body(result):
    raw = result["http"]["transformedGatewayResponse"]["body"]
    return json.loads(base64.b64decode(raw))


def _req_body(result):
    raw = result["http"]["transformedGatewayRequest"]["body"]
    return json.loads(base64.b64decode(raw))


def _deny_reasons(mod):
    """(Mode, Reason) of every Metering/DenyDecisions datapoint the module sent."""
    out = []
    for call in mod.cw.put_metric_data.call_args_list:
        for datum in call.kwargs["MetricData"]:
            if datum["MetricName"] == "DenyDecisions":
                dims = {d["Name"]: d["Value"] for d in datum["Dimensions"]}
                out.append((dims["Mode"], dims["Reason"]))
    return out


def _degraded_reasons(mod):
    """Reason of every Metering/DegradedChecks datapoint the module sent."""
    return [d["Dimensions"][0]["Value"]
            for call in mod.cw.put_metric_data.call_args_list
            for d in call.kwargs["MetricData"] if d["MetricName"] == "DegradedChecks"]


def _decisions(info_mock):
    """The decision log lines (JSON) written through log.info."""
    return [json.loads(c.args[0]) for c in info_mock.call_args_list]


def _forwarded_untouched(result, event):
    """The request goes on exactly as it came: no response, no rewritten body, no header."""
    body = event["http"]["gatewayRequest"]["body"]
    expected = {"transformedGatewayRequest": {"body": body}} if body is not None else {}
    return result == {"interceptorOutputVersion": "1.0", "http": expected}


def _no_state_written(ddb):
    return not [1 for (pk, _sk) in ddb.items if pk.startswith(("EST#", "RPM#", "USE#"))]


# ── tests ────────────────────────────────────────────────────────────────────

def test_models_listing_still_capability_filtered_and_never_blocked():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/models", None, mint_jwt()), None)
    body = _resp_body(r)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 200
    assert body["data"][0]["id"] == "bedrock/qwen.qwen3-32b"


def test_under_quota_forwards_with_mutations_and_floor_debit():
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    body = _req_body(r)
    assert body["stream_options"] == {"include_usage": True}
    assert body["max_tokens"] == 8192
    # project header injected per group map
    assert r["http"]["transformedGatewayRequest"]["headers"]["OpenAI-Project"] == "proj_eng"
    # floor debit estimate written OPEN, priced from the CATALOG row and keyed
    # by the parsed model id (same key the debit Lambda settles under)
    ests = [v for (pk, sk), v in ddb.items.items() if pk.startswith("EST#")]
    assert len(ests) == 1 and ests[0]["state"]["S"] == "OPEN"
    assert ests[0]["model"]["S"] == "qwen.qwen3-32b"
    body_bytes = len(json.dumps(CHAT_BODY).encode())
    expected = round((body_bytes // 4) * 0.15e-06 + 8192 * 0.6e-06, 8)
    assert abs(float(ests[0]["usd"]["N"]) - expected) < 1e-12


def test_unresolvable_model_estimates_zero_and_admits():
    """No catalog row and no hardcoded fallback rates (Req 8.5): the request
    is admitted with a $0 floor estimate — unpriced is a settle-path signal."""
    ddb = FakeDdb()  # no PRICING rows seeded
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    ests = [v for (pk, sk), v in ddb.items.items() if pk.startswith("EST#")]
    assert len(ests) == 1 and float(ests[0]["usd"]["N"]) == 0.0


def test_estimate_derives_routing_and_stores_parsed_key():
    """A global.-prefixed invocation estimates at the global rate and the EST
    row carries the catalog key so settle-time matching works (Req 7.1, 8.4)."""
    ddb = FakeDdb()
    ddb.items[("PRICING#anthropic.claude-haiku-4-5", "PUBLISHED")] = {
        "pk": {"S": "PRICING#anthropic.claude-haiku-4-5"}, "sk": {"S": "PUBLISHED"},
        "_UNIT": {"S": "USD/1M-tokens"},
        "rates": {"M": {
            "in_region": {"M": {"standard": {"M": {"default": {"M": {
                "input": {"N": "1.1"}, "output": {"N": "5.5"}}}}}}},
            "global": {"M": {"standard": {"M": {"default": {"M": {
                "input": {"N": "1"}, "output": {"N": "5"}}}}}}},
        }},
    }
    mod = load_interceptor(ddb)
    body = {"model": "bedrock/global.anthropic.claude-haiku-4-5", "max_tokens": 1000,
            "messages": [{"role": "user", "content": "hi"}]}
    mod.lambda_handler(gw_event("/v1/messages", body, mint_jwt()), None)
    ests = [v for (pk, sk), v in ddb.items.items() if pk.startswith("EST#")]
    assert len(ests) == 1
    assert ests[0]["model"]["S"] == "anthropic.claude-haiku-4-5"  # prefix peeled
    body_bytes = len(json.dumps(body).encode())
    expected = round((body_bytes // 4) * 1e-06 + 1000 * 5e-06, 8)  # global rates
    assert abs(float(ests[0]["usd"]["N"]) - expected) < 1e-12


def test_messages_lane_gets_workspace_header():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event(
        "/v1/messages",
        {"model": "bedrock/anthropic.claude-haiku-4-5", "max_tokens": 100,
         "messages": [{"role": "user", "content": "hi"}]},
        mint_jwt()), None)
    assert r["http"]["transformedGatewayRequest"]["headers"]["anthropic-workspace-id"] == "proj_eng"


def test_over_hard_limit_429_with_openai_error_shape():
    ddb = FakeDdb()
    window = time.strftime("%Y-%m", time.gmtime())
    ddb.items[(f"USE#user-1#{window}", "COUNTER")] = {
        "pk": {"S": f"USE#user-1#{window}"}, "sk": {"S": "COUNTER"},
        "used_usd": {"N": "6.0"}, "est_usd": {"N": "0"},
    }
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    sc = r["http"]["transformedGatewayResponse"]
    assert sc["statusCode"] == 429
    assert _resp_body(r)["error"]["code"] == "quota_exceeded"


def test_observe_mode_logs_but_forwards_over_limit():
    ddb = FakeDdb()
    window = time.strftime("%Y-%m", time.gmtime())
    ddb.items[(f"USE#user-1#{window}", "COUNTER")] = {
        "pk": {"S": f"USE#user-1#{window}"}, "sk": {"S": "COUNTER"},
        "used_usd": {"N": "6.0"},
    }
    minute = time.strftime("%Y%m%d%H%M", time.gmtime())
    ddb.items[(f"RPM#user-2#{minute}", "RPM")] = {
        "pk": {"S": f"RPM#user-2#{minute}"}, "sk": {"S": "RPM"}, "n": {"N": "30"}}
    mod = load_interceptor(ddb, enforce="OBSERVE")
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
        r2 = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt(sub="user-2")), None)
    # forwarded as an admitted request is: rewritten, with its estimate
    assert _req_body(r)["max_tokens"] == 8192 and _req_body(r2)["max_tokens"] == 8192
    assert _deny_reasons(mod) == [("OBSERVE", "quota"), ("OBSERVE", "rate")]
    assert [(e["decision"], e["mode"], e["reason"]) for e in _decisions(info)] == [
        ("deny", "OBSERVE", "quota"), ("deny", "OBSERVE", "rate")]


def test_rpm_exhausted_429_with_retry_after():
    ddb = FakeDdb()
    minute = time.strftime("%Y%m%d%H%M", time.gmtime())
    ddb.items[(f"RPM#user-1#{minute}", "RPM")] = {
        "pk": {"S": f"RPM#user-1#{minute}"}, "sk": {"S": "RPM"}, "n": {"N": "30"},
    }
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    sc = r["http"]["transformedGatewayResponse"]
    assert sc["statusCode"] == 429
    assert sc["headers"]["Retry-After"] == "60"
    assert _resp_body(r)["error"]["code"] == "rate_limit_exceeded"


def test_store_down_fails_open_within_grace_then_closes():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    ddb.fail = True
    tok = mint_jwt()
    ev = gw_event("/v1/chat/completions", CHAT_BODY, tok)
    r1 = mod.lambda_handler(ev, None)
    r2 = mod.lambda_handler(ev, None)
    assert "transformedGatewayRequest" in r1["http"] and "transformedGatewayRequest" in r2["http"]
    r3 = mod.lambda_handler(ev, None)  # grace (2) exhausted
    sc = r3["http"]["transformedGatewayResponse"]
    assert sc["statusCode"] == 503 and sc["headers"]["Retry-After"] == "60"
    assert _resp_body(r3)["error"]["code"] == "metering_unavailable"
    assert _deny_reasons(mod) == [("ENFORCE", "store")]
    assert _degraded_reasons(mod) == ["store", "store", "store"]
    # the budget is per subject: another subject still has its own
    other = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt(sub="user-2")), None)
    assert "transformedGatewayRequest" in other["http"]


def test_store_down_in_observe_forwards_past_the_grace_and_logs_the_decision():
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE")
    ddb.fail = True
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with mock.patch.object(mod.log, "info") as info:
        results = [mod.lambda_handler(ev, None) for _ in range(3)]
    assert all(_forwarded_untouched(r, ev) for r in results)
    assert _deny_reasons(mod) == [("OBSERVE", "store")]
    assert _decisions(info) == [{"decision": "deny", "mode": "OBSERVE", "reason": "store",
                                 "sub": "user-1", "path": "/v1/chat/completions"}]


def test_no_grace_when_grace_requests_is_zero():
    ddb = FakeDdb()
    mod = load_interceptor(ddb, GRACE_REQUESTS="0")
    ddb.fail = True
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 503


def test_gateway_retry_duplicate_admission_is_noop():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    mod.lambda_handler(ev, None)
    mod.lambda_handler(ev, None)  # same body, same minute → same est key
    ests = [v for (pk, sk), v in ddb.items.items() if pk.startswith("EST#")]
    assert len(ests) == 1
    window = time.strftime("%Y-%m", time.gmtime())
    counter = ddb.items[(f"USE#user-1#{window}", "COUNTER")]
    # est_usd added exactly once
    est_row_usd = float(ests[0]["usd"]["N"])
    assert abs(float(counter["est_usd"]["N"]) - est_row_usd) < 1e-9


def test_non_inference_paths_pass_through():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/embeddings", {"model": "x", "input": "y"}, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    assert not [1 for (pk, _), _v in ddb.items.items() if pk.startswith("EST#")]


def test_models_listing_and_other_paths_need_no_token_in_enforce():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/models", None, None), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 200
    ev = gw_event("/v1/embeddings", {"model": "x", "input": "y"}, None)
    assert _forwarded_untouched(mod.lambda_handler(ev, None), ev)
    assert _deny_reasons(mod) == []


# ── a request that cannot be metered: refused in ENFORCE, forwarded in OBSERVE ──

def _tampered():
    return mint_jwt()[:-6] + "AAAAAA"


def _no_keys(mod):
    """An empty key cache and a key read that fails."""
    mod._jwks["keys"] = {}

    def fail():
        raise OSError("connection refused to keys host")
    mod._fetch_jwks = fail


def _raw_event(raw_body, token):
    ev = gw_event("/v1/chat/completions", CHAT_BODY, token)
    ev["http"]["gatewayRequest"]["body"] = raw_body
    return ev


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# id → (reason, status, error code, env overrides, module setup, event factory)
UNMETERED = {
    "no token": ("no_token", 401, "subject_not_verified", {}, None,
                 lambda: gw_event("/v1/chat/completions", CHAT_BODY, None)),
    "no key URL": ("no_key_url", 503, "metering_unavailable", {"JWKS_URL": ""}, None,
                   lambda: gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())),
    "key read fails": ("key_fetch", 503, "metering_unavailable", {}, _no_keys,
                       lambda: gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())),
    "signature does not verify": ("token_unverified", 401, "subject_not_verified", {}, None,
                                  lambda: gw_event("/v1/chat/completions", CHAT_BODY, _tampered())),
    "unknown key id": ("token_unverified", 401, "subject_not_verified", {}, None,
                       lambda: gw_event("/v1/responses", CHAT_BODY, mint_jwt(kid="other-kid"))),
    "expired token": ("token_unverified", 401, "subject_not_verified", {}, None,
                      lambda: gw_event("/v1/messages", CHAT_BODY, mint_jwt(exp_delta=-3600))),
    "not a token": ("token_unverified", 401, "subject_not_verified", {}, None,
                    lambda: gw_event("/v1/chat/completions", CHAT_BODY, "not-a-jwt")),
    "verified, no subject": ("no_subject", 401, "subject_not_verified", {}, None,
                             lambda: gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt(sub=""))),
    "no table": ("no_table", 503, "metering_unavailable", {"TABLE": ""}, None,
                 lambda: gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())),
    "no body": ("body", 400, "invalid_request_body", {}, None,
                lambda: gw_event("/v1/chat/completions", None, mint_jwt())),
    "body is not JSON": ("body", 400, "invalid_request_body", {}, None,
                         lambda: _raw_event(_b64("{not json"), mint_jwt())),
    "body is a JSON array": ("body", 400, "invalid_request_body", {}, None,
                             lambda: _raw_event(_b64("[1, 2]"), mint_jwt())),
    "body is a JSON string": ("body", 400, "invalid_request_body", {}, None,
                              lambda: _raw_event(json.dumps("hello"), mint_jwt())),
    "body is not a string": ("body", 400, "invalid_request_body", {}, None,
                             lambda: _raw_event({"model": "x"}, mint_jwt())),
}


@pytest.mark.parametrize("case", UNMETERED, ids=list(UNMETERED))
def test_enforce_refuses_a_request_it_cannot_meter(case):
    reason, status, code, env_over, setup, make_event = UNMETERED[case]
    ddb = FakeDdb()
    mod = load_interceptor(ddb, **env_over)
    if setup:
        setup(mod)
    r = mod.lambda_handler(make_event(), None)
    sc = r["http"]["transformedGatewayResponse"]
    assert sc["statusCode"] == status
    error = _resp_body(r)["error"]
    assert error["code"] == code
    # never the quota or rate answer, and nothing of the cause
    assert error["code"] not in ("quota_exceeded", "rate_limit_exceeded")
    assert "budget" not in error["message"].lower() and "limit" not in error["message"].lower()
    assert "connection refused" not in json.dumps(error)
    assert ("Retry-After" in (sc.get("headers") or {})) == (status == 503)
    assert "transformedGatewayRequest" not in r["http"]
    assert _deny_reasons(mod) == [("ENFORCE", reason)]
    assert _no_state_written(ddb)


@pytest.mark.parametrize("case", UNMETERED, ids=list(UNMETERED))
def test_observe_forwards_the_same_request_and_logs_the_decision(case):
    reason, _status, _code, env_over, setup, make_event = UNMETERED[case]
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE", **env_over)
    if setup:
        setup(mod)
    ev = make_event()
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(ev, None)
    assert _forwarded_untouched(r, ev)
    assert _deny_reasons(mod) == [("OBSERVE", reason)]
    (entry,) = _decisions(info)
    assert (entry["decision"], entry["mode"], entry["reason"]) == ("deny", "OBSERVE", reason)
    assert _no_state_written(ddb)


def test_each_refusal_reason_has_its_own_metric_value():
    """An operator tells "not metered" from "over the limit" by Reason."""
    ddb = FakeDdb()
    window = time.strftime("%Y-%m", time.gmtime())
    ddb.items[(f"USE#user-1#{window}", "COUNTER")] = {
        "pk": {"S": f"USE#user-1#{window}"}, "sk": {"S": "COUNTER"}, "used_usd": {"N": "6.0"}}
    minute = time.strftime("%Y%m%d%H%M", time.gmtime())
    ddb.items[(f"RPM#user-2#{minute}", "RPM")] = {
        "pk": {"S": f"RPM#user-2#{minute}"}, "sk": {"S": "RPM"}, "n": {"N": "30"}}
    mod = load_interceptor(ddb)
    with mock.patch.object(mod.log, "info") as info:
        mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
        mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt(sub="user-2")), None)
        mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, None), None)
    assert _deny_reasons(mod) == [("ENFORCE", "quota"), ("ENFORCE", "rate"), ("ENFORCE", "no_token")]
    assert [e["reason"] for e in _decisions(info)] == ["quota", "rate", "no_token"]
    # the refusals that are not a quota or rate decision have no reason in common with them
    assert not {"quota", "rate"} & set(mod.REFUSALS)


# ── anything unhandled: one fixed opaque body in ENFORCE ────────────────────

OPAQUE = {"error": {"message": "The request could not be processed.",
                    "type": "internal_error", "code": "internal_error"}}


def _fail_after_admission(mod):
    return mock.patch.object(mod, "_mutate_request", side_effect=RuntimeError("boom: secret detail"))


def _fail_outermost(mod):
    return mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom: secret detail"))


@pytest.mark.parametrize("fail", [_fail_after_admission, _fail_outermost],
                         ids=["inside the handler", "outermost handler"])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses", "/v1/messages"])
def test_enforce_answers_an_unhandled_error_with_the_fixed_body(fail, path):
    mod = load_interceptor(FakeDdb())
    with fail(mod):
        r = mod.lambda_handler(gw_event(path, CHAT_BODY, mint_jwt()), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 500
    assert _resp_body(r) == OPAQUE
    text = json.dumps(r) + base64.b64decode(r["http"]["transformedGatewayResponse"]["body"]).decode()
    assert "boom" not in text and "RuntimeError" not in text and "Traceback" not in text
    assert _deny_reasons(mod) == [("ENFORCE", "internal")]


@pytest.mark.parametrize("fail", [_fail_after_admission, _fail_outermost],
                         ids=["inside the handler", "outermost handler"])
def test_observe_forwards_on_an_unhandled_error_and_logs_the_decision(fail):
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with fail(mod), mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(ev, None)
    assert _forwarded_untouched(r, ev)
    assert _deny_reasons(mod) == [("OBSERVE", "internal")]
    assert _decisions(info)[-1]["reason"] == "internal"


@pytest.mark.parametrize("event", [
    None,
    {"http": {"gatewayRequest": {"path": None, "headers": {}, "body": None}}},
    {"http": {"gatewayRequest": {"path": "/v1/chat/completions", "headers": "not-a-map", "body": None}}},
    {"http": {"gatewayRequest": {"path": "/v1/chat/completions", "headers": {1: "x"}, "body": None}}},
], ids=["no event", "no path", "headers are not a map", "a header name is not a string"])
def test_an_event_that_cannot_be_read_is_refused_in_enforce_and_forwarded_in_observe(event):
    """Nothing mocked: _handle itself raises on these."""
    mod = load_interceptor(FakeDdb())
    r = mod.lambda_handler(event, None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 500
    assert _resp_body(r) == OPAQUE
    assert _deny_reasons(mod) == [("ENFORCE", "internal")]
    assert _degraded_reasons(mod) == ["outer"]
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    r = mod.lambda_handler(event, None)
    assert r["interceptorOutputVersion"] == "1.0" and "transformedGatewayResponse" not in r["http"]
    assert _deny_reasons(mod) == [("OBSERVE", "internal")]


def test_when_even_the_last_resort_fails_enforce_still_refuses():
    mod = load_interceptor(FakeDdb())
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")), \
            mock.patch.object(mod, "_unhandled", side_effect=RuntimeError("boom again")):
        r = mod.lambda_handler(ev, None)
    assert _resp_body(r) == OPAQUE
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")), \
            mock.patch.object(mod, "_unhandled", side_effect=RuntimeError("boom again")):
        r = mod.lambda_handler(ev, None)
    assert r == {"interceptorOutputVersion": "1.0", "http": {}}


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
def test_an_unhandled_error_on_other_paths_forwards_in_both_modes(mode):
    mod = load_interceptor(FakeDdb(), enforce=mode)
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")):
        for ev in (gw_event("/v1/embeddings", {"model": "x", "input": "y"}, mint_jwt()),
                   gw_event("/v1/models", None, mint_jwt())):
            assert _forwarded_untouched(mod.lambda_handler(ev, None), ev)
        response_phase = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
        response_phase["http"]["gatewayResponse"] = {"statusCode": 200}
        r = mod.lambda_handler(response_phase, None)
        assert "transformedGatewayResponse" not in r["http"]
    assert _deny_reasons(mod) == []


# ── the grace budget answers a failed read of the quota state, nothing else ──

def test_grace_window_turns_after_five_minutes():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    ddb.fail = True
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    base = (time.time() // 300) * 300
    with mock.patch.object(mod.time, "time", return_value=base + 1):
        results = [mod.lambda_handler(ev, None) for _ in range(3)]
    assert ["transformedGatewayRequest" in r["http"] for r in results] == [True, True, False]
    with mock.patch.object(mod.time, "time", return_value=base + 299):
        assert "transformedGatewayResponse" in mod.lambda_handler(ev, None)["http"]  # same window
    with mock.patch.object(mod.time, "time", return_value=base + 301):
        assert "transformedGatewayRequest" in mod.lambda_handler(ev, None)["http"]   # next window


BAD_FIELDS = {
    "max_tokens is not a number": {**CHAT_BODY, "max_tokens": "abc"},
    "max_tokens is a list": {**CHAT_BODY, "max_tokens": [1]},
    "max_tokens is an empty string": {**CHAT_BODY, "max_tokens": ""},
    "stream_options is not an object": {**CHAT_BODY, "stream_options": "x"},
}


@pytest.mark.parametrize("case", BAD_FIELDS, ids=list(BAD_FIELDS))
def test_a_field_the_interceptor_cannot_use_is_refused_not_given_grace(case):
    """Not a store failure: no grace, and no estimate or RPM tick for a request not sent."""
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", BAD_FIELDS[case], mint_jwt()), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 500
    assert _resp_body(r) == OPAQUE
    assert _deny_reasons(mod) == [("ENFORCE", "internal")]
    assert "store" not in _degraded_reasons(mod) and mod._grace == {}
    assert _no_state_written(ddb)


@pytest.mark.parametrize("case", BAD_FIELDS, ids=list(BAD_FIELDS))
def test_observe_forwards_a_field_the_interceptor_cannot_use(case):
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE")
    ev = gw_event("/v1/chat/completions", BAD_FIELDS[case], mint_jwt())
    assert _forwarded_untouched(mod.lambda_handler(ev, None), ev)
    assert _deny_reasons(mod) == [("OBSERVE", "internal")]
    assert _no_state_written(ddb)


def test_a_stored_policy_value_that_cannot_be_used_is_refused_not_given_grace():
    ddb = FakeDdb()
    ddb.items[("POLICY#DEFAULT", "POLICY")] = {
        "pk": {"S": "POLICY#DEFAULT"}, "sk": {"S": "POLICY"}, "rpm_limit": {"N": "30.5"}}
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert _resp_body(r) == OPAQUE
    assert _deny_reasons(mod) == [("ENFORCE", "internal")] and mod._grace == {}


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
def test_estimate_write_failure_after_a_good_read_still_forwards(mode):
    """The request was admitted on a quota read; a failed RPM tick or estimate write does not refuse it."""
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce=mode)
    with mock.patch.object(ddb, "update_item", side_effect=RuntimeError("write refused")):
        r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert _req_body(r)["max_tokens"] == 8192  # forwarded, rewritten
    assert _degraded_reasons(mod) == ["estimate"] and _deny_reasons(mod) == []


def test_identity_is_decided_before_the_table():
    mod = load_interceptor(FakeDdb(), TABLE="")
    mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, None), None)
    assert _deny_reasons(mod) == [("ENFORCE", "no_token")]
    assert _degraded_reasons(mod) == []  # no token at all: not a failed verification


def test_a_token_that_does_not_verify_also_counts_as_a_degraded_check():
    mod = load_interceptor(FakeDdb())
    mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, _tampered()), None)
    assert _degraded_reasons(mod) == ["jwt"]


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_bearer_scheme_is_read_in_any_case(scheme):
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    ev = gw_event("/v1/chat/completions", CHAT_BODY, None)
    ev["http"]["gatewayRequest"]["headers"]["Authorization"] = f"{scheme} {mint_jwt()}"
    r = mod.lambda_handler(ev, None)
    assert "transformedGatewayRequest" in r["http"] and not _no_state_written(ddb)


def test_an_authorization_header_that_is_not_text_is_no_token():
    mod = load_interceptor(FakeDdb())
    ev = gw_event("/v1/chat/completions", CHAT_BODY, None)
    ev["http"]["gatewayRequest"]["headers"]["authorization"] = ["Bearer x"]
    r = mod.lambda_handler(ev, None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 401
    assert _deny_reasons(mod) == [("ENFORCE", "no_token")]


def test_a_body_nested_too_deep_to_parse_is_a_400():
    mod = load_interceptor(FakeDdb())
    r = mod.lambda_handler(_raw_event("[" * 100000, mint_jwt()), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 400
