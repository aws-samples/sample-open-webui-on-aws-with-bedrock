# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
AgentCore Gateway REQUEST interceptor v2 — capability filter + quota enforcement.

Superset of gateway/interceptor/index.py (the base sample's models filter),
installed on the gateway ONLY when the metering module is enabled. Behavior
per request (docs/METERING.md, "Enforcement contract"):

  GET …/models            → capability-filtered synthetic list (the same
                            answer as the base filter; the list is the
                            packaged file or the model refresher's row)
  POST inference paths    → 1. verify the caller's JWT (JWKS, refresh-on-kid)
                            2. read the user's counter and policy (one
                               consistent BatchGetItem)
                            3. admit and reserve in one transaction: the
                               request's own estimate row, the counter (only
                               while it is under the hard limit) and the RPM
                               bucket (only while it is under the rate) are
                               written together or not at all; no request is
                               forwarded on another request's estimate
                            4. not admitted → 429 short-circuit
                            5. else: clamp per-lane max tokens, force
                               stream_options.include_usage (chat lane), inject
                               the per-team attribution header, forward
  anything else           → refused (ENFORCE), forwarded and counted (OBSERVE)
  an MCP request          → the same, answered in the gateway's MCP shape

The sample adds no MCP target to the gateway. The gateway hands a request for
one (POST /mcp) to this function under `mcp` instead of `http`, and takes the
answer only under the same key, with a JSON-RPC object as the body. Such a
request is on no metered lane, so it is decided as `path`: OBSERVE passes it
on unchanged; ENFORCE answers it with a JSON-RPC error that carries the
request's `id`. A deployment that wants MCP tools with ENFORCE puts them on a
gateway of their own (docs/METERING.md, "A path outside the metered lanes").

A request on a lane goes on asking for the standard service tier, the one it
is counted at, in both modes and on each way out that forwards it: a
`service_tier` in a body this function can read that names anything else is
taken out before step 1 (_hold_tier), logged and counted
(Metering/TierRewrites). For the tier, a request is rewritten, never refused.

The lane (chat completions, responses, messages) is read from the path once,
by _lane; every later choice uses that lane, never the path.

