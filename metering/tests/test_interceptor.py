# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Interceptor v2 unit tests against the REAL gateway event shape (spike S1).

DynamoDB is stubbed with a tiny in-memory double; JWT verification is
exercised with a locally-generated RSA keypair so the RS256 path is really
tested (not mocked out).

Run: uv run --no-project --with pytest --with boto3 --with cryptography pytest metering/tests/test_interceptor.py -q

The double knows only the expressions it was taught: one it does not know is
an error, so a changed expression fails here until the double is taught it.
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
    """Knows the expressions the interceptor sends and nothing else: one it was
    not taught is an error."""

    class exceptions:
        class TransactionCanceledException(Exception):
            def __init__(self, reasons):
                super().__init__("TransactionCanceled")
                self.response = {"CancellationReasons": reasons}

    def __init__(self):
        self.items: dict = {}
        self.fail = False
        self.calls: list = []          # operation names, in order
        self.before_transact = None    # called with the items of each transact_write_items
        self.consistent_reads = []     # ConsistentRead of each batch_get_item

    def _k(self, key):
        return (key["pk"]["S"], key["sk"]["S"])

    def batch_get_item(self, RequestItems):
        self.calls.append("batch_get_item")
        if self.fail:
            raise RuntimeError("store down")
        (table, spec), = RequestItems.items()
        self.consistent_reads.append(spec.get("ConsistentRead"))
        found = [dict(self.items[self._k(k)]) for k in spec["Keys"] if self._k(k) in self.items]
        return {"Responses": {table: found}}

    def _holds(self, expr, item, vals):
        """The condition expressions of the admission, as DynamoDB reads them."""
        num = lambda name: float(item[name]["N"])  # noqa: E731
        room = "(attribute_not_exists(est_usd) OR est_usd < :room)"
        if expr is None:
            return True
        if expr == "attribute_not_exists(pk)":
            return item is None
        item = item or {}
        if expr == "attribute_not_exists(n) OR n < :lim":
            return "n" not in item or num("n") < float(vals[":lim"]["N"])
        has_room = "est_usd" not in item or num("est_usd") < float(vals[":room"]["N"])
        if expr == f"used_usd = :used AND {room}":
            return "used_usd" in item and num("used_usd") == float(vals[":used"]["N"]) and has_room
        if expr == f"attribute_not_exists(used_usd) AND {room}":
            return "used_usd" not in item and has_room
        raise AssertionError(f"FakeDdb was not taught the condition: {expr}")

    def _apply(self, key, expr, vals):
        item = self.items.setdefault(self._k(key), dict(key))
        if expr == "ADD est_usd :e SET updated_at = :now":
            cur = float(item.get("est_usd", {"N": "0"})["N"])
            item["est_usd"] = {"N": repr(round(cur + float(vals[":e"]["N"]), 10))}
            item["updated_at"] = vals[":now"]
        elif expr == "ADD n :one SET #t = :ttl":
            item["n"] = {"N": str(int(item.get("n", {"N": "0"})["N"]) + 1)}
            item["ttl"] = vals[":ttl"]
        else:
            raise AssertionError(f"FakeDdb was not taught the update: {expr}")

    def transact_write_items(self, TransactItems):
        self.calls.append("transact_write_items")
        if self.fail:
            raise RuntimeError("store down")
        if self.before_transact:
            self.before_transact(TransactItems)
        reasons, failed = [], False
        for entry in TransactItems:
            (op, spec), = entry.items()
            key = spec["Item"] if op == "Put" else spec["Key"]
            current = self.items.get(self._k(key))
            if self._holds(spec.get("ConditionExpression"), current, spec.get("ExpressionAttributeValues", {})):
                reasons.append({"Code": "None"})
                continue
            failed = True
            reason = {"Code": "ConditionalCheckFailed", "Message": "The conditional request failed"}
            if spec.get("ReturnValuesOnConditionCheckFailure") == "ALL_OLD" and current is not None:
                reason["Item"] = dict(current)
            reasons.append(reason)
        if failed:
            raise self.exceptions.TransactionCanceledException(reasons)
        for entry in TransactItems:  # all or nothing
            (op, spec), = entry.items()
            if op == "Put":
                self.items[self._k(spec["Item"])] = spec["Item"]
            else:
                self._apply(spec["Key"], spec["UpdateExpression"], spec.get("ExpressionAttributeValues", {}))
        return {}


# ── module load with env + stubs ────────────────────────────────────────────
TEST_BUNDLED_CAPS = {"_comment": "test", "region": "us-east-1",
                     "chat_completions": ["qwen.qwen3-32b"], "responses": [],
                     "messages": ["anthropic.claude-haiku-4-5"]}


def load_interceptor(fake_ddb, enforce="ENFORCE", **env_over):
    env = {
        # A variable an earlier model refresher could have left on the function:
        # the interceptor does not read it (test_served_caps.py).
        "MODEL_CAPS": json.dumps({"chat_completions": ["left.over-model"]}),
        "MODEL_CAPS_ROW": "off",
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
    # The packaged capability file, as these tests have it.
    mod.BUNDLED_CAPS = dict(TEST_BUNDLED_CAPS)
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
    # estimate written OPEN, priced from the CATALOG row and keyed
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


def test_a_path_outside_the_lanes_is_not_forwarded_in_enforce():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/embeddings", {"model": "x", "input": "y"}, mint_jwt()), None)
    assert "transformedGatewayRequest" not in r["http"]
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 404
    assert _no_state_written(ddb)


def test_models_listing_needs_no_token_in_enforce():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/models", None, None), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 200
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
    "a path in no lane": ("path", 404, "unsupported_path", {}, None,
                          lambda: gw_event("/v1/embeddings", {"model": "x", "input": "y"}, mint_jwt())),
    "a path in no lane, no token": ("path", 404, "unsupported_path", {}, None,
                                    lambda: gw_event("/v1/embeddings", {"model": "x", "input": "y"}, None)),
    "a path in no lane, nothing else set": ("path", 404, "unsupported_path", {"TABLE": "", "JWKS_URL": ""}, None,
                                            lambda: gw_event("/v1/embeddings", None, None)),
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
    {"http": {"gatewayRequest": {"path": None, "headers": "not-a-map", "body": None}}},
    {"http": {"gatewayRequest": {"path": "/v1/chat/completions", "headers": "not-a-map", "body": None}}},
    {"http": {"gatewayRequest": {"path": "/v1/chat/completions", "headers": {1: "x"}, "body": None}}},
], ids=["no event", "no path and headers that are not a map", "headers are not a map",
        "a header name is not a string"])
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


def test_an_unhandled_error_on_a_path_in_no_lane_is_refused_in_enforce_and_forwarded_in_observe():
    mod = load_interceptor(FakeDdb())
    ev = gw_event("/v1/embeddings", {"model": "x", "input": "y"}, mint_jwt())
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")):
        r = mod.lambda_handler(ev, None)
    assert _status(r) == 404 and "transformedGatewayRequest" not in r["http"]
    assert _deny_reasons(mod) == [("ENFORCE", "path")]
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")):
        assert _forwarded_untouched(mod.lambda_handler(ev, None), ev)
    assert _deny_reasons(mod) == [("OBSERVE", "path")]


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
@pytest.mark.parametrize("path", ["/v1/models", "/v1/models/?a=b", "/openai/v1/Models"])
def test_the_models_listing_is_not_forwarded_when_its_answer_cannot_be_made(path, mode):
    mod = load_interceptor(FakeDdb(), enforce=mode)
    for ev in (gw_event(path, {"model": "x"}, mint_jwt()), gw_event(path, None, None)):
        with mock.patch.object(mod, "_models_response", side_effect=RuntimeError("boom")):
            r = mod.lambda_handler(ev, None)
        assert set(r["http"]) == {"transformedGatewayResponse"} and _status(r) == 500
        assert _resp_body(r)["error"]["code"] == "internal_error"
    assert _deny_reasons(mod) == [(mode, "internal")] * 2


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
def test_an_unhandled_error_in_the_response_phase_passes_the_response_on(mode):
    mod = load_interceptor(FakeDdb(), enforce=mode)
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")):
        response_phase = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
        response_phase["http"]["gatewayResponse"] = {"statusCode": 200}
        r = mod.lambda_handler(response_phase, None)
        assert "transformedGatewayResponse" not in r["http"]
    assert _deny_reasons(mod) == []


# ── the grace budget answers a failed quota store (read or admission write), nothing else ──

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


# ── admission and estimate are one conditional write ────────────────────────

def _counter(ddb, sub="user-1"):
    window = time.strftime("%Y-%m", time.gmtime())
    return ddb.items.get((f"USE#{sub}#{window}", "COUNTER"))


def _seed_counter(ddb, used=None, est=None, sub="user-1"):
    window = time.strftime("%Y-%m", time.gmtime())
    item = {"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}}
    if used is not None:
        item["used_usd"] = {"N": used}
    if est is not None:
        item["est_usd"] = {"N": est}
    ddb.items[(f"USE#{sub}#{window}", "COUNTER")] = item


def _rows(ddb, prefix):
    return [v for (pk, _sk), v in ddb.items.items() if pk.startswith(prefix)]


def _status(result):
    return result["http"].get("transformedGatewayResponse", {}).get("statusCode")


def _other_body(i=1):
    return {**CHAT_BODY, "messages": [{"role": "user", "content": f"another request {i}"}]}


def _warm_price(ddb, mod):
    """The price is cached per container: after this, only the admission's own calls are listed."""
    mod._catalog_entry("qwen.qwen3-32b")
    ddb.calls.clear()


def _arrives_with(ddb, mod, events):
    """Each event in `events` is handled between the next request's read and
    its write: the requests arrive together, on the same view of the counter."""
    results = []
    pending = list(events)

    def between(_tx):
        if pending:
            ev = pending.pop(0)
            results.append(mod.lambda_handler(ev, None))
    ddb.before_transact = between
    return results


def test_admission_is_one_read_and_one_write():
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    _warm_price(ddb, mod)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    assert ddb.calls == ["batch_get_item", "transact_write_items"]
    assert ddb.consistent_reads[-1] is True  # the counter as it is, not as a replica had it
    est, = _rows(ddb, "EST#")
    assert _counter(ddb)["est_usd"]["N"] == repr(float(est["usd"]["N"]))
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "1"


def test_of_two_admissions_racing_at_the_limit_one_is_admitted():
    """Both read a counter one estimate short of the limit; the first write
    takes the room, the second finds none and is refused with nothing written."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="4.999")       # one estimate (about 0.0049) reaches 5
    mod = load_interceptor(ddb)
    inner = _arrives_with(ddb, mod, [gw_event("/v1/chat/completions", _other_body(), mint_jwt())])
    outer = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in inner[0]["http"]
    assert _status(outer) == 429 and _resp_body(outer)["error"]["code"] == "quota_exceeded"
    est, = _rows(ddb, "EST#")                # the admitted one's, and only that
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(float(est["usd"]["N"]))
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "1"
    assert _deny_reasons(mod) == [("ENFORCE", "quota")]


def test_admissions_racing_below_the_limit_are_all_admitted_without_a_retry():
    """Another request's estimate does not change what this write checks
    (recorded spend), so requests that fit do not contend with each other."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="1")
    mod = load_interceptor(ddb)
    inner = _arrives_with(ddb, mod, [gw_event("/v1/chat/completions", _other_body(), mint_jwt())])
    outer = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in inner[0]["http"] and "transformedGatewayRequest" in outer["http"]
    assert ddb.calls.count("transact_write_items") == 2
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(
        sum(float(e["usd"]["N"]) for e in _rows(ddb, "EST#")))
    assert len(_rows(ddb, "EST#")) == 2 and _rows(ddb, "RPM#")[0]["n"]["N"] == "2"


@pytest.mark.parametrize("seeded", [None, "1"], ids=["no spend recorded yet", "spend recorded"])
def test_a_settlement_between_read_and_write_is_seen_and_the_write_tried_again(seeded):
    """Recorded spend moved under the write: it is decided again on the counter
    the refused write returned, with no second read."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    if seeded:
        _seed_counter(ddb, used=seeded)
    mod = load_interceptor(ddb)
    _warm_price(ddb, mod)
    moved = []

    def settle(_tx):
        if not moved:
            moved.append(1)
            _seed_counter(ddb, used="2", est="0")
    ddb.before_transact = settle
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    assert ddb.calls == ["batch_get_item", "transact_write_items", "transact_write_items"]
    assert _counter(ddb)["used_usd"]["N"] == "2" and len(_rows(ddb, "EST#")) == 1


def test_a_settlement_that_reaches_the_limit_between_read_and_write_refuses():
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="1")
    mod = load_interceptor(ddb)
    _warm_price(ddb, mod)
    ddb.before_transact = lambda _tx: _seed_counter(ddb, used="5")
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert _status(r) == 429 and _resp_body(r)["error"]["code"] == "quota_exceeded"
    assert ddb.calls == ["batch_get_item", "transact_write_items"]
    assert not _rows(ddb, "EST#") and not _rows(ddb, "RPM#")


def test_open_estimates_below_zero_count_as_zero_in_the_write_too():
    ddb = FakeDdb()
    _seed_counter(ddb, used="4.99", est="-3")
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    _seed_counter(ddb, used="5", est="-3")
    r = mod.lambda_handler(gw_event("/v1/chat/completions", _other_body(), mint_jwt()), None)
    assert _status(r) == 429


@pytest.mark.parametrize("hard", ["0", "-1"])
def test_a_hard_limit_of_zero_or_less_is_no_limit(hard):
    ddb = FakeDdb()
    _seed_counter(ddb, used="100")
    mod = load_interceptor(ddb, HARD_DEFAULT_USD=hard)
    seen = []
    ddb.before_transact = seen.append
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    assert "ConditionExpression" not in seen[0][1]["Update"]


def _conflict(ddb, times):
    left = [times]

    def conflict(tx):
        if left[0]:
            left[0] -= 1
            raise ddb.exceptions.TransactionCanceledException(
                [{"Code": "None"}, {"Code": "TransactionConflict"}, {"Code": "None"}])
    ddb.before_transact = conflict


def test_a_write_that_another_transaction_got_ahead_of_is_tried_again():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    _conflict(ddb, 2)
    with mock.patch.object(mod.time, "sleep") as sleep:
        r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    assert ddb.calls.count("transact_write_items") == 3 and sleep.call_count == 2
    assert all(0 <= c.args[0] <= mod.ADMIT_BACKOFF_S * 2 ** i for i, c in enumerate(sleep.call_args_list))
    assert len(_rows(ddb, "EST#")) == 1 and _degraded_reasons(mod) == []


def _contended(ddb, how):
    if how == "conflict":
        _conflict(ddb, 10 ** 6)
        return
    spent = [1]

    def moves(_tx):
        spent[0] += 1
        _seed_counter(ddb, used=f"0.{spent[0]:04d}")
    ddb.before_transact = moves


@pytest.mark.parametrize("how", ["conflict", "counter keeps moving"])
def test_the_retry_is_bounded_and_then_refused_with_nothing_written(how):
    """ADMIT_ATTEMPTS writes, no more. The caller's own traffic kept the counter
    busy: that is no store failure, so the request gets no grace."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    _contended(ddb, how)
    with mock.patch.object(mod.time, "sleep") as sleep:
        r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert ddb.calls.count("transact_write_items") == mod.ADMIT_ATTEMPTS == 8
    assert _status(r) == 429
    assert _resp_body(r)["error"] == {
        "message": "Too many requests at once for this user. Retry shortly.",
        "type": "rate_limit_exceeded", "code": "too_many_concurrent_requests"}
    assert r["http"]["transformedGatewayResponse"]["headers"] == {"Retry-After": "1"}
    assert _deny_reasons(mod) == [("ENFORCE", "contention")]
    assert _degraded_reasons(mod) == [] and mod._grace == {}
    assert not _rows(ddb, "EST#") and not _rows(ddb, "RPM#")
    if how == "conflict":   # a wait before each further try, none after the last; each under its ceiling
        waits = [c.args[0] for c in sleep.call_args_list]
        assert len(waits) == mod.ADMIT_ATTEMPTS - 1
        assert all(0 <= w <= min(mod.ADMIT_BACKOFF_MAX_S, mod.ADMIT_BACKOFF_S * 2 ** i) for i, w in enumerate(waits))
    else:
        assert sleep.call_count == 0


def test_the_wait_between_tries_never_passes_its_ceiling():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    _conflict(ddb, 10 ** 6)
    with mock.patch.object(mod.time, "sleep") as sleep, \
            mock.patch.object(mod.random, "uniform", side_effect=lambda lo, hi: hi) as uniform:
        mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert [c.args[0] for c in sleep.call_args_list] == [0.02, 0.04, 0.08, 0.16, 0.25, 0.25, 0.25]
    assert all(c.args[0] == 0 for c in uniform.call_args_list)


def test_observe_forwards_a_contended_request_as_it_came():
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE")
    _contended(ddb, "conflict")
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with mock.patch.object(mod.time, "sleep"):
        r = mod.lambda_handler(ev, None)
    assert _forwarded_untouched(r, ev) and _deny_reasons(mod) == [("OBSERVE", "contention")]


def _settle_oldest(ddb):
    """What the debit function's transaction does to the estimate it matched
    (the oldest OPEN row of the user and model): the row is closed and its
    amount comes off the counter's open estimates. Returns that row."""
    est = min((e for e in _rows(ddb, "EST#") if e["state"]["S"] == "OPEN"), key=lambda e: int(e["created_at"]["N"]))
    est["state"] = {"S": "SETTLED"}
    counter = _counter(ddb)
    counter["est_usd"] = {"N": repr(round(float(counter["est_usd"]["N"]) - float(est["usd"]["N"]), 10))}
    return est


class _SweeperTable:
    """The interceptor's rows as the sweeper function reads and writes them:
    its query of the estimates index, and its refund transaction."""

    def __init__(self, ddb):
        self.ddb = ddb

    def query(self, **kw):
        assert kw["IndexName"] == "estimates" and kw["KeyConditionExpression"] == "#s = :open AND created_at < :cutoff"
        cutoff = int(kw["ExpressionAttributeValues"][":cutoff"]["N"])
        return {"Items": [dict(e) for e in _rows(self.ddb, "EST#")
                          if e["state"]["S"] == "OPEN" and int(e["created_at"]["N"]) < cutoff]}

    def transact_write_items(self, TransactItems):
        est, counter = (t["Update"] for t in TransactItems)
        assert est["ConditionExpression"] == "#s = :open"
        assert counter["UpdateExpression"] == "ADD est_usd :neg SET updated_at = :now, w = :w"
        row = self.ddb.items[self.ddb._k(est["Key"])]
        assert row["state"]["S"] == "OPEN"
        row["state"] = est["ExpressionAttributeValues"][":refunded"]
        held = self.ddb.items[self.ddb._k(counter["Key"])]
        neg = float(counter["ExpressionAttributeValues"][":neg"]["N"])
        held["est_usd"] = {"N": repr(round(float(held["est_usd"]["N"]) + neg, 10))}


def _sweep(ddb, at):
    """One run of the sweeper function as it is (refund, as the stack deploys it), at time `at`."""
    env = {"TABLE": "metering", "MAX_STREAM_SECONDS": "900", "SWEEPER_MODE": "refund"}
    spec = importlib.util.spec_from_file_location("sweeper_for_interceptor", HERE.parent / "sweeper" / "index.py")
    sweeper = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, env), mock.patch("boto3.client", return_value=mock.MagicMock()):
        spec.loader.exec_module(sweeper)
    sweeper.ddb = _SweeperTable(ddb)
    with mock.patch.object(sweeper.time, "time", return_value=at):
        sweeper.handler({}, None)