Failure posture, by mode (docs/METERING.md, "Assurance and failure posture"):

  ENFORCE   A request is forwarded only on one of the three lanes, and only
            once it has been metered: a locally verified subject, a table, a
            JSON-object body and a written estimate. One that cannot be
            metered is refused, each cause with its own `Reason` on
            Metering/DenyDecisions (REFUSALS below); a path that names no
            lane and is not the models listing is one of them (`path`): what
            the interceptor does not know how to meter is not forwarded.
            The one exception is a
            quota store that fails, on the read
            or on the admission write: the request is forwarded within a
            bounded grace budget (GRACE_REQUESTS per subject, per container,
            per 5 minutes) and refused after it. Anything unhandled
            is refused with one fixed opaque body (for an MCP request: the
            same text as a JSON-RPC error with the request's `id`): the
            platform's own answer to an exception carries a stack trace
            (spike S7), so nothing is allowed to reach it.
  OBSERVE   Never refuses. Every decision ENFORCE would have taken is logged
            and counted with Mode=OBSERVE, and the request is forwarded (the
            runbook's G2 ramp).

The models listing is answered here and never forwarded, in both modes: with
the list, or with the `internal` answer if the list cannot be made.
"""

import base64
import decimal
import hashlib
import json
import logging
import math
import os
import random
import string
import sys
import time
import urllib.parse
import urllib.request

log = logging.getLogger()
log.setLevel(logging.INFO)

import boto3
from botocore.config import Config

# ── Config ──────────────────────────────────────────────────────────────────
# The capability matrix ships as a JSON file bundled into this Lambda's asset
# by the CDK gateway stack, and is never read from the environment: a
# MODEL_CAPS variable that an earlier model refresher left on the function
# does nothing here. Where the model refresher is deployed
# (MODEL_CAPS_ROW=on) the served list is a row of the metering table, by the
# one rule of served_caps.py (staged beside this file). Pricing comes from the
# DynamoDB catalog through the shared resolver staged in ./pricing/ (design
# D6), so the admission estimate and the settle path price identically
# (Req 8.4).
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..", "..", "metering"), os.path.join(_HERE, "..")):  # task root / repo tree
    if _p not in sys.path:
        sys.path.insert(0, _p)

import served_caps  # noqa: E402
from pricing.identity import parse_model_ref  # noqa: E402
from pricing.resolver import resolve_rate, unwrap_item  # noqa: E402

# D10/§6: one shared cache TTL for the pricing catalog, owned by the pricing
# package and imported by BOTH the estimate path (here) and the settle path.
# Imported with a fallback so this module still loads against a pricing package
# that predates the shared constant (env var still overrides for tests).
try:
    from pricing import PRICING_CACHE_TTL_S as _SHARED_PRICING_TTL  # noqa: E402
except ImportError:  # pragma: no cover — pre-D10 pricing package
    _SHARED_PRICING_TTL = 300


def _bundled(name: str) -> dict:
    """A JSON file packaged beside the handler (task root), or the repo's
    config/ directory when the module runs from the source tree."""
    for cand in (os.path.join(_HERE, name), os.path.join(_HERE, "..", "..", "config", name)):
        try:
            with open(cand) as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return {}


BUNDLED_CAPS = _bundled("model-capabilities.json")
# "on" where the scheduled model refresher is deployed: the listing then reads
# the refresher's row. Anything else: the packaged file, and no read.
CAPS_ROW = os.environ.get("MODEL_CAPS_ROW", "off")
# One answer of the row read, a failed one included, is kept this long per
# container: a slow or failing store costs one listing call per period its
# timeout, not every call.
CAPS_CACHE_TTL = 60
TARGET_PREFIX = os.environ.get("TARGET_PREFIX", "bedrock/")
DEFAULT_FLAVOR = "chat_completions"

TABLE = os.environ.get("TABLE", "")
JWKS_URL = os.environ.get("JWKS_URL", "")  # https://cognito-idp.{r}.amazonaws.com/{pool}/.well-known/jwks.json
ENFORCE_MODE = os.environ.get("ENFORCE_MODE", "OBSERVE")  # OBSERVE | ENFORCE
MAX_TOKENS_CLAMP = int(os.environ.get("MAX_TOKENS_CLAMP", "8192"))
RPM_LIMIT_DEFAULT = int(os.environ.get("RPM_LIMIT_DEFAULT", "30"))
GRACE_REQUESTS = int(os.environ.get("GRACE_REQUESTS", "10"))
HARD_DEFAULT_USD = float(os.environ.get("HARD_DEFAULT_USD", "5"))
SOFT_DEFAULT_USD = float(os.environ.get("SOFT_DEFAULT_USD", "4"))
# group->project header injection map: {"cognito-group": "proj_...", "*": "proj_default"}
PROJECT_MAP = json.loads(os.environ.get("PROJECT_MAP", "{}"))
# billing-group precedence (config/metering-groups.json order; JSON dicts through
# CloudFormation don't guarantee order, so the list travels separately)
GROUP_ORDER = [g for g in json.loads(os.environ.get("GROUP_ORDER", "[]")) if g != "*"] or [
    g for g in PROJECT_MAP if g != "*"
]
# conservative admission input estimate: bytes/4 (see track-d; no tokenizer in-path)
EST_INPUT_DIVISOR = 4
# admission estimates read the pricing catalog with a short per-container TTL
# (rates move at refresh cadence; estimates only need to be roughly current).
# The default is the shared pricing-package TTL (D10); env var overrides it.
PRICING_CACHE_TTL = int(os.environ.get("PRICING_CACHE_TTL", str(_SHARED_PRICING_TTL)))

# The three metered lanes, as the EST row's `lane` names them.
LANES = ("chat/completions", "responses", "messages")
# The body field that asks for a service tier, the same name on the three
# lanes, and per lane the values of it that ask for the standard tier. A
# request without the field is served at standard, so any other value is
# answered by taking the field out (_hold_tier): that is the one form of
# "standard" every model on a lane accepts.
TIER_FIELD = "service_tier"
STANDARD_TIER = {
    "chat/completions": ("default",),
    "responses": ("default",),
    "messages": ("standard_only",),
}
# Tries of the admission transaction for one request: the first, and one more
# each time another write to the same counter got in between. Before a try
# that follows a transaction conflict it waits a random time up to
# ADMIT_BACKOFF_S, doubled each time, never more than ADMIT_BACKOFF_MAX_S.
ADMIT_ATTEMPTS = 8
ADMIT_BACKOFF_S = 0.02
ADMIT_BACKOFF_MAX_S = 0.25

ddb = boto3.client("dynamodb") if TABLE else None
# The row read of the models listing has its own client: one try, a second to
# connect and a second to answer, so that a slow store cannot use up the
# function's 10 seconds on a path that has the packaged file to fall back on.
caps_ddb = boto3.client("dynamodb", config=Config(
    connect_timeout=1, read_timeout=1, retries={"total_max_attempts": 1},
)) if TABLE and CAPS_ROW == served_caps.SWITCH_ON else None
# {"at": time of the last read, "caps": what it settled on, "good": the list
# of the last read that succeeded}
_caps_cache: dict = {"at": 0.0, "caps": None, "good": None}
cw = boto3.client("cloudwatch")

# ── JWKS cache (refresh on unknown kid) ─────────────────────────────────────
_jwks: dict = {"keys": {}, "fetched": 0.0}
# per-container degradation grace tally {sub: count}, reset every 5 minutes —
# while the quota store fails (read or admission write), each subject is
# forwarded GRACE_REQUESTS times per window by each container, then refused
# until the window turns (0 = no grace)
_grace: dict = {}
_grace_window: list = [0]

# per-container last-emission time per model for the UnpricedAdmission metric —
# bounds hot-path CloudWatch calls to one per model per pricing-cache window
# (adversarial review MINOR-4)
_unpriced_admission_seen: dict = {}


def _metric(name: str, value: float = 1, dims: dict | None = None):
    try:
        cw.put_metric_data(
            Namespace="Metering",
            MetricData=[{
                "MetricName": name, "Value": value, "Unit": "Count",
                "Dimensions": [{"Name": k, "Value": v} for k, v in (dims or {}).items()],
            }],
        )
    except Exception:  # noqa: BLE001 — metrics must never affect the data path
        pass


def _b64url_to_int(s: str) -> int:
    pad = "=" * (-len(s) % 4)
    return int.from_bytes(base64.urlsafe_b64decode(s + pad), "big")


def _urlopen_https(target, timeout: float):
    """urlopen restricted to https (Bandit B310 / Ruff S310).

    urlopen honors every scheme its installed openers support — `file:`, `ftp:`,
    and custom schemes included — so a URL that is ever influenced by
    configuration or another service could be turned into a local-file read.
    JWKS_URL arrives from the environment, and it decides which keys verify
    caller tokens, so the scheme is checked here rather than assumed.
    """
    url = target.full_url if isinstance(target, urllib.request.Request) else str(target)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"refusing URL that is not https://<host>: {url[:80]}")
    return urllib.request.urlopen(target, timeout=timeout)  # nosec B310 — scheme allowlisted above


def _fetch_jwks():
    with _urlopen_https(JWKS_URL, timeout=3) as r:
        data = json.loads(r.read())
    _jwks["keys"] = {k["kid"]: k for k in data.get("keys", [])}
    _jwks["fetched"] = time.time()


class KeyFetchError(Exception):
    """The signing keys were needed and could not be read."""


def _verify_jwt(token: str) -> dict | None:
    """RS256-verify the access token against the pool JWKS. Returns claims or None.

    The gateway already validated the token before invoking us (spike S1); this
    second verification is what names the subject the request is metered to.
    None means the token does not verify. KeyFetchError means the keys it
    needed could not be read, which says nothing about the token.
    """
    try:
        h_b64, p_b64, sig_b64 = token.split(".")
        header = json.loads(base64.urlsafe_b64decode(h_b64 + "=" * (-len(h_b64) % 4)))
        kid = header.get("kid", "")
        if kid not in _jwks["keys"] and (time.time() - _jwks["fetched"] > 60 or not _jwks["keys"]):
            try:
                _fetch_jwks()  # refresh-on-unknown-kid (Cognito key rotation)
            except Exception as e:  # noqa: BLE001
                raise KeyFetchError(e.__class__.__name__) from None
        jwk = _jwks["keys"].get(kid)
        if not jwk or header.get("alg") != "RS256" or jwk.get("kty") != "RSA":
            return None
        n, e = _b64url_to_int(jwk["n"]), _b64url_to_int(jwk["e"])
        sig = int.from_bytes(base64.urlsafe_b64decode(sig_b64 + "=" * (-len(sig_b64) % 4)), "big")
        # RSASSA-PKCS1-v1_5 verify with SHA-256 (stdlib-only; no crypto deps in-path)
        em = pow(sig, e, n).to_bytes((n.bit_length() + 7) // 8, "big")
        digest = hashlib.sha256(f"{h_b64}.{p_b64}".encode()).digest()
        # EMSA-PKCS1-v1_5: 0x00 0x01 PS(0xff…) 0x00 DigestInfo(SHA-256) || digest
        der_prefix = bytes.fromhex("3031300d060960864801650304020105000420")
        expected_tail = der_prefix + digest
        if not (em[0] == 0 and em[1] == 1 and em.endswith(expected_tail)):
            return None
        ps = em[2:-(len(expected_tail) + 1)]
        if em[-(len(expected_tail) + 1)] != 0 or any(b != 0xFF for b in ps):
            return None
        claims = json.loads(base64.urlsafe_b64decode(p_b64 + "=" * (-len(p_b64) % 4)))
        if claims.get("exp", 0) < time.time() - 60:
            return None
        return claims
    except KeyFetchError:
        raise
    except Exception:  # noqa: BLE001
        return None


# ── passthrough / short-circuit helpers ─────────────────────────────────────

def _passthrough(req):
    out = {}
    if req.get("body") is not None:
        out["transformedGatewayRequest"] = {"body": req["body"]}
    return {"interceptorOutputVersion": "1.0", "http": out}


def _short_circuit(status: int, body: dict, headers: dict | None = None):
    resp = {
        "statusCode": status,
        "contentType": "application/json",
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }
    if headers:
        resp["headers"] = headers
    return {"interceptorOutputVersion": "1.0", "http": {"transformedGatewayResponse": resp}}


# ── refusals that are not a quota or rate decision ──────────────────────────
# reason → (HTTP status, error type, error code, message, headers). The reason
# is the `Reason` dimension of Metering/DenyDecisions and the `reason` of the
# decision log line; the caller sees only the status and the fixed body.
_NOT_VERIFIED = (
    401, "authentication_error", "subject_not_verified",
    "This request carries no token that usage metering could verify, so it was not sent to a model.",
    None,
)
_NOT_AVAILABLE = (
    503, "service_unavailable", "metering_unavailable",
    "Usage metering is not available, so this request was not sent to a model. Retry shortly.",
    {"Retry-After": "60"},
)
REFUSALS = {
    "no_token": _NOT_VERIFIED,          # no bearer token on the request
    "token_unverified": _NOT_VERIFIED,  # signature, key id, algorithm or expiry does not verify
    "no_subject": _NOT_VERIFIED,        # verified, but carries no `sub`
    "no_key_url": _NOT_AVAILABLE,       # JWKS_URL is not set
    "key_fetch": _NOT_AVAILABLE,        # the signing keys could not be read
    "no_table": _NOT_AVAILABLE,         # TABLE is not set
    "store": _NOT_AVAILABLE,            # quota read or admission write failed and the grace budget is spent
    "body": (
        400, "invalid_request_error", "invalid_request_body",
        "The request body must be a JSON object.", None,
    ),
    "contention": (
        429, "rate_limit_exceeded", "too_many_concurrent_requests",
        "Too many requests at once for this user. Retry shortly.", {"Retry-After": "1"},
    ),
    "output_tokens": (
        400, "invalid_request_error", "invalid_output_tokens",
        "The output-token limit (max_tokens or max_output_tokens) must be a positive integer.", None,
    ),
    # the path names none of LANES and is not the models listing
    "path": (
        404, "invalid_request_error", "unsupported_path",
        "This gateway serves chat completions, responses, messages and the model list. "
        "The request named another path, so it was not sent to a model.", None,
    ),
    "internal": (
        500, "internal_error", "internal_error",
        "The request could not be processed.", None,
    ),
}


def _refusal_response(reason: str):
    status, etype, code, message, headers = REFUSALS[reason]
    return _short_circuit(status, {"error": {"message": message, "type": etype, "code": code}}, headers)


# ── an MCP event: read and answered under `mcp` ─────────────────────────────
# The gateway takes the answer to an MCP event only under `mcp`, and its body
# as a JSON object (under `http` it is base64 text). A refusal is a JSON-RPC
# error response: MCP_REFUSAL_STATUS as the HTTP status, since that is how a
# JSON-RPC error is delivered and an MCP client reads 404 as a session that
# ended; the error code is JSON-RPC's own for the refusal's type, and `data`
# carries the type and code the `http` answer has.
MCP_REFUSAL_STATUS = 200
_RPC_CODES = {"invalid_request_error": -32600, "internal_error": -32603}


def _mcp_part(event) -> dict | None:
    """The event's `mcp` part when it is an MCP event: it has one, and its
    `http` part is absent or empty. Reads only types, so it cannot fail on
    any event."""
    if not isinstance(event, dict) or not isinstance(event.get("mcp"), dict):
        return None
    http = event.get("http")
    if isinstance(http, dict) and http:
        return None
    return event["mcp"]


def _mcp_response(mcp: dict):
    """The response an MCP event carries (response phase), or None. As under
    `http`, an empty one is none."""
    return mcp.get("gatewayResponse") or None


def _mcp_request(mcp: dict) -> dict:
    req = mcp.get("gatewayRequest")
    return req if isinstance(req, dict) else {}


def _mcp_passthrough(mcp: dict):
    """An MCP event goes on as it came: the response it carries (response
    phase), or else the request's JSON-RPC body."""
    resp = _mcp_response(mcp)
    if resp is not None:
        resp = resp if isinstance(resp, dict) else {}
        status = resp.get("statusCode")
        # a later event of a streamed response carries no status: the gateway
        # has sent it, and ignores this one
        out = {"transformedGatewayResponse": {
            "statusCode": status if isinstance(status, int) and not isinstance(status, bool) else 200,
            "body": resp.get("body", {}),
        }}
    else:
        body = _mcp_request(mcp).get("body")
        out = {"transformedGatewayRequest": {"body": {} if body is None else body}}
    return {"interceptorOutputVersion": "1.0", "mcp": out}


def _mcp_refusal_response(reason: str, mcp: dict):
    """The refusal of an MCP request: a JSON-RPC error with the request's own
    `id` (null when it carries none that JSON-RPC allows and JSON can carry:
    a notification, a batch, an id that is no text or finite number)."""
    _status, etype, code, message, _headers = REFUSALS[reason]
    body = _mcp_request(mcp).get("body")
    rpc_id = body.get("id") if isinstance(body, dict) else None
    if isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int, float)):
        rpc_id = None
    elif isinstance(rpc_id, float) and not math.isfinite(rpc_id):
        rpc_id = None
    return {"interceptorOutputVersion": "1.0", "mcp": {"transformedGatewayResponse": {
        "statusCode": MCP_REFUSAL_STATUS,
        "body": {"jsonrpc": "2.0", "id": rpc_id, "error": {
            "code": _RPC_CODES[etype], "message": message, "data": {"type": etype, "code": code},
        }},
    }}}