def test_a_gateway_retry_reserves_again_is_forwarded_and_the_sweeper_refunds_the_second():
    """The gateway runs the function a second time for one request: the event
    is the same, and nothing in it says so. Each run reserves. One model call
    follows, so one settlement closes the older row; the other is refunded by
    the sweeper, which this change does not touch."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    _warm_price(ddb, mod)
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with mock.patch.object(mod.time, "time", return_value=time.time()):   # both runs in one second
        first = mod.lambda_handler(ev, None)
        again = mod.lambda_handler(ev, None)
    assert "transformedGatewayRequest" in again["http"] and _req_body(first) == _req_body(again)
    assert ddb.calls == ["batch_get_item", "transact_write_items"] * 2   # no step of its own for a retry
    a, b = _rows(ddb, "EST#")
    assert a["pk"] != b["pk"] and a["state"] == b["state"] == {"S": "OPEN"}
    assert {k: v for k, v in a.items() if k != "pk"} == {k: v for k, v in b.items() if k != "pk"}
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(2 * float(a["usd"]["N"]))
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "2"

    settled = _settle_oldest(ddb)
    left, = [e for e in _rows(ddb, "EST#") if e["state"]["S"] == "OPEN"]
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(float(left["usd"]["N"]))
    made = int(left["created_at"]["N"])
    _sweep(ddb, made + 900)      # not yet older than the stream limit: still held
    assert left["state"] == {"S": "OPEN"}
    _sweep(ddb, made + 901)
    assert left["state"] == {"S": "REFUNDED"} and settled["state"] == {"S": "SETTLED"}
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(0)


@pytest.mark.parametrize("rpm", ["30", "0"], ids=["the default rate", "the rate disabled"])
@pytest.mark.parametrize("bodies", ["one body", "distinct bodies"])
def test_requests_of_one_body_racing_at_the_limit_are_admitted_as_distinct_bodies_are(bodies, rpm):
    """Six requests read the same counter, with room for three estimates
    (each about 0.0049; the write holds while the open estimates are below the
    room). Three are forwarded, each on a row of its own, and three refused
    with nothing written: the same for one body sent six times as for six
    bodies, with the request rate on or off."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="4.99")
    mod = load_interceptor(ddb, RPM_LIMIT_DEFAULT=rpm)
    body = (lambda i: CHAT_BODY) if bodies == "one body" else _other_body
    events = [gw_event("/v1/chat/completions", body(i), mint_jwt()) for i in range(6)]
    inner = _arrives_with(ddb, mod, events[1:])
    outer = mod.lambda_handler(events[0], None)
    results = [*inner, outer]
    assert len(results) == 6
    forwarded = [r for r in results if "transformedGatewayRequest" in r["http"]]
    refused = [r for r in results if _status(r) == 429]
    assert len(forwarded) == 3 and len(refused) == 3
    assert all(_resp_body(r)["error"]["code"] == "quota_exceeded" for r in refused)
    ests = _rows(ddb, "EST#")
    assert len(ests) == 3 and len({e["pk"]["S"] for e in ests}) == 3
    held = float(_counter(ddb)["est_usd"]["N"])
    assert held == pytest.approx(sum(float(e["usd"]["N"]) for e in ests))
    # over the limit by less than one request's estimate, as for any three requests
    assert 5 <= 4.99 + held < 5 + max(float(e["usd"]["N"]) for e in ests)
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "3"
    assert _deny_reasons(mod) == [("ENFORCE", "quota")] * 3


def test_a_repeat_after_the_first_has_settled_reserves():
    """The first call's row is closed; the same body again in the same minute
    is not forwarded on it: it has a row of its own, and is refused when the
    settled spend has reached the limit."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    assert "transformedGatewayRequest" in mod.lambda_handler(ev, None)["http"]
    first = _settle_oldest(ddb)
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(0)
    assert "transformedGatewayRequest" in mod.lambda_handler(ev, None)["http"]
    second, = [e for e in _rows(ddb, "EST#") if e["state"]["S"] == "OPEN"]
    assert second["pk"] != first["pk"]
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(float(second["usd"]["N"]))
    _counter(ddb)["used_usd"] = {"N": "5"}     # the calls settled, and reached the limit
    r = mod.lambda_handler(ev, None)
    assert _status(r) == 429 and _resp_body(r)["error"]["code"] == "quota_exceeded"
    assert len(_rows(ddb, "EST#")) == 2


def test_the_estimate_key_is_made_once_per_request_and_not_from_the_request():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    _conflict(ddb, 2)
    seen = []
    conflict = ddb.before_transact
    ddb.before_transact = lambda tx: (seen.append(tx[0]["Put"]["Item"]["pk"]["S"]), conflict(tx))
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with mock.patch.object(mod.time, "sleep"), mock.patch.object(mod.time, "time", return_value=time.time()):
        mod.lambda_handler(ev, None)   # three tries of one request: one key
        mod.lambda_handler(ev, None)   # the same event at the same second: another
    assert len(seen) == 4 and len(set(seen[:3])) == 1 and seen[3] != seen[0]
    assert all(len(pk) == len("EST#est#") + 32 and pk.startswith("EST#est#") for pk in seen)
    assert sorted(e["pk"]["S"] for e in _rows(ddb, "EST#")) == sorted({seen[0], seen[3]})


def test_a_key_that_already_names_a_row_ends_at_the_attempts_limit():
    """No request is admitted on a row it did not write. A key that is taken
    (128 random bits: not in practice) is tried ADMIT_ATTEMPTS times and
    refused, with nothing written and no grace."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with mock.patch.object(mod, "_est_key", return_value="0" * 32) as key, \
            mock.patch.object(mod.time, "sleep") as sleep:
        assert "transformedGatewayRequest" in mod.lambda_handler(ev, None)["http"]
        ddb.calls.clear()
        r = mod.lambda_handler(ev, None)
    assert key.call_count == 2          # once per request, not once per try
    assert ddb.calls == ["batch_get_item"] + ["transact_write_items"] * mod.ADMIT_ATTEMPTS
    assert sleep.call_count == mod.ADMIT_ATTEMPTS - 1
    assert _status(r) == 429 and _resp_body(r)["error"]["code"] == "too_many_concurrent_requests"
    assert _deny_reasons(mod) == [("ENFORCE", "contention")] and _degraded_reasons(mod) == [] and mod._grace == {}
    est, = _rows(ddb, "EST#")
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(float(est["usd"]["N"]))
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "1"


def test_a_repeat_at_the_rate_limit_is_refused():
    ddb = FakeDdb()
    mod = load_interceptor(ddb, RPM_LIMIT_DEFAULT="1")
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    assert "transformedGatewayRequest" in mod.lambda_handler(ev, None)["http"]
    r = mod.lambda_handler(ev, None)
    assert _status(r) == 429 and _resp_body(r)["error"]["code"] == "rate_limit_exceeded"
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "1" and len(_rows(ddb, "EST#")) == 1


def test_a_repeat_that_finds_the_limit_reached_by_the_first_is_refused():
    """The limit keeps its meaning: what is recorded, the first request's
    estimate included, is at or above it. A gateway retry of that first
    request is such a repeat."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="4.999")
    mod = load_interceptor(ddb)
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    assert "transformedGatewayRequest" in mod.lambda_handler(ev, None)["http"]
    r = mod.lambda_handler(ev, None)
    assert _status(r) == 429 and _resp_body(r)["error"]["code"] == "quota_exceeded"
    assert len(_rows(ddb, "EST#")) == 1


def test_requests_racing_at_the_rate_limit_only_the_one_that_fits_is_admitted():
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb, RPM_LIMIT_DEFAULT="1")
    inner = _arrives_with(ddb, mod, [gw_event("/v1/chat/completions", _other_body(), mint_jwt())])
    outer = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in inner[0]["http"]
    assert _status(outer) == 429 and _resp_body(outer)["error"]["code"] == "rate_limit_exceeded"
    assert outer["http"]["transformedGatewayResponse"]["headers"]["Retry-After"] == "60"
    # the refused one left nothing: one estimate, one tick
    est, = _rows(ddb, "EST#")
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(float(est["usd"]["N"]))
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "1"


@pytest.mark.parametrize("rpm", ["0", "-1"])
def test_a_rate_limit_of_zero_or_less_is_no_limit(rpm):
    ddb = FakeDdb()
    minute = time.strftime("%Y%m%d%H%M", time.gmtime())
    ddb.items[(f"RPM#user-1#{minute}", "RPM")] = {
        "pk": {"S": f"RPM#user-1#{minute}"}, "sk": {"S": "RPM"}, "n": {"N": "500"}}
    mod = load_interceptor(ddb, RPM_LIMIT_DEFAULT=rpm)
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"] and _rows(ddb, "RPM#")[0]["n"]["N"] == "501"


def test_the_users_own_policy_sets_both_limits_of_the_write():
    ddb = FakeDdb()
    seed_pricing(ddb)
    ddb.items[("POLICY#DEFAULT", "POLICY")] = {
        "pk": {"S": "POLICY#DEFAULT"}, "sk": {"S": "POLICY"},
        "hard_limit_usd": {"N": "50"}, "rpm_limit": {"N": "50"}}
    ddb.items[("POLICY#USER#user-1", "POLICY")] = {
        "pk": {"S": "POLICY#USER#user-1"}, "sk": {"S": "POLICY"},
        "hard_limit_usd": {"N": "2"}, "rpm_limit": {"N": "7"}}
    _seed_counter(ddb, used="0.5")
    mod = load_interceptor(ddb)
    seen = []
    ddb.before_transact = seen.append
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    _put, counter, bucket = seen[0]
    assert counter["Update"]["ExpressionAttributeValues"][":room"] == {"N": "1.5"}
    assert bucket["Update"]["ExpressionAttributeValues"][":lim"] == {"N": "7"}
    # another user is on the default policy
    seen.clear()
    mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt(sub="user-2")), None)
    assert seen[0][1]["Update"]["ExpressionAttributeValues"][":room"] == {"N": "50"}
    assert seen[0][2]["Update"]["ExpressionAttributeValues"][":lim"] == {"N": "50"}


def test_the_same_body_from_two_users_is_two_estimates():
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    for sub in ("user-1", "user-2"):
        r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt(sub=sub)), None)
        assert "transformedGatewayRequest" in r["http"]
    assert sorted(e["sub"]["S"] for e in _rows(ddb, "EST#")) == ["user-1", "user-2"]
    assert float(_counter(ddb, "user-1")["est_usd"]["N"]) > 0 and float(_counter(ddb, "user-2")["est_usd"]["N"]) > 0


def test_a_request_with_no_room_and_no_place_in_the_bucket_gets_the_quota_answer():
    """Both of the write's conditions fail at once: the counter is decided first."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="4.9999")
    mod = load_interceptor(ddb, RPM_LIMIT_DEFAULT="1")
    inner = _arrives_with(ddb, mod, [gw_event("/v1/chat/completions", _other_body(), mint_jwt())])
    outer = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in inner[0]["http"]
    assert _status(outer) == 429 and _resp_body(outer)["error"]["code"] == "quota_exceeded"
    assert len(_rows(ddb, "EST#")) == 1 and _rows(ddb, "RPM#")[0]["n"]["N"] == "1"


def test_a_counter_removed_between_the_read_and_the_write_is_decided_as_empty():
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="1")
    mod = load_interceptor(ddb)
    window = time.strftime("%Y-%m", time.gmtime())
    once = [True]

    def removed(_tx):
        if once.pop() if once else False:
            del ddb.items[(f"USE#user-1#{window}", "COUNTER")]
    ddb.before_transact = removed
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    assert "transformedGatewayRequest" in r["http"]
    assert ddb.calls.count("transact_write_items") == 2 and ddb.calls.count("batch_get_item") == 2  # price, state
    assert "used_usd" not in _counter(ddb) and float(_counter(ddb)["est_usd"]["N"]) > 0


def test_observe_still_records_a_request_it_would_have_refused():
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="6.0")
    mod = load_interceptor(ddb, enforce="OBSERVE", RPM_LIMIT_DEFAULT="1")
    r = mod.lambda_handler(gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()), None)
    r2 = mod.lambda_handler(gw_event("/v1/chat/completions", _other_body(), mint_jwt(sub="user-2")), None)
    r3 = mod.lambda_handler(gw_event("/v1/chat/completions", _other_body(2), mint_jwt(sub="user-2")), None)
    assert all("transformedGatewayRequest" in x["http"] for x in (r, r2, r3))
    assert _deny_reasons(mod) == [("OBSERVE", "quota"), ("OBSERVE", "rate")]
    assert len(_rows(ddb, "EST#")) == 3
    assert float(_counter(ddb)["est_usd"]["N"]) > 0
    assert sorted(x["n"]["N"] for x in _rows(ddb, "RPM#")) == ["1", "2"]


def test_observe_records_a_row_for_each_refused_repeat():
    """Over the limit in OBSERVE: the same body twice is forwarded twice and
    recorded twice, each on a row of its own."""
    ddb = FakeDdb()
    seed_pricing(ddb)
    _seed_counter(ddb, used="6.0")
    mod = load_interceptor(ddb, enforce="OBSERVE", RPM_LIMIT_DEFAULT="1")
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    results = [mod.lambda_handler(ev, None) for _ in range(3)]
    assert all("transformedGatewayRequest" in r["http"] for r in results)
    assert _deny_reasons(mod) == [("OBSERVE", "quota")] * 3
    ests = _rows(ddb, "EST#")
    assert len(ests) == 3 and len({e["pk"]["S"] for e in ests}) == 3
    assert float(_counter(ddb)["est_usd"]["N"]) == pytest.approx(sum(float(e["usd"]["N"]) for e in ests))
    assert _rows(ddb, "RPM#")[0]["n"]["N"] == "3"


# ── a failed admission write is a store failure ─────────────────────────────

def _write_fails(ddb, how):
    if how == "the call raises":
        return mock.patch.object(ddb, "transact_write_items", side_effect=RuntimeError("write refused"))
    cancel = ddb.exceptions.TransactionCanceledException(
        [{"Code": "None"}, {"Code": "ThrottlingError"}, {"Code": "None"}])
    if how == "cancelled with no reasons":
        cancel = ddb.exceptions.TransactionCanceledException([])
    if how == "cancelled with no item at fault":
        cancel = ddb.exceptions.TransactionCanceledException([{"Code": "None"}] * 3)
    return mock.patch.object(ddb, "transact_write_items", side_effect=cancel)


WRITE_FAILURES = ["the call raises", "cancelled for a cause that is no condition", "cancelled with no reasons",
                  "cancelled with no item at fault"]


@pytest.mark.parametrize("how", WRITE_FAILURES)
def test_enforce_forwards_a_failed_admission_write_within_the_grace_then_refuses(how):
    ddb = FakeDdb()
    mod = load_interceptor(ddb)  # GRACE_REQUESTS=2
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with _write_fails(ddb, how):
        results = [mod.lambda_handler(ev, None) for _ in range(3)]
    # within the grace: forwarded as an admitted request is, without its estimate
    admitted = load_interceptor(FakeDdb()).lambda_handler(ev, None)
    assert results[0] == admitted and results[1] == admitted
    assert _req_body(results[0])["max_tokens"] == 8192
    assert _status(results[2]) == 503
    assert _resp_body(results[2])["error"]["code"] == "metering_unavailable"
    assert _degraded_reasons(mod) == ["store"] * 3 and _deny_reasons(mod) == [("ENFORCE", "store")]
    assert _no_state_written(ddb)


def test_observe_forwards_a_failed_admission_write_past_the_grace():
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE")
    ev = gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt())
    with _write_fails(ddb, "the call raises"):
        results = [mod.lambda_handler(ev, None) for _ in range(3)]
    assert all("transformedGatewayRequest" in r["http"] for r in results)
    assert _forwarded_untouched(results[2], ev)  # past the grace: as it came
    assert _degraded_reasons(mod) == ["store"] * 3 and _deny_reasons(mod) == [("OBSERVE", "store")]
    assert _no_state_written(ddb)


# ── the output-token field ──────────────────────────────────────────────────

BAD_OUTPUT_TOKENS = {
    "negative": -1, "zero": 0, "a fraction": 1.5, "text": "abc", "a number as text": "100",
    "empty text": "", "a list": [1], "an object": {"n": 1}, "true": True, "false": False,
    "not a number (NaN)": float("nan"), "infinity": float("inf"), "a negative whole float": -5.0,
}
LANE_CASES = {
    "chat/completions": ("/v1/chat/completions", "max_tokens", "OpenAI-Project"),
    "responses": ("/v1/responses", "max_output_tokens", "OpenAI-Project"),
    "messages": ("/v1/messages", "max_tokens", "anthropic-workspace-id"),
}


@pytest.mark.parametrize("lane", LANE_CASES)
@pytest.mark.parametrize("case", BAD_OUTPUT_TOKENS)
def test_an_output_token_limit_that_is_no_positive_integer_is_a_400(case, lane):
    path, field, _header = LANE_CASES[lane]
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event(path, {**CHAT_BODY, field: BAD_OUTPUT_TOKENS[case]}, mint_jwt()), None)
    assert _status(r) == 400
    assert _resp_body(r)["error"] == {
        "message": "The output-token limit (max_tokens or max_output_tokens) must be a positive integer.",
        "type": "invalid_request_error", "code": "invalid_output_tokens"}
    assert _deny_reasons(mod) == [("ENFORCE", "output_tokens")]
    assert _degraded_reasons(mod) == [] and mod._grace == {}
    assert _no_state_written(ddb) and ddb.calls == []