def _refuse_mcp(reason: str, mcp: dict):
    """_refuse for an MCP request: the same decision line and count, the
    line's path the MCP part's own; the answer in the MCP shape."""
    log.info(json.dumps({
        "decision": "deny", "mode": ENFORCE_MODE, "reason": reason, "sub": "unknown",
        "path": str(_mcp_request(mcp).get("path", ""))[:200],
    }))
    _metric("DenyDecisions", dims={"Mode": ENFORCE_MODE, "Reason": reason})
    if ENFORCE_MODE == "ENFORCE":
        return _mcp_refusal_response(reason, mcp)
    return _mcp_passthrough(mcp)


def _refuse(reason: str, req: dict, path: str, sub: str = "unknown"):
    """A request that cannot be metered: refused in ENFORCE, forwarded as it
    came in OBSERVE (on a lane: as _hold_tier left it). Both modes log the
    decision and count it by reason."""
    log.info(json.dumps({
        "decision": "deny", "mode": ENFORCE_MODE, "reason": reason, "sub": sub, "path": str(path)[:200],
    }))
    _metric("DenyDecisions", dims={"Mode": ENFORCE_MODE, "Reason": reason})
    if ENFORCE_MODE == "ENFORCE":
        return _refusal_response(reason)
    return _passthrough(req)