def test_observe_forwards_a_bad_output_token_limit_as_it_came():
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE")
    ev = gw_event("/v1/chat/completions", {**CHAT_BODY, "max_tokens": -1}, mint_jwt())
    assert _forwarded_untouched(mod.lambda_handler(ev, None), ev)
    assert _deny_reasons(mod) == [("OBSERVE", "output_tokens")] and _no_state_written(ddb)


def test_the_other_lanes_field_is_not_this_lanes_limit():
    """`max_tokens` on the responses lane is not the field that lane reads."""
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event("/v1/responses", {**CHAT_BODY, "max_tokens": -1}, mint_jwt()), None)
    assert _req_body(r)["max_output_tokens"] == 8192 and _req_body(r)["max_tokens"] == -1


GOOD_OUTPUT_TOKENS = {
    "absent": (None, 8192), "null": ("null", 8192), "one": (1, 1), "under the clamp": (100, 100),
    "the clamp": (8192, 8192), "over the clamp": (8193, 8192), "far over": (10 ** 30, 8192),
    "a whole float": (256.0, 256), "a whole float over the clamp": (1e300, 8192),
}


@pytest.mark.parametrize("lane", LANE_CASES)
@pytest.mark.parametrize("case", GOOD_OUTPUT_TOKENS)
def test_the_estimate_and_the_forwarded_body_carry_the_same_output_token_limit(case, lane):
    path, field, _header = LANE_CASES[lane]
    sent, expected = GOOD_OUTPUT_TOKENS[case]
    body = dict(CHAT_BODY)
    if sent == "null":
        body[field] = None
    elif sent is not None:
        body[field] = sent
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(gw_event(path, body, mint_jwt()), None)
    forwarded = _req_body(r)[field]
    assert forwarded == expected and type(forwarded) is int
    est, = _rows(ddb, "EST#")
    body_bytes = len(json.dumps(body).encode())
    assert float(est["usd"]["N"]) == pytest.approx(
        round((body_bytes // 4) * 0.15e-06 + expected * 0.6e-06, 8), abs=1e-12)


def test_a_small_estimate_is_stored_in_plain_notation():
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb)
    mod.lambda_handler(gw_event("/v1/chat/completions", {**CHAT_BODY, "max_tokens": 1}, mint_jwt()), None)
    est, = _rows(ddb, "EST#")
    assert "e" not in est["usd"]["N"].lower() and 0 < float(est["usd"]["N"]) < 1e-4


# ── the lane is decided once, from the path ─────────────────────────────────

PATH_FORMS = {
    "plain": "{p}",
    "trailing slash": "{p}/",
    "trailing slashes": "{p}///",
    "query string": "{p}?api-version=1",
    "query string after a slash": "{p}/?a=/v1/models",
    "fragment": "{p}#top",
    "query and fragment": "{p}?a=1#top",
    "white space after": "{p} \t\n",
    "white space around": "  {p}  ",
    "white space before the query": "{p} ?a=1",
    "slash then white space": "{p}/ ",
    "upper case": "{P}",
    "mixed case with a query": "{M}/?x=1",
}


def _path_form(form, path):
    return PATH_FORMS[form].format(p=path, P=path.upper(), M=path.title())


@pytest.mark.parametrize("lane", LANE_CASES)
@pytest.mark.parametrize("form", PATH_FORMS)
def test_every_form_of_an_inference_path_is_metered_on_its_own_lane(form, lane):
    path, field, header = LANE_CASES[lane]
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    assert mod._lane(_path_form(form, path)) == lane
    r = mod.lambda_handler(gw_event(_path_form(form, path), dict(CHAT_BODY), mint_jwt()), None)
    out = r["http"]["transformedGatewayRequest"]
    body = _req_body(r)
    other = "max_tokens" if field == "max_output_tokens" else "max_output_tokens"
    assert body[field] == 8192 and other not in body
    assert out["headers"] == {header: "proj_eng"}
    assert ("stream_options" in body) == (lane == "chat/completions")
    est, = _rows(ddb, "EST#")
    assert est["lane"]["S"] == lane
    assert len(_rows(ddb, "RPM#")) == 1 and _counter(ddb) is not None


@pytest.mark.parametrize("lane", LANE_CASES)
@pytest.mark.parametrize("form", PATH_FORMS)
def test_every_form_of_an_inference_path_is_refused_without_a_token_in_enforce(form, lane):
    mod = load_interceptor(FakeDdb())
    r = mod.lambda_handler(gw_event(_path_form(form, LANE_CASES[lane][0]), dict(CHAT_BODY), None), None)
    assert _status(r) == 401 and _deny_reasons(mod) == [("ENFORCE", "no_token")]


@pytest.mark.parametrize("form", ["query string", "white space after", "upper case"])
def test_an_unhandled_error_on_any_form_of_an_inference_path_is_refused(form):
    mod = load_interceptor(FakeDdb())
    ev = gw_event(_path_form(form, "/v1/messages"), CHAT_BODY, mint_jwt())
    with _fail_outermost(mod):
        r = mod.lambda_handler(ev, None)
    assert _status(r) == 500 and _resp_body(r) == OPAQUE


# Paths that name no lane and are not the models listing.
NO_LANE = [
    "/v1/embeddings", "/v1/completions", "/v1/chat/completions/extra", "/v1/chat", "/v1/completions/chat",
    "/v1/messages/count_tokens", "/v1/messages/batches", "/v1/xmessages", "/v1/responses/compact",
    "/v1/responses/input_tokens", "/v1/responses/resp_1/cancel", "/v1/responses%20", "/v1/responses%2F",
    "/v1/files#/responses", "/v1/files?next=/v1/messages", "/v1/images/generations", "/v1/moderations",
    "/v1/audio/speech", "/v1/conversations", "/v1/models/a-model", "/v1/modelsx", "/openai/v1/embeddings",
    "/model/a-model/invoke", "/model/a-model/invoke-with-response-stream", "/model/bedrock/a-model/invoke",
    "/model/a-model/converse", "/model/a-model/converse-stream", "/model/a-model/count-tokens",
    "/model/messages/invoke", "/model/a-model/invoke?next=/v1/models", "/model/a-model/invoke#/v1/messages",
    "/async-invoke", "/mcp", "/", "", "   ", "messages", "models", "responses", "chat/completions",
    "?/v1/messages", "#/v1/models", None, 7, ["/v1/messages"], {"path": "/v1/models"},
]
# Forms of the models listing: answered by the interceptor, in both modes.
MODELS_LISTING = [
    "/v1/models", "/v1/models/", "/V1/Models", " /v1/models ", "/v1/models?limit=5",
    "/v1/models?next=/chat/completions", "/v1/models#/v1/messages", "/openai/v1/models",
]


def _event_with_path(path, token=None):
    ev = gw_event("/placeholder", dict(CHAT_BODY), token)
    ev["http"]["gatewayRequest"]["path"] = path
    return ev


@pytest.mark.parametrize("path", NO_LANE, ids=repr)
@pytest.mark.parametrize("token", [None, "valid"], ids=["no token", "a valid token"])
def test_a_path_in_no_lane_is_refused_in_enforce(path, token):
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    assert mod._lane(path) is None and not mod._is_models(path)
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(_event_with_path(path, mint_jwt() if token else None), None)
    assert set(r["http"]) == {"transformedGatewayResponse"}
    assert _status(r) == 404
    assert _resp_body(r) == {"error": {
        "message": mod.REFUSALS["path"][3], "type": "invalid_request_error", "code": "unsupported_path"}}
    assert _deny_reasons(mod) == [("ENFORCE", "path")] and _degraded_reasons(mod) == []
    (entry,) = _decisions(info)
    assert (entry["decision"], entry["reason"], entry["sub"]) == ("deny", "path", "unknown")
    # refused before the token is read or the table is touched
    assert ddb.calls == [] and _no_state_written(ddb)


@pytest.mark.parametrize("path", NO_LANE, ids=repr)
def test_observe_forwards_a_path_in_no_lane_as_it_came_and_counts_it(path):
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE")
    ev = _event_with_path(path)
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(ev, None)
    assert _forwarded_untouched(r, ev)
    assert _deny_reasons(mod) == [("OBSERVE", "path")]
    (entry,) = _decisions(info)
    assert (entry["decision"], entry["mode"], entry["reason"]) == ("deny", "OBSERVE", "path")
    assert ddb.calls == [] and _no_state_written(ddb)


@pytest.mark.parametrize("event", [
    {}, {"http": {}}, {"http": {"gatewayRequest": {}}}, {"mcp": None}, {"other": {"gatewayRequest": {}}},
], ids=["an empty event", "no request", "a request with no path", "an mcp key with no part", "neither part"])
def test_an_event_that_names_no_path_is_refused_as_a_path_in_no_lane(event):
    mod = load_interceptor(FakeDdb())
    r = mod.lambda_handler(event, None)
    assert _status(r) == 404 and "transformedGatewayRequest" not in r["http"]
    assert _deny_reasons(mod) == [("ENFORCE", "path")]
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    assert mod.lambda_handler(event, None) == {"interceptorOutputVersion": "1.0", "http": {}}
    assert _deny_reasons(mod) == [("OBSERVE", "path")]


@pytest.mark.parametrize("path", MODELS_LISTING)
@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
def test_every_form_of_the_models_listing_is_answered_here_and_never_forwarded(path, mode):
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce=mode)
    assert mod._lane(path) is None and mod._is_models(path)
    r = mod.lambda_handler(_event_with_path(path), None)
    assert set(r["http"]) == {"transformedGatewayResponse"} and _status(r) == 200
    assert [m["id"] for m in _resp_body(r)["data"]] == ["bedrock/qwen.qwen3-32b"]
    assert _deny_reasons(mod) == [] and ddb.calls == []


@pytest.mark.parametrize("lane", LANE_CASES)
@pytest.mark.parametrize("form, listing", [
    ("{p}/models", True), ("{p}/models/", True), ("{p}?x=/v1/models", False), ("/v1/models{p}", False),
])
def test_a_path_is_a_lane_or_the_models_listing_by_how_it_ends(form, listing, lane):
    """One reading of the path decides both, so no path is a lane and the listing at once."""
    path = form.format(p=LANE_CASES[lane][0])
    mod = load_interceptor(FakeDdb())
    assert mod._is_models(path) is listing
    assert mod._lane(path) == (None if listing else lane)
    r = mod.lambda_handler(_event_with_path(path), None)
    if listing:
        assert _status(r) == 200 and _deny_reasons(mod) == []
    else:
        assert _status(r) == 401 and _deny_reasons(mod) == [("ENFORCE", "no_token")]


def _every_path():
    """(path, the lane it is expected on or None, whether it is expected to be the listing)"""
    lanes = [(_path_form(form, LANE_CASES[lane][0]), lane, False) for lane in LANE_CASES for form in PATH_FORMS]
    return lanes + [(p, None, True) for p in MODELS_LISTING] + [(p, None, False) for p in NO_LANE]


@pytest.mark.parametrize("path, lane, listing", _every_path(), ids=repr)
def test_in_enforce_only_a_metered_lane_request_is_forwarded(path, lane, listing):
    """Every path is in a lane, is the models listing, or is refused; and of
    the three only the lane, once metered, hands the gateway a request."""
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    r = mod.lambda_handler(_event_with_path(path, mint_jwt()), None)
    assert (mod._lane(path), mod._is_models(path)) == (lane, listing)
    if lane:
        assert set(r["http"]) == {"transformedGatewayRequest"}
        est, = _rows(ddb, "EST#")
        assert est["lane"]["S"] == lane
    elif listing:
        assert _status(r) == 200 and "transformedGatewayRequest" not in r["http"]
    else:
        assert _status(r) == 404 and "transformedGatewayRequest" not in r["http"]
        assert _deny_reasons(mod) == [("ENFORCE", "path")]


def test_a_path_that_is_not_text_names_no_lane():
    mod = load_interceptor(FakeDdb())
    assert mod._lane(None) is None and mod._lane(["/v1/messages"]) is None
    assert not mod._is_models(None) and not mod._is_models(["/v1/models"])


# ── an MCP request: on no lane, read and answered under `mcp` ───────────────
# The gateway hands a request for an MCP target to the interceptor under `mcp`,
# with no `http` part, and takes the answer only under `mcp`.

def mcp_event(body=None, response=None, token="valid"):
    """An MCP event with the keys the gateway sends: `interceptorInputVersion`
    and `mcp`; under it `gatewayRequest`, `gatewayResponse` (None in the
    request phase) and `rawGatewayRequest`; the request's `body` a JSON object."""
    body = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"} if body is None else body
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if token:
        headers["authorization"] = f"Bearer {mint_jwt()}"
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "rawGatewayRequest": {"body": json.dumps(body)},
            "gatewayRequest": {
                "path": "/mcp", "httpMethod": "POST", "headers": headers, "context": None, "body": body,
            },
            "gatewayResponse": response,
        },
    }


MCP_RESPONSE = {"statusCode": 200, "headers": {"Mcp-Session-Id": "s-1"},
                "body": {"jsonrpc": "2.0", "id": 7, "result": {"tools": []}}}


def _mcp_passed_on(result, event):
    """The MCP request goes on exactly as it came, in the MCP shape."""
    return result == {"interceptorOutputVersion": "1.0", "mcp": {
        "transformedGatewayRequest": {"body": event["mcp"]["gatewayRequest"]["body"]}}}


def _mcp_response_passed_on(result, event):
    resp = event["mcp"]["gatewayResponse"]
    return result == {"interceptorOutputVersion": "1.0", "mcp": {
        "transformedGatewayResponse": {"statusCode": resp["statusCode"], "body": resp["body"]}}}


def _mcp_refused(result, mod, rpc_id, reason="path"):
    """Answered in the MCP shape, not forwarded: a JSON-RPC error with the
    request's id, as an object (not base64), with a status below 500."""
    _http_status, etype, code, message, _headers = mod.REFUSALS[reason]
    assert set(result) == {"interceptorOutputVersion", "mcp"} and result["interceptorOutputVersion"] == "1.0"
    assert set(result["mcp"]) == {"transformedGatewayResponse"}
    resp = result["mcp"]["transformedGatewayResponse"]
    assert set(resp) == {"statusCode", "body"}
    assert resp["statusCode"] == 200  # as docs/METERING.md has it; never 404, never 5xx
    assert set(resp["body"]) == {"jsonrpc", "id", "error"}  # an error response: no `result`
    assert resp["body"]["jsonrpc"] == "2.0"
    assert resp["body"]["id"] == rpc_id and type(resp["body"]["id"]) is type(rpc_id)
    assert resp["body"]["error"] == {
        "code": {"path": -32600, "internal": -32603}[reason], "message": message,
        "data": {"type": etype, "code": code},
    }
    assert resp["body"]["error"]["data"] == {
        "path": {"type": "invalid_request_error", "code": "unsupported_path"},
        "internal": {"type": "internal_error", "code": "internal_error"},
    }[reason]
    assert {"path": "The request named another path", "internal": "could not be processed"}[reason] in message
    json.dumps(result, allow_nan=False)  # what the function returns must be JSON
    return True


@pytest.mark.parametrize("token", [None, "valid"], ids=["no token", "a valid token"])
def test_enforce_refuses_an_mcp_request_as_a_path_in_the_mcp_shape(token):
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    ev = mcp_event(token=token)
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(ev, None)
    assert _mcp_refused(r, mod, 7)
    assert r["mcp"]["transformedGatewayResponse"]["body"]["error"]["data"]["code"] == "unsupported_path"
    assert _deny_reasons(mod) == [("ENFORCE", "path")] and _degraded_reasons(mod) == []
    (entry,) = _decisions(info)
    assert entry == {"decision": "deny", "mode": "ENFORCE", "reason": "path", "sub": "unknown", "path": "/mcp"}
    # refused before the token is read or the table is touched
    assert ddb.calls == [] and _no_state_written(ddb)


def test_observe_passes_an_mcp_request_on_in_the_mcp_shape_and_counts_it():
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE")
    ev = mcp_event({"jsonrpc": "2.0", "id": "a-1", "method": "tools/call",
                    "params": {"name": "t", "arguments": {"q": "x"}}})
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(ev, None)
    assert _mcp_passed_on(r, ev)
    assert _deny_reasons(mod) == [("OBSERVE", "path")] and _degraded_reasons(mod) == []
    (entry,) = _decisions(info)
    assert entry == {"decision": "deny", "mode": "OBSERVE", "reason": "path", "sub": "unknown", "path": "/mcp"}
    assert ddb.calls == [] and _no_state_written(ddb)


@pytest.mark.parametrize("body, rpc_id", [
    ({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}, 7),
    ({"jsonrpc": "2.0", "id": "req-9", "method": "initialize", "params": {}}, "req-9"),
    ({"jsonrpc": "2.0", "id": 0, "method": "ping"}, 0),
    ({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}, 1.5),
    ({"jsonrpc": "2.0", "id": float("inf"), "method": "ping"}, None),
    ({"jsonrpc": "2.0", "id": float("nan"), "method": "ping"}, None),
    ({"jsonrpc": "2.0", "method": "notifications/initialized"}, None),
    ({"jsonrpc": "2.0", "id": True, "method": "tools/list"}, None),
    ({"jsonrpc": "2.0", "id": {"a": 1}, "method": "tools/list"}, None),
    ([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}], None),
    ("not an object", None),
], ids=["a number", "a string", "zero", "a fraction", "infinity", "not a number", "a notification", "a boolean",
        "an object", "a batch", "a body that is text"])
def test_the_refusal_of_an_mcp_request_carries_its_id(body, rpc_id):
    mod = load_interceptor(FakeDdb())
    assert _mcp_refused(mod.lambda_handler(mcp_event(body), None), mod, rpc_id)
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    ev = mcp_event(body)
    assert _mcp_passed_on(mod.lambda_handler(ev, None), ev)


@pytest.mark.parametrize("body", [[], "", 0, False], ids=repr)
def test_observe_passes_on_an_mcp_body_that_is_empty_but_present_as_it_came(body):
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    ev = mcp_event()
    ev["mcp"]["gatewayRequest"]["body"] = body
    r = mod.lambda_handler(ev, None)
    passed = r["mcp"]["transformedGatewayRequest"]["body"]
    assert passed == body and type(passed) is type(body)