def _clean(path) -> str:
    """The path as it is compared: without its query string, a fragment, white
    space around it and trailing slashes, in lower case. One that is not text
    is the empty path."""
    if not isinstance(path, str):
        return ""
    p = path.strip().split("#", 1)[0].split("?", 1)[0]
    return p.rstrip("/" + string.whitespace).lower()


def _is_models(path) -> bool:
    """The models listing: answered here (_models_response), never forwarded.
    Read from the same form of the path as the lane, and only for a path that
    names no lane."""
    return _clean(path).endswith("/models")


def _lane(path) -> str | None:
    """The metered lane a path names, or None. Decided once per request.

    The query string, a fragment, white space around the path, trailing
    slashes and letter case do not change the lane."""
    p = _clean(path)
    for lane in LANES:
        if p.endswith("/" + lane):
            return lane
    return None


def _quota_error(reset_hint: str):
    return {
        "error": {
            "message": (
                f"Monthly AI budget reached ({reset_hint}). "
                "Contact your administrator to raise the limit."
            ),
            "type": "quota_exceeded",
            "code": "quota_exceeded",
        }
    }


# ── models listing (the base interceptor's answer; the list by served_caps) ──

def _served_caps() -> dict:
    """The capability list this request is answered from (served_caps.py).

    Switch off: the packaged file, no read. Switch on: the refresher's row
    when it holds a valid list, otherwise the packaged file; read at most once
    per CAPS_CACHE_TTL per container. A row that is absent, or that an
    operator left without `caps`, is the packaged file and is not an error.
    A row whose `caps` is not valid is the packaged file too, counted
    (ModelCapsFallback, Reason=malformed). A read that fails keeps the list of
    the last read that succeeded in this container, or the packaged file when
    there was none, counted (Reason=read_failed) and cached like a good read.
    Never an empty answer because of the store, and never a refusal."""
    if caps_ddb is None:
        return served_caps.bundled_lanes(BUNDLED_CAPS)
    now = time.time()
    if _caps_cache["caps"] is not None and now - _caps_cache["at"] < CAPS_CACHE_TTL:
        return _caps_cache["caps"]
    try:
        item = caps_ddb.get_item(TableName=TABLE, Key=served_caps.ROW_KEY).get("Item")
    except Exception as e:  # noqa: BLE001 — the listing never fails on the store
        log.warning(f"model capability row read failed ({e}); serving the last list read or the packaged file")
        _metric("ModelCapsFallback", dims={"Reason": "read_failed"})
        caps = _caps_cache["good"] or served_caps.bundled_lanes(BUNDLED_CAPS)
    else:
        caps, _source = served_caps.served(CAPS_ROW, item, BUNDLED_CAPS)
        if served_caps.row_state(item) == served_caps.MALFORMED:
            log.warning("model capability row holds no valid list; serving the packaged file")
            _metric("ModelCapsFallback", dims={"Reason": "malformed"})
        _caps_cache["good"] = caps
    _caps_cache["at"] = now
    _caps_cache["caps"] = caps
    return caps


def _models_response(headers: dict):
    flavor = headers.get("x-models-flavor", DEFAULT_FLAVOR)
    caps = _served_caps()
    allow = caps.get(flavor, caps.get(DEFAULT_FLAVOR, []))
    body = {
        "object": "list",
        "data": [
            {"id": f"{TARGET_PREFIX}{m}", "object": "model", "owned_by": "system"}
            for m in sorted(allow)
        ],
    }
    return _short_circuit(200, body)


# ── quota + admission ───────────────────────────────────────────────────────

def _decode_body(raw):
    if not raw:
        return None, False
    if isinstance(raw, str):
        try:
            return json.loads(raw), False
        except Exception:  # noqa: BLE001 — not JSON as it stands (nesting too deep included)
            pass
        try:
            return json.loads(base64.b64decode(raw)), True
        except Exception:  # noqa: BLE001
            return None, False
    return None, False