def test_the_decision_line_of_an_mcp_request_carries_its_own_path_cut_to_200_characters():
    for mode in ("ENFORCE", "OBSERVE"):
        mod = load_interceptor(FakeDdb(), enforce=mode)
        ev = mcp_event()
        ev["mcp"]["gatewayRequest"]["path"] = "/mcp/" + "x" * 400
        with mock.patch.object(mod.log, "info") as info:
            mod.lambda_handler(ev, None)
        (entry,) = _decisions(info)
        assert entry["path"] == ("/mcp/" + "x" * 400)[:200]


@pytest.mark.parametrize("empty", [None, {}, "", 0, False], ids=repr)
def test_an_mcp_event_with_an_empty_response_is_in_the_request_phase(empty):
    """As under `http`: only a response that carries something makes the response phase."""
    mod = load_interceptor(FakeDdb())
    assert _mcp_refused(mod.lambda_handler(mcp_event(response=empty), None), mod, 7)
    assert _deny_reasons(mod) == [("ENFORCE", "path")]
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    ev = mcp_event(response=empty)
    assert _mcp_passed_on(mod.lambda_handler(ev, None), ev)
    assert _deny_reasons(mod) == [("OBSERVE", "path")]


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
@pytest.mark.parametrize("response, passed", [
    ({"statusCode": 200}, {"statusCode": 200, "body": {}}),
    ({"statusCode": None, "body": {"a": 1}}, {"statusCode": 200, "body": {"a": 1}}),
    ({"statusCode": True, "body": {"a": 1}}, {"statusCode": 200, "body": {"a": 1}}),
    ({"statusCode": 404, "body": {"a": 1}}, {"statusCode": 404, "body": {"a": 1}}),
    ("not-a-map", {"statusCode": 200, "body": {}}),
], ids=["no body", "a status of null", "a status that is no number", "another status", "a response that is not a map"])
def test_an_mcp_response_that_lacks_a_part_is_still_passed_on_in_the_mcp_shape(mode, response, passed):
    mod = load_interceptor(FakeDdb(), enforce=mode)
    r = mod.lambda_handler(mcp_event(response=response), None)
    assert r == {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": passed}}
    assert _deny_reasons(mod) == []


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
def test_the_response_phase_of_an_mcp_event_is_passed_on(mode):
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce=mode)
    ev = mcp_event(response=dict(MCP_RESPONSE))
    r = mod.lambda_handler(ev, None)
    assert _mcp_response_passed_on(r, ev)
    assert _deny_reasons(mod) == [] and ddb.calls == []
    # a later event of a streamed response carries no status of its own
    ev = mcp_event(response={"isStreamingResponse": True, "body": MCP_RESPONSE["body"]})
    r = mod.lambda_handler(ev, None)
    assert r["mcp"] == {"transformedGatewayResponse": {"statusCode": 200, "body": MCP_RESPONSE["body"]}}


@pytest.mark.parametrize("event", [
    {"mcp": {}},
    {"mcp": {"gatewayRequest": None, "gatewayResponse": None}},
    {"mcp": {"gatewayRequest": "not-a-map"}},
    {"mcp": {"gatewayRequest": {"path": None, "headers": "not-a-map"}}},
], ids=["an empty part", "no request", "a request that is not a map", "no body and no path"])
def test_an_mcp_event_that_carries_no_request_is_still_answered_in_the_mcp_shape(event):
    mod = load_interceptor(FakeDdb())
    assert _mcp_refused(mod.lambda_handler(event, None), mod, None)
    assert _deny_reasons(mod) == [("ENFORCE", "path")] and _degraded_reasons(mod) == []
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    assert mod.lambda_handler(event, None) == {
        "interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayRequest": {"body": {}}}}
    assert _deny_reasons(mod) == [("OBSERVE", "path")]


def test_an_unhandled_error_on_an_mcp_request_is_answered_in_the_mcp_shape():
    mod = load_interceptor(FakeDdb())
    ev = mcp_event()
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom: secret detail")):
        r = mod.lambda_handler(ev, None)
    assert _mcp_refused(r, mod, 7)
    assert "boom" not in json.dumps(r) and "RuntimeError" not in json.dumps(r)
    assert _deny_reasons(mod) == [("ENFORCE", "path")] and _degraded_reasons(mod) == ["outer"]
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")):
        assert _mcp_passed_on(mod.lambda_handler(ev, None), ev)
    assert _deny_reasons(mod) == [("OBSERVE", "path")] and _degraded_reasons(mod) == ["outer"]
    for mode in ("ENFORCE", "OBSERVE"):
        mod = load_interceptor(FakeDdb(), enforce=mode)
        response_phase = mcp_event(response=dict(MCP_RESPONSE))
        with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")):
            assert _mcp_response_passed_on(mod.lambda_handler(response_phase, None), response_phase)
        assert _deny_reasons(mod) == [] and _degraded_reasons(mod) == ["outer"]


def test_when_even_the_last_resort_fails_an_mcp_event_is_answered_in_the_mcp_shape():
    ev = mcp_event()
    response_phase = mcp_event(response=dict(MCP_RESPONSE))

    def both_fail(mod):
        """The decision line cannot be written: _handle raises, then _unhandled."""
        return mock.patch.object(mod.log, "info", side_effect=RuntimeError("boom: secret detail"))

    mod = load_interceptor(FakeDdb())
    with both_fail(mod):
        r = mod.lambda_handler(ev, None)
    assert _mcp_refused(r, mod, 7, reason="internal")
    assert "boom" not in json.dumps(r)
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")), \
            mock.patch.object(mod, "_unhandled", side_effect=RuntimeError("boom again")):
        assert _mcp_response_passed_on(mod.lambda_handler(response_phase, None), response_phase)
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    with both_fail(mod):
        assert _mcp_passed_on(mod.lambda_handler(ev, None), ev)
    with mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")), \
            mock.patch.object(mod, "_unhandled", side_effect=RuntimeError("boom again")):
        assert _mcp_response_passed_on(mod.lambda_handler(response_phase, None), response_phase)


def _http_events():
    """One http event of each kind of answer: a lane, the listing, another path, the response phase."""
    response_phase = gw_event("/v1/chat/completions", CHAT_BODY, None)
    response_phase["http"]["gatewayResponse"] = {"statusCode": 200}
    return [
        gw_event("/v1/chat/completions", CHAT_BODY, mint_jwt()),
        gw_event("/v1/chat/completions", CHAT_BODY, None),
        gw_event("/v1/models", None, None),
        gw_event("/v1/embeddings", {"model": "x", "input": "y"}, None),
        response_phase, {}, None,
    ]


def _mcp_events():
    return [mcp_event(), mcp_event(token=None), mcp_event(response=dict(MCP_RESPONSE)), {"mcp": {}}]


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
@pytest.mark.parametrize("fail", [None, "_handle", "_unhandled"],
                         ids=["nothing fails", "the handler fails", "the last resort"])
def test_an_answer_is_in_the_shape_of_its_event_and_no_other(mode, fail):
    ddb = FakeDdb()
    seed_pricing(ddb)
    for events, shape, other in ((_mcp_events(), "mcp", "http"), (_http_events(), "http", "mcp")):
        for ev in events:
            mod = load_interceptor(ddb, enforce=mode)
            patches = []
            if fail:
                patches.append(mock.patch.object(mod, "_handle", side_effect=RuntimeError("boom")))
            if fail == "_unhandled":
                patches.append(mock.patch.object(mod, "_unhandled", side_effect=RuntimeError("boom again")))
            for p in patches:
                p.start()
            try:
                r = mod.lambda_handler(ev, None)
            finally:
                for p in patches:
                    p.stop()
            assert set(r) == {"interceptorOutputVersion", shape}, (ev, r)
            assert other not in r


def test_an_event_with_an_http_part_is_read_as_http_whatever_else_it_carries():
    mod = load_interceptor(FakeDdb())
    ev = gw_event("/v1/embeddings", {"model": "x", "input": "y"}, None)
    ev["mcp"] = mcp_event()["mcp"]
    r = mod.lambda_handler(ev, None)
    assert set(r) == {"interceptorOutputVersion", "http"} and _status(r) == 404


@pytest.mark.parametrize("http", [{}, None], ids=repr)
def test_an_mcp_event_with_an_empty_http_part_is_read_as_mcp(http):
    ev = mcp_event()
    ev["http"] = http
    mod = load_interceptor(FakeDdb())
    assert _mcp_refused(mod.lambda_handler(ev, None), mod, 7)
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    assert _mcp_passed_on(mod.lambda_handler(ev, None), ev)


# ── the service tier a request is forwarded asking for ──────────────────────

LANE_PATHS = {"chat/completions": "/v1/chat/completions", "responses": "/v1/responses",
              "messages": "/v1/messages"}


def _tier_rewrites(mod):
    """(Mode, Lane) of every Metering/TierRewrites datapoint the module sent."""
    out = []
    for call in mod.cw.put_metric_data.call_args_list:
        for datum in call.kwargs["MetricData"]:
            if datum["MetricName"] == "TierRewrites":
                dims = {d["Name"]: d["Value"] for d in datum["Dimensions"]}
                out.append((dims["Mode"], dims["Lane"]))
    return out


def _tier_body(tier):
    return {"model": "bedrock/qwen.qwen3-32b", "messages": [{"role": "user", "content": "hi"}],
            "service_tier": tier}