def _encode_body(parsed: dict, was_b64: bool) -> str:
    raw = json.dumps(parsed)
    return base64.b64encode(raw.encode()).decode() if was_b64 else raw


_price_cache: dict = {}  # model key -> (fetched_ts, {"override":…, "published":…})


def _catalog_entry(model_key: str) -> dict:
    """OVERRIDE + PUBLISHED rows for one catalog key, TTL-cached per container.

    Same two rows, same resolver as the debit Lambda — the estimate and the
    settled charge draw from one store and one set of rules (Req 8.1, 8.4).
    Fail-soft: a read error estimates at $0 and admits (never blocks on a
    pricing outage — Req 8.5 removed the hardcoded fallback rates).
    """
    hit = _price_cache.get(model_key)
    if hit and time.time() - hit[0] < PRICING_CACHE_TTL:
        return hit[1]
    entry = {"override": None, "published": None}
    if ddb:
        try:
            resp = ddb.batch_get_item(RequestItems={TABLE: {"Keys": [
                {"pk": {"S": f"PRICING#{model_key}"}, "sk": {"S": "OVERRIDE"}},
                {"pk": {"S": f"PRICING#{model_key}"}, "sk": {"S": "PUBLISHED"}},
            ]}})
            for it in resp.get("Responses", {}).get(TABLE, []):
                sk = it.get("sk", {}).get("S", "")
                if sk == "OVERRIDE":
                    entry["override"] = unwrap_item(it)
                elif sk == "PUBLISHED":
                    entry["published"] = unwrap_item(it)
        except Exception as e:  # noqa: BLE001 — estimates must never block traffic
            log.warning(f"pricing catalog read failed for {model_key}: {e}")
    _price_cache[model_key] = (time.time(), entry)
    return entry


def _est_rates(model_raw: str) -> tuple[str, float, float]:
    """(catalog key, $/input-token, $/output-token) for the admission estimate.

    Routing is derived from the invoked id (Req 7.1) so the estimate prices
    the same routing the settle path will. An unresolvable model estimates at
    zero and is admitted — unpriced is a settle-path signal, not a block.
    """
    ref = parse_model_ref(model_raw)
    entry = _catalog_entry(ref.key)
    rin = resolve_rate(entry, "input", routing=ref.routing).per_token() or 0.0
    rout = resolve_rate(entry, "output", routing=ref.routing).per_token() or 0.0
    # §3: an admission estimate that resolves NO rate is visible (metric only —
    # unpriced admission is still allowed).
    # Bounded to once per model per pricing-cache window so a busy unpriced
    # model cannot turn the admission hot path into a per-request CloudWatch
    # call (adversarial review MINOR-4); the alarmed coverage gauge is the
    # authoritative signal, this metric is the live-traffic corroboration.
    if rin == 0.0 and rout == 0.0:
        now = time.time()
        if now - _unpriced_admission_seen.get(ref.key, 0.0) >= _SHARED_PRICING_TTL:
            _unpriced_admission_seen[ref.key] = now
            _metric("UnpricedAdmission")
    return ref.key, rin, rout


def _read_state(sub: str, window: str):
    """One consistent BatchGetItem: user counter + policy rows."""
    keys = [
        {"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        {"pk": {"S": f"POLICY#USER#{sub}"}, "sk": {"S": "POLICY"}},
        {"pk": {"S": "POLICY#DEFAULT"}, "sk": {"S": "POLICY"}},
    ]
    resp = ddb.batch_get_item(RequestItems={TABLE: {"Keys": keys, "ConsistentRead": True}})
    items = {i["pk"]["S"]: i for i in resp.get("Responses", {}).get(TABLE, [])}
    return items


class StoreError(Exception):
    """The quota state could not be read, or the admission could not be written."""


class Contended(Exception):
    """The admission was still contended after its last try."""


class BadOutputTokens(Exception):
    """The lane's output-token field is not a positive integer."""


def _out_field(lane: str) -> str:
    return "max_output_tokens" if lane == "responses" else "max_tokens"


def _out_tokens(parsed: dict, lane: str) -> int:
    """The output-token limit this request is estimated at and forwarded with.

    Absent (or null) is the clamp; a positive integer is itself, up to the
    clamp. Anything else (negative, zero, a fraction, a boolean, text, a list)
    is the caller's error: BadOutputTokens."""
    value = parsed.get(_out_field(lane))
    if value is None:
        return MAX_TOKENS_CLAMP
    if isinstance(value, float) and value.is_integer():
        value = int(value)  # 256.0 is the integer 256
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BadOutputTokens()
    return min(value, MAX_TOKENS_CLAMP)


def _estimate(parsed: dict, body_bytes: int, out_tokens: int) -> float:
    """bytes/4 input + the output-token limit, priced (worst-case bound)."""
    _, rate_in, rate_out = _est_rates(str(parsed.get("model", "")))
    est_in_tokens = max(1, body_bytes // EST_INPUT_DIVISOR)
    return round(est_in_tokens * rate_in + out_tokens * rate_out, 8)


def _dec(attr: dict | None) -> decimal.Decimal:
    return decimal.Decimal((attr or {}).get("N", "0"))


def _n(value: decimal.Decimal) -> dict:
    return {"N": format(value, "f")}


def _policy(items: dict, sub: str) -> tuple[decimal.Decimal, int]:
    """(hard limit in USD, requests per minute) in force for the subject."""
    policy = items.get(f"POLICY#USER#{sub}") or items.get("POLICY#DEFAULT") or {}
    hard = decimal.Decimal(policy.get("hard_limit_usd", {}).get("N", str(HARD_DEFAULT_USD)))
    rpm_limit = int(policy.get("rpm_limit", {}).get("N", str(RPM_LIMIT_DEFAULT)))
    return hard, rpm_limit


def _over(counter: dict, hard: decimal.Decimal) -> bool:
    """What is already recorded is at or above the hard limit (0 or less: no limit)."""
    return hard > 0 and _dec(counter.get("used_usd")) + max(_dec(None), _dec(counter.get("est_usd"))) >= hard


def _rpm_tick(sub: str, minute: str, now: int, rpm_limit: int, limits: bool) -> dict:
    """The RPM bucket's increment; with limits, only while it is under the rate."""
    update = {
        "TableName": TABLE,
        "Key": {"pk": {"S": f"RPM#{sub}#{minute}"}, "sk": {"S": "RPM"}},
        "UpdateExpression": "ADD n :one SET #t = :ttl",
        "ExpressionAttributeNames": {"#t": "ttl"},
        "ExpressionAttributeValues": {":one": {"N": "1"}, ":ttl": {"N": str(now + 120)}},
    }
    if limits and rpm_limit > 0:
        update["ConditionExpression"] = "attribute_not_exists(n) OR n < :lim"
        update["ExpressionAttributeValues"][":lim"] = {"N": str(rpm_limit)}
    return update


def _admission_tx(est_item: dict, counter: dict, hard: decimal.Decimal, rpm_limit: int,
                  now: int, limits: bool) -> list:
    """The admission as one transaction, in this order: the request's own
    estimate row (new only), the counter (plus the estimate) and the RPM
    bucket (plus one).

    With limits, the counter is written only if it is still what `counter`
    shows for recorded spend and its open estimates are below the room that
    spend leaves under the hard limit, so `used_usd + max(est_usd, 0) < hard`
    holds at the write; the bucket only while it is under the rate. Without
    (OBSERVE recording a request it would have refused), nothing is checked
    but the estimate row's key."""
    sub, window = est_item["sub"]["S"], est_item["window"]["S"]
    minute = time.strftime("%Y%m%d%H%M", time.gmtime(now))
    counter_update = {
        "TableName": TABLE,
        "Key": {"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        "UpdateExpression": "ADD est_usd :e SET updated_at = :now",
        "ExpressionAttributeValues": {":e": est_item["usd"], ":now": {"N": str(now)}},
    }
    if limits and hard > 0:
        used = counter.get("used_usd")
        with decimal.localcontext() as ctx:
            ctx.prec = 60  # exact: the store holds at most 38 digits
            room = hard - _dec(used)
        if used:
            condition = "used_usd = :used"
            counter_update["ExpressionAttributeValues"][":used"] = used
        else:
            condition = "attribute_not_exists(used_usd)"
        counter_update["ConditionExpression"] = condition + " AND (attribute_not_exists(est_usd) OR est_usd < :room)"
        counter_update["ExpressionAttributeValues"][":room"] = _n(room)
        counter_update["ReturnValuesOnConditionCheckFailure"] = "ALL_OLD"
    return [
        {"Put": {"TableName": TABLE, "Item": est_item, "ConditionExpression": "attribute_not_exists(pk)"}},
        {"Update": counter_update},
        {"Update": _rpm_tick(sub, minute, now, rpm_limit, limits)},
    ]


def _rate_error(rpm_limit: int) -> dict:
    return {
        "error": {
            "message": f"Rate limit: {rpm_limit} requests/minute. Retry shortly.",
            "type": "rate_limit_exceeded",
            "code": "rate_limit_exceeded",
        }
    }


def _backoff(attempt: int) -> None:
    """The wait after a conflict; none after the last try."""
    if attempt + 1 < ADMIT_ATTEMPTS:
        ceiling = min(ADMIT_BACKOFF_MAX_S, ADMIT_BACKOFF_S * 2 ** attempt)
        time.sleep(random.uniform(0, ceiling))  # nosec B311 — jitter, not a secret


def _reserve(est_item: dict, counter: dict, hard: decimal.Decimal, rpm_limit: int,
             now: int, limits: bool = True) -> dict | None:
    """Admit the request and record its estimate, as one write. Returns None
    when it is admitted, else the body of the 429.

    Of requests that arrive together only those that fit are admitted: each
    one's write holds only if the counter is still under the hard limit and
    the bucket under the rate. A write that another write to the counter got
    ahead of is tried again on the counter as it now is, ADMIT_ATTEMPTS times
    in all. Every request reserves for itself: the estimate row's key is the
    request's own (_est_key), so a body sent again, by the caller or by the
    gateway retrying this function, is one more row and one more estimate on
    the counter, under the same two conditions.

    StoreError: the write failed for a cause that is not one of its own
    conditions. Contended: other writes to the same counter got ahead of
    every try, or every try found a row under this request's key; nothing
    was written."""
    for attempt in range(ADMIT_ATTEMPTS):
        if limits and _over(counter, hard):
            return _quota_error("resets on the 1st")
        tx = _admission_tx(est_item, counter, hard, rpm_limit, now, limits)
        try:
            ddb.transact_write_items(TransactItems=tx)
            return None
        except ddb.exceptions.TransactionCanceledException as e:
            reasons = getattr(e, "response", {}).get("CancellationReasons") or []
            codes = [r.get("Code") or "None" for r in reasons]
        except Exception as e:  # noqa: BLE001
            raise StoreError(e.__class__.__name__) from None
        if len(codes) != len(tx) or set(codes) - {"None", "ConditionalCheckFailed", "TransactionConflict"}:
            raise StoreError("TransactionCanceled:" + ",".join(sorted(set(codes))))
        if "TransactionConflict" in codes:
            # another transaction holds one of the three items: wait, try again
            _backoff(attempt)
            continue
        if codes[1] == "ConditionalCheckFailed":
            # the counter moved, or has no room: decide again on what it holds now
            counter = reasons[1].get("Item") or {}
            continue
        if codes[2] == "ConditionalCheckFailed":
            return _rate_error(rpm_limit)
        if codes[0] != "ConditionalCheckFailed":
            raise StoreError("TransactionCanceled:" + ",".join(codes))
        # Only the estimate row's key failed: a row is there under a key made
        # at random for this request. No request is admitted on a row it did
        # not write, so this one is tried again like any other try that did
        # not hold, and is refused after the last.
        _backoff(attempt)
    raise Contended()


def _billing_group(groups: list) -> str:
    """First CONFIGURED group wins (config/metering-groups.json order), so
    per-group invoices are deterministic for multi-group users (design §4.3)."""
    for configured in GROUP_ORDER:
        if configured in groups:
            return configured
    return "unassigned"


def _est_key() -> str:
    """The key of one request's estimate row: 128 random bits, made once per
    invocation. It is not derived from the request. The gateway's event
    carries no identifier of the request, so a retry by the gateway cannot be
    told from the caller sending the same body again, and a key both would
    share let every repeat be forwarded on the first one's estimate."""
    return os.urandom(16).hex()


def _est_item(sub: str, groups: list, est_usd: float, model_raw: str, lane: str, est_key: str, now: int) -> dict:
    """The OPEN estimate row of one request, under that request's own key."""
    return {
        "pk": {"S": f"EST#est#{est_key}"},
        "sk": {"S": "EST"},
        "state": {"S": "OPEN"},
        "created_at": {"N": str(now)},
        "sub": {"S": sub},
        "window": {"S": time.strftime("%Y-%m", time.gmtime(now))},
        "billing_group": {"S": _billing_group(groups)},
        # the PARSED catalog key, so the debit Lambda's estimate match (same
        # sub + model) finds it regardless of gateway/profile prefixes
        "model": {"S": parse_model_ref(model_raw).key},
        "lane": {"S": lane},
        "usd": _n(decimal.Decimal(repr(est_usd))),
        "ttl": {"N": str(now + 7 * 24 * 3600)},
    }


def _mutate_request(parsed: dict, lane: str, out_tokens: int) -> dict:
    """Set the lane's output-token field to the estimated limit, force include_usage."""
    parsed[_out_field(lane)] = out_tokens
    if lane == "chat/completions" and parsed.get("stream"):
        so = parsed.get("stream_options") or {}
        so["include_usage"] = True
        parsed["stream_options"] = so
    return parsed


# Whether this invocation has logged and counted its request's tier: once per
# request, also when _unhandled takes the tier out again after _handle did.
_tier_recorded = [False]


def _hold_tier(req: dict, lane: str, path) -> tuple[dict, str | None]:
    """The request as it goes on from here, and the tier it asked for when
    that was not standard (else None).

    A JSON-object body that carries TIER_FIELD is serialized again from what
    was read here, so the field that goes on is the one this function judged.
    A value that is not one of the lane's STANDARD_TIER names (another tier,
    a name not known here, or not a string) is taken out, which asks for
    standard; the request is logged and counted once, in both modes, whether
    or not it is then admitted. Any other body is returned untouched: it
    carries no such field, or it is not a JSON object this function can
    read."""
    parsed, was_b64 = _decode_body(req.get("body"))
    if not isinstance(parsed, dict) or TIER_FIELD not in parsed:
        return req, None
    value = parsed[TIER_FIELD]
    asked = None
    if not (isinstance(value, str) and value in STANDARD_TIER[lane]):
        del parsed[TIER_FIELD]
        asked = (value if isinstance(value, str) else type(value).__name__)[:40]
    held = {**req, "body": _encode_body(parsed, was_b64)}
    if asked is not None and not _tier_recorded[0]:
        _tier_recorded[0] = True
        log.info(json.dumps({
            "decision": "tier_rewrite", "mode": ENFORCE_MODE, "lane": lane,
            "asked": asked, "path": str(path)[:200],
        }))
        _metric("TierRewrites", dims={"Mode": ENFORCE_MODE, "Lane": lane})
    return held, asked


def _project_header(lane: str, claims: dict) -> dict:
    if not PROJECT_MAP:
        return {}
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [groups]
    proj = PROJECT_MAP.get(_billing_group(groups)) or PROJECT_MAP.get("*")
    if not proj:
        return {}
    # Lane-specific attribution header (spike S6: Messages rejects OpenAI-Project)
    header = "anthropic-workspace-id" if lane == "messages" else "OpenAI-Project"
    return {header: proj}


# ── main handler ────────────────────────────────────────────────────────────

def _handle(event):
    # 0. an MCP request is on no lane: `path`, in the MCP shape. Its response
    # phase is passed on.
    mcp = _mcp_part(event)
    if mcp is not None:
        if _mcp_response(mcp) is not None:
            return _mcp_passthrough(mcp)
        return _refuse_mcp("path", mcp)

    http = event.get("http") or {}
    if http.get("gatewayResponse"):
        return {"interceptorOutputVersion": "1.0", "http": {}}
    req = http.get("gatewayRequest") or {}
    path = req.get("path", "")
    headers = {k.lower(): v for k, v in (req.get("headers") or {}).items()}

    # 1. the lane is decided once, here; a path that names one is never
    # answered as anything else
    lane = _lane(path)

    # 2. models listing: capability filter (NEVER quota-blocked — discovery stays up)
    if lane is None and _is_models(path):
        return _models_response(headers)

    # 3. any other path: not one this module meters, so not one it forwards.
    # Decided on what the path is not, with no list of other paths.
    if lane is None:
        return _refuse("path", req, path)

    # a lane's request whose body can be read asks for the standard tier
    # from here on, whichever way it leaves (admitted, forwarded by OBSERVE,
    # forwarded in grace); "as it came" below means as _hold_tier left it
    req, tier_asked = _hold_tier(req, lane, path)

    # 4. inference: identity → table → body → quota → mutate-and-forward.
    # Each step that cannot be taken is a refusal of its own (_refuse).
    sub, groups, claims = "unknown", [], {}
    auth = headers.get("authorization")
    auth = auth.strip() if isinstance(auth, str) else ""
    token = auth[7:].strip() if auth[:7].lower() == "bearer " else auth
    if not token:
        reason = "no_token"
    elif not JWKS_URL:
        reason = "no_key_url"
    else:
        try:
            verified = _verify_jwt(token)
            reason = None if verified else "token_unverified"
        except KeyFetchError as e:
            log.warning(f"signing keys could not be read ({e})")
            verified, reason = None, "key_fetch"
        if verified:
            claims = verified
            sub = str(claims.get("sub") or "unknown")
            g = claims.get("cognito:groups") or []
            groups = [g] if isinstance(g, str) else list(g)
            if sub == "unknown":
                reason = "no_subject"
    if reason:
        if token:
            _metric("DegradedChecks", dims={"Reason": "jwt"})
        return _refuse(reason, req, path)

    if not ddb:
        return _refuse("no_table", req, path, sub)

    parsed, was_b64 = _decode_body(req.get("body"))
    if not isinstance(parsed, dict):
        return _refuse("body", req, path, sub)

    try:
        out_tokens = _out_tokens(parsed, lane)
    except BadOutputTokens:
        return _refuse("output_tokens", req, path, sub)

    body_bytes = len(json.dumps(parsed).encode())
    now = int(time.time())
    window = time.strftime("%Y-%m", time.gmtime(now))

    forward = None  # the rewritten request, once it is built
    try:
        try:
            items = _read_state(sub, window)
        except Exception as e:  # noqa: BLE001
            raise StoreError(e.__class__.__name__) from None
        counter = items.get(f"USE#{sub}#{window}", {})
        hard, rpm_limit = _policy(items, sub)
        est_usd = _estimate(parsed, body_bytes, out_tokens)
        est_item = _est_item(sub, groups, est_usd, str(parsed.get("model", "")), lane, _est_key(), now)
        # Build what is forwarded before anything is written: a request that
        # cannot be rewritten is refused (outermost handler) and leaves no
        # estimate behind.
        parsed = _mutate_request(parsed, lane, out_tokens)
        out_headers = _project_header(lane, claims)
        forward = {"body": _encode_body(parsed, was_b64)}
        if out_headers:
            forward["headers"] = out_headers

        deny_body = _reserve(est_item, counter, hard, rpm_limit, now)
        if deny_body and ENFORCE_MODE != "ENFORCE":
            # OBSERVE refuses nothing: the estimate of a request over a limit
            # is recorded too
            _reserve(est_item, counter, hard, rpm_limit, now, limits=False)
    except Contended:
        # the caller's own requests (or their settlements) kept the counter
        # busy, or a row stood under this request's key at every try: not a
        # store failure, so no grace. Refused, nothing written.
        return _refuse("contention", req, path, sub)
    except StoreError as e:  # quota-store degradation: forwarded within the grace budget
        win = int(time.time() // 300)
        if _grace_window[0] != win:
            _grace_window[0] = win
            _grace.clear()
        n = _grace.get(sub, 0) + 1
        _grace[sub] = n
        _metric("DegradedChecks", dims={"Reason": "store"})
        log.warning(f"quota check degraded for {sub} ({e}); grace {n}/{GRACE_REQUESTS}")
        if n > GRACE_REQUESTS:
            return _refuse("store", req, path, sub)
        if forward is None:  # the read failed: forwarded as it came
            return _passthrough(req)
        # the write failed: forwarded as an admitted request is (clamp, usage
        # option, attribution header), without its estimate
        return {"interceptorOutputVersion": "1.0", "http": {"transformedGatewayRequest": forward}}

    allowed = deny_body is None
    rate = not allowed and deny_body["error"]["code"] == "rate_limit_exceeded"
    entry = {
        "decision": "allow" if allowed else "deny", "mode": ENFORCE_MODE, "sub": sub, "path": path,
        "est_usd": est_usd, "groups": groups[:5],
    }
    if tier_asked is not None:
        entry["tier_asked"] = tier_asked  # with the subject; forwarded as standard
    if not allowed:
        entry["reason"] = "rate" if rate else "quota"
    log.info(json.dumps(entry))

    if not allowed:
        _metric("DenyDecisions", dims={"Mode": ENFORCE_MODE, "Reason": entry["reason"]})
        if ENFORCE_MODE == "ENFORCE":
            hdrs = {"Retry-After": "60"} if rate else None
            return _short_circuit(429, deny_body, hdrs)
        # OBSERVE mode: log-only, forward

    return {"interceptorOutputVersion": "1.0", "http": {"transformedGatewayRequest": forward}}


def _unhandled(event):
    """What is answered when _handle raised. A request on a lane, or one whose
    path cannot be read: _refuse as `internal`. One on any other path: _refuse
    as `path`, as when nothing fails. The models listing, whose answer could
    not be made: the `internal` answer in both modes, since the listing is
    never forwarded. Only the response phase is passed on. An MCP event is
    answered as when nothing fails, in its own shape."""
    mcp = _mcp_part(event)
    if mcp is not None:
        if _mcp_response(mcp) is not None:
            return _mcp_passthrough(mcp)
        return _refuse_mcp("path", mcp)
    http = event.get("http") if isinstance(event, dict) else None
    http = http if isinstance(http, dict) else {}
    req = http.get("gatewayRequest")
    req = req if isinstance(req, dict) else {}
    path = req.get("path")
    known = isinstance(path, str) and path != ""
    if http.get("gatewayResponse"):
        return _passthrough(req)
    if known and _lane(path) is None:
        if not _is_models(path):
            return _refuse("path", req, path)
        _refuse("internal", req, path)  # logged and counted; OBSERVE's forward is not used
        return _refusal_response("internal")
    if known and ENFORCE_MODE != "ENFORCE":
        try:  # OBSERVE forwards it: asking for standard, if that much can be done
            req, _ = _hold_tier(req, _lane(path), path)
        except Exception:  # noqa: BLE001 - what failed in _handle may fail here; forwarded as it came
            pass
    return _refuse("internal", req, path if known else "")


def lambda_handler(event, context):
    # Outermost guard. The platform answers an exception with the Lambda error
    # and its stack trace (spike S7), so nothing may escape: the answer here is
    # either the request as it came or one fixed body (in an MCP answer, with
    # the request's id), never the exception.
    _tier_recorded[0] = False
    try:
        return _handle(event)
    except Exception as e:  # noqa: BLE001
        log.error(f"interceptor outer failure: {e.__class__.__name__}: {e}")
        _metric("DegradedChecks", dims={"Reason": "outer"})
        try:
            return _unhandled(event)
        except Exception:  # noqa: BLE001
            return _last_resort(event)


def _last_resort(event):
    """The answer when _unhandled raised too, in the shape of the event: the
    fixed refusal in ENFORCE, the request as it came in OBSERVE. Nothing is
    logged or counted here, and nothing here can fail: the MCP answers read
    types and fixed tables only."""
    mcp = _mcp_part(event)
    if mcp is not None:
        if ENFORCE_MODE == "ENFORCE" and _mcp_response(mcp) is None:
            return _mcp_refusal_response("internal", mcp)
        return _mcp_passthrough(mcp)
    if ENFORCE_MODE == "ENFORCE":
        return _INTERNAL_REFUSAL
    return {"interceptorOutputVersion": "1.0", "http": {}}


# built at import, so the `http` last resort above has nothing left that can fail
_INTERNAL_REFUSAL = _refusal_response("internal")