# what a body asks for that is not the standard tier: the item's two values on
# each lane they are taken on, the other tier names, a name no tier has, and
# values that are not a name
OTHER_TIERS = [(lane, tier) for lane in LANE_PATHS for tier in
               ("priority", "flex", "auto", "scale", "reserved", "Default", "", None, 7, {"type": "priority"})]
OTHER_TIERS += [("responses", "ultrafast"), ("messages", "default")]


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
@pytest.mark.parametrize("lane,tier", OTHER_TIERS, ids=[f"{l}:{t!r}" for l, t in OTHER_TIERS])
def test_a_request_for_another_tier_is_forwarded_asking_for_standard(lane, tier, mode):
    ddb = FakeDdb()
    seed_pricing(ddb)
    mod = load_interceptor(ddb, enforce=mode)
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(gw_event(LANE_PATHS[lane], _tier_body(tier), mint_jwt()), None)
    body = _req_body(r)
    assert "service_tier" not in body  # no tier named: served at standard
    assert body["messages"] == _tier_body(tier)["messages"] and body["model"] == "bedrock/qwen.qwen3-32b"
    assert "transformedGatewayResponse" not in r["http"]  # rewritten, not refused
    assert _tier_rewrites(mod) == [(mode, lane)]
    assert _deny_reasons(mod) == []
    asked = tier if isinstance(tier, str) else type(tier).__name__
    rewrite, decision = _decisions(info)
    assert rewrite == {"decision": "tier_rewrite", "mode": mode, "lane": lane, "asked": asked,
                       "path": LANE_PATHS[lane]}
    assert (decision["decision"], decision["sub"], decision["tier_asked"]) == ("allow", "user-1", asked)
    # metered as any other request: one estimate
    assert len(_rows(ddb, "EST#")) == 1


STANDARD_NAMES = [("chat/completions", "default"), ("responses", "default"), ("messages", "standard_only")]


@pytest.mark.parametrize("lane,tier", STANDARD_NAMES, ids=[f"{l}:{t}" for l, t in STANDARD_NAMES])
def test_a_request_for_the_standard_tier_keeps_its_field_and_is_not_counted(lane, tier):
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    with mock.patch.object(mod.log, "info") as info:
        r = mod.lambda_handler(gw_event(LANE_PATHS[lane], _tier_body(tier), mint_jwt()), None)
    assert _req_body(r)["service_tier"] == tier
    assert _tier_rewrites(mod) == []
    (decision,) = _decisions(info)
    assert decision["decision"] == "allow" and "tier_asked" not in decision


@pytest.mark.parametrize("lane", list(LANE_PATHS))
def test_a_request_that_names_no_tier_is_not_given_one(lane):
    mod = load_interceptor(FakeDdb())
    r = mod.lambda_handler(gw_event(LANE_PATHS[lane], CHAT_BODY, mint_jwt()), None)
    assert "service_tier" not in _req_body(r)
    assert _tier_rewrites(mod) == []


def _store_down(mod, ddb):
    ddb.fail = True


# OBSERVE forwards a request it could not meter; id → (env, setup, token)
OBSERVE_WAYS_OUT = {
    "no token": ({}, None, lambda: None),
    "token does not verify": ({}, None, lambda: "not-a-jwt"),
    "no table": ({"TABLE": ""}, None, mint_jwt),
    "quota store down": ({}, _store_down, mint_jwt),
    "output-token limit that cannot be used": ({}, None, mint_jwt),
}


@pytest.mark.parametrize("lane", list(LANE_PATHS))
@pytest.mark.parametrize("case", OBSERVE_WAYS_OUT, ids=list(OBSERVE_WAYS_OUT))
def test_observe_forwards_what_it_could_not_meter_asking_for_standard(case, lane):
    env_over, setup, token = OBSERVE_WAYS_OUT[case]
    ddb = FakeDdb()
    mod = load_interceptor(ddb, enforce="OBSERVE", **env_over)
    if setup:
        setup(mod, ddb)
    sent = _tier_body("priority")
    if case.startswith("output-token"):
        sent["max_output_tokens" if lane == "responses" else "max_tokens"] = "many"
    r = mod.lambda_handler(gw_event(LANE_PATHS[lane], sent, token()), None)
    del sent["service_tier"]
    assert _req_body(r) == sent  # as it came, but for the tier
    assert "headers" not in r["http"]["transformedGatewayRequest"]
    assert _tier_rewrites(mod) == [("OBSERVE", lane)]


@pytest.mark.parametrize("fail", [_fail_after_admission, _fail_outermost],
                         ids=["inside the handler", "outermost handler"])
@pytest.mark.parametrize("lane", list(LANE_PATHS))
def test_observe_forwards_on_an_unhandled_error_asking_for_standard(fail, lane):
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    with fail(mod):
        r = mod.lambda_handler(gw_event(LANE_PATHS[lane], _tier_body("priority"), mint_jwt()), None)
    assert "service_tier" not in _req_body(r)
    assert _deny_reasons(mod) == [("OBSERVE", "internal")]
    assert _tier_rewrites(mod) == [("OBSERVE", lane)]  # once, though the tier was taken out twice


def test_each_request_is_counted_once_in_a_warm_container():
    mod = load_interceptor(FakeDdb())
    for _ in range(2):
        mod.lambda_handler(gw_event("/v1/messages", _tier_body("priority"), mint_jwt()), None)
    assert _tier_rewrites(mod) == [("ENFORCE", "messages")] * 2


def test_the_logged_tier_is_cut_at_forty_characters():
    mod = load_interceptor(FakeDdb())
    with mock.patch.object(mod.log, "info") as info:
        mod.lambda_handler(gw_event("/v1/responses", _tier_body("p" * 500), mint_jwt()), None)
    assert _decisions(info)[0]["asked"] == "p" * 40


def test_a_refused_request_that_asked_for_another_tier_is_counted_and_not_forwarded():
    mod = load_interceptor(FakeDdb())
    r = mod.lambda_handler(gw_event("/v1/chat/completions", _tier_body("priority"), None), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 401
    assert "transformedGatewayRequest" not in r["http"]
    assert _tier_rewrites(mod) == [("ENFORCE", "chat/completions")]


def test_observe_forwards_a_body_it_cannot_read_as_it_came():
    """Not a JSON object here: nothing to judge, so nothing rewritten or counted."""
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    ev = _raw_event(_b64('{"service_tier": "priority", not json'), mint_jwt())
    assert _forwarded_untouched(mod.lambda_handler(ev, None), ev)
    assert _tier_rewrites(mod) == []


def test_observe_still_forwards_when_the_tier_cannot_be_taken_out():
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    ev = gw_event("/v1/chat/completions", _tier_body("priority"), mint_jwt())
    with mock.patch.object(mod, "_hold_tier", side_effect=RuntimeError("boom")):
        r = mod.lambda_handler(ev, None)
    assert _forwarded_untouched(r, ev)
    assert _deny_reasons(mod) == [("OBSERVE", "internal")]


def test_enforce_refuses_when_the_tier_cannot_be_taken_out():
    mod = load_interceptor(FakeDdb())
    with mock.patch.object(mod, "_hold_tier", side_effect=RuntimeError("boom")):
        r = mod.lambda_handler(gw_event("/v1/chat/completions", _tier_body("priority"), mint_jwt()), None)
    assert r["http"]["transformedGatewayResponse"]["statusCode"] == 500
    assert "transformedGatewayRequest" not in r["http"]


def test_grace_forwards_asking_for_standard_in_enforce():
    ddb = FakeDdb()
    mod = load_interceptor(ddb)
    ddb.fail = True
    r = mod.lambda_handler(gw_event("/v1/responses", _tier_body("ultrafast"), mint_jwt()), None)
    assert "service_tier" not in _req_body(r)
    assert _tier_rewrites(mod) == [("ENFORCE", "responses")]


@pytest.mark.parametrize("as_b64", [True, False], ids=["base64 body", "plain body"])
@pytest.mark.parametrize("first,last", [("priority", "default"), ("default", "priority")])
def test_the_forwarded_tier_is_the_one_that_was_read(first, last, as_b64):
    """A body that names the field twice goes on with it once at most: the value judged."""
    raw = ('{"model": "bedrock/qwen.qwen3-32b", "service_tier": "%s", '
           '"messages": [{"role": "user", "content": "hi"}], "service_tier": "%s"}' % (first, last))
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE", TABLE="")
    r = mod.lambda_handler(_raw_event(_b64(raw) if as_b64 else raw, mint_jwt()), None)
    out = r["http"]["transformedGatewayRequest"]["body"]
    out = base64.b64decode(out).decode() if as_b64 else out
    if last == "default":
        assert out.count("service_tier") == 1 and json.loads(out)["service_tier"] == "default"
        assert _tier_rewrites(mod) == []
    else:
        assert "service_tier" not in out and "priority" not in out
        assert _tier_rewrites(mod) == [("OBSERVE", "chat/completions")]


def test_a_path_in_no_lane_is_not_read_for_a_tier():
    mod = load_interceptor(FakeDdb(), enforce="OBSERVE")
    ev = gw_event("/v1/embeddings", _tier_body("priority"), mint_jwt())
    assert _forwarded_untouched(mod.lambda_handler(ev, None), ev)
    assert _tier_rewrites(mod) == []
