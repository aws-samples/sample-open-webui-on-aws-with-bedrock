# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
AgentCore Gateway REQUEST interceptor v2 — capability filter + quota enforcement.

Superset of gateway/interceptor/index.py (the base sample's models filter),
installed on the gateway ONLY when the metering module is enabled. Behavior
per request (docs/METERING.md, "Enforcement contract"):

  GET …/models            → capability-filtered synthetic list (unchanged)
  POST inference paths    → 1. verify the caller's JWT (JWKS, refresh-on-kid)
                            2. read quota + RPM state (DynamoDB, ~3-5 ms)
                            3. over hard limit / RPM exhausted → 429 short-circuit
                            4. else: clamp per-lane max tokens, force
                               stream_options.include_usage (chat lane), inject
                               the per-team attribution header, write the
                               admission floor-debit estimate, forward
  anything else           → passthrough

Failure posture, by mode (docs/METERING.md, "Assurance and failure posture"):

  ENFORCE   An inference request is forwarded only once it has been metered:
            a locally verified subject, a table, a JSON-object body and a
            quota read. One that cannot be metered is refused, each cause with
            its own `Reason` on Metering/DenyDecisions (REFUSALS below). The
            one exception is a quota-store read that fails: it is forwarded
            within a bounded grace budget (GRACE_REQUESTS per subject, per
            container, per 5 minutes) and refused after it. Anything unhandled
            is refused with one fixed opaque body: the platform's own answer
            to an exception carries a stack trace (spike S7), so nothing is
            allowed to reach it.
  OBSERVE   Never refuses. Every decision ENFORCE would have taken is logged
            and counted with Mode=OBSERVE, and the request is forwarded (the
            runbook's G2 ramp).

The models listing and non-inference paths are the same in both modes.
"""

import base64
import hashlib
import json
import logging
import os
import sys
import time
import urllib.parse
import urllib.request

log = logging.getLogger()
log.setLevel(logging.INFO)

import boto3

# ── Config ──────────────────────────────────────────────────────────────────
# Large config (capability matrix) ships as a JSON file bundled into this
# Lambda's asset by the CDK gateway stack — the 4 KB env-var ceiling can't
# hold it. Env vars override for tests. Pricing comes from the DynamoDB
# catalog through the shared resolver staged in ./pricing/ (design D6), so
# the admission estimate and the settle path price identically (Req 8.4).
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..", "..", "metering")):  # task root / repo tree
    if _p not in sys.path:
        sys.path.insert(0, _p)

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
    try:
        with open(os.path.join(_HERE, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


CAPS = json.loads(os.environ["MODEL_CAPS"]) if os.environ.get("MODEL_CAPS") else _bundled("model-capabilities.json")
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

INFERENCE_SUFFIXES = ("/chat/completions", "/responses", "/messages")

ddb = boto3.client("dynamodb") if TABLE else None
cw = boto3.client("cloudwatch")

# ── JWKS cache (refresh on unknown kid) ─────────────────────────────────────
_jwks: dict = {"keys": {}, "fetched": 0.0}
# per-container degradation grace tally {sub: count}, reset every 5 minutes —
# while quota reads fail, each subject is forwarded GRACE_REQUESTS times per
# window by each container, then refused until the window turns (0 = no grace)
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
    "store": _NOT_AVAILABLE,            # quota read failed and the grace budget is spent
    "body": (
        400, "invalid_request_error", "invalid_request_body",
        "The request body must be a JSON object.", None,
    ),
    "internal": (
        500, "internal_error", "internal_error",
        "The request could not be processed.", None,
    ),
}


def _refusal_response(reason: str):
    status, etype, code, message, headers = REFUSALS[reason]
    return _short_circuit(status, {"error": {"message": message, "type": etype, "code": code}}, headers)


def _refuse(reason: str, req: dict, path: str, sub: str = "unknown"):
    """A request that cannot be metered: refused in ENFORCE, forwarded as it
    came in OBSERVE. Both modes log the decision and count it by reason."""
    log.info(json.dumps({
        "decision": "deny", "mode": ENFORCE_MODE, "reason": reason, "sub": sub, "path": str(path)[:200],
    }))
    _metric("DenyDecisions", dims={"Mode": ENFORCE_MODE, "Reason": reason})
    if ENFORCE_MODE == "ENFORCE":
        return _refusal_response(reason)
    return _passthrough(req)


def _is_models(path: str) -> bool:
    return path.rstrip("/").endswith("/models")


def _is_inference(path: str) -> bool:
    return any(path.rstrip("/").endswith(s) for s in INFERENCE_SUFFIXES)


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


# ── models listing (unchanged behavior from the base interceptor) ───────────

def _models_response(headers: dict):
    flavor = headers.get("x-models-flavor", DEFAULT_FLAVOR)
    allow = CAPS.get(flavor, CAPS.get(DEFAULT_FLAVOR, []))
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


def _read_state(sub: str, window: str, minute: str):
    """One BatchGetItem: user counter + policy rows + rpm bucket."""
    keys = [
        {"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        {"pk": {"S": f"POLICY#USER#{sub}"}, "sk": {"S": "POLICY"}},
        {"pk": {"S": "POLICY#DEFAULT"}, "sk": {"S": "POLICY"}},
        {"pk": {"S": f"RPM#{sub}#{minute}"}, "sk": {"S": "RPM"}},
    ]
    resp = ddb.batch_get_item(RequestItems={TABLE: {"Keys": keys, "ConsistentRead": False}})
    items = {i["pk"]["S"]: i for i in resp.get("Responses", {}).get(TABLE, [])}
    return items


class StoreReadError(Exception):
    """The quota state could not be read."""


def _admit(sub: str, groups: list, body_bytes: int, parsed: dict, path: str) -> tuple[bool, dict | None, float]:
    """Returns (allowed, deny_body_or_None, est_usd).

    StoreReadError is the one failure the grace budget answers: the read of
    the quota state. Anything else raised here is not a store failure."""
    now = int(time.time())
    window = time.strftime("%Y-%m", time.gmtime(now))
    minute = time.strftime("%Y%m%d%H%M", time.gmtime(now))
    try:
        items = _read_state(sub, window, minute)
    except Exception as e:  # noqa: BLE001
        raise StoreReadError(e.__class__.__name__) from None

    counter = items.get(f"USE#{sub}#{window}", {})
    used = float(counter.get("used_usd", {}).get("N", "0")) + max(
        0.0, float(counter.get("est_usd", {}).get("N", "0"))
    )
    policy = items.get(f"POLICY#USER#{sub}") or items.get("POLICY#DEFAULT") or {}
    hard = float(policy.get("hard_limit_usd", {}).get("N", str(HARD_DEFAULT_USD)))
    rpm_limit = int(policy.get("rpm_limit", {}).get("N", str(RPM_LIMIT_DEFAULT)))
    rpm_used = int(items.get(f"RPM#{sub}#{minute}", {}).get("n", {}).get("N", "0"))

    # estimate: bytes/4 input + per-lane clamped output, priced (worst-case bound)
    _, rate_in, rate_out = _est_rates(str(parsed.get("model", "")))
    est_in_tokens = max(1, body_bytes // EST_INPUT_DIVISOR)
    if path.endswith("/responses"):
        out_field = "max_output_tokens"
    else:
        out_field = "max_tokens"
    est_out_tokens = min(int(parsed.get(out_field) or MAX_TOKENS_CLAMP), MAX_TOKENS_CLAMP)
    est_usd = round(est_in_tokens * rate_in + est_out_tokens * rate_out, 8)

    if hard > 0 and used >= hard:
        return False, _quota_error("resets on the 1st"), est_usd
    if rpm_limit > 0 and rpm_used >= rpm_limit:
        return False, {
            "error": {
                "message": f"Rate limit: {rpm_limit} requests/minute. Retry shortly.",
                "type": "rate_limit_exceeded",
                "code": "rate_limit_exceeded",
            }
        }, est_usd
    return True, None, est_usd


def _billing_group(groups: list) -> str:
    """First CONFIGURED group wins (config/metering-groups.json order), so
    per-group invoices are deterministic for multi-group users (design §4.3)."""
    for configured in GROUP_ORDER:
        if configured in groups:
            return configured
    return "unassigned"


def _floor_debit(sub: str, groups: list, est_usd: float, model_raw: str, path: str, body_hash: str):
    """Idempotent admission estimate + RPM tick. Hash key survives gateway retries."""
    now = int(time.time())
    window = time.strftime("%Y-%m", time.gmtime(now))
    minute = time.strftime("%Y%m%d%H%M", time.gmtime(now))
    est_key = hashlib.sha256(f"{sub}#{body_hash}#{minute}".encode()).hexdigest()[:32]
    # EST rows carry the PARSED catalog key so the debit Lambda's estimate
    # match (same sub + model) finds them regardless of gateway/profile prefixes
    model = parse_model_ref(model_raw).key
    lane = next((s.strip("/") for s in INFERENCE_SUFFIXES if path.endswith(s)), "unknown")
    billing_group = _billing_group(groups)
    # RPM tick FIRST — every admitted request counts against the rate bucket,
    # including gateway retries and identical resends (else repeat traffic is
    # invisible to rate limiting).
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": f"RPM#{sub}#{minute}"}, "sk": {"S": "RPM"}},
        UpdateExpression="ADD n :one SET #t = :ttl",
        ExpressionAttributeNames={"#t": "ttl"},
        ExpressionAttributeValues={":one": {"N": "1"}, ":ttl": {"N": str(now + 120)}},
    )
    try:
        ddb.put_item(
            TableName=TABLE,
            Item={
                "pk": {"S": f"EST#est#{est_key}"},
                "sk": {"S": "EST"},
                "state": {"S": "OPEN"},
                "created_at": {"N": str(now)},
                "sub": {"S": sub},
                "window": {"S": window},
                "billing_group": {"S": billing_group},
                "model": {"S": model},
                "lane": {"S": lane},
                "usd": {"N": str(est_usd)},
                "ttl": {"N": str(now + 7 * 24 * 3600)},
            },
            ConditionExpression="attribute_not_exists(pk)",
        )
    except ddb.exceptions.ConditionalCheckFailedException:
        return  # duplicate admission (gateway retry) — estimate already in force
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        UpdateExpression="ADD est_usd :e SET updated_at = :now",
        ExpressionAttributeValues={":e": {"N": str(est_usd)}, ":now": {"N": str(now)}},
    )


def _mutate_request(parsed: dict, path: str, claims: dict) -> dict:
    """Clamp per-lane output tokens, force include_usage, inject project header."""
    if path.endswith("/responses"):
        field = "max_output_tokens"
    else:
        field = "max_tokens"
    current = parsed.get(field)
    if current is None or int(current) > MAX_TOKENS_CLAMP:
        parsed[field] = MAX_TOKENS_CLAMP
    if path.endswith("/chat/completions") and parsed.get("stream"):
        so = parsed.get("stream_options") or {}
        so["include_usage"] = True
        parsed["stream_options"] = so
    return parsed


def _project_header(path: str, claims: dict) -> dict:
    if not PROJECT_MAP:
        return {}
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [groups]
    proj = PROJECT_MAP.get(_billing_group(groups)) or PROJECT_MAP.get("*")
    if not proj:
        return {}
    # Lane-specific attribution header (spike S6: Messages rejects OpenAI-Project)
    header = "anthropic-workspace-id" if path.endswith("/messages") else "OpenAI-Project"
    return {header: proj}


# ── main handler ────────────────────────────────────────────────────────────

def _handle(event):
    http = event.get("http") or {}
    if http.get("gatewayResponse"):
        return {"interceptorOutputVersion": "1.0", "http": {}}
    req = http.get("gatewayRequest") or {}
    path = req.get("path", "")
    headers = {k.lower(): v for k, v in (req.get("headers") or {}).items()}

    # 1. models listing: capability filter (NEVER quota-blocked — discovery stays up)
    if _is_models(path):
        return _models_response(headers)

    # 2. non-inference paths: passthrough untouched
    if not _is_inference(path):
        return _passthrough(req)

    # 3. inference: identity → table → body → quota → mutate-and-forward.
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

    body_bytes = len(json.dumps(parsed).encode())
    body_hash = hashlib.sha256(json.dumps(parsed, sort_keys=True).encode()).hexdigest()[:16]

    try:
        allowed, deny_body, est_usd = _admit(sub, groups, body_bytes, parsed, path)
    except StoreReadError as e:  # quota-store degradation: forwarded within the grace budget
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
        return _passthrough(req)

    decision = "allow" if allowed else "deny"
    rate = not allowed and deny_body["error"]["code"] == "rate_limit_exceeded"
    entry = {
        "decision": decision, "mode": ENFORCE_MODE, "sub": sub, "path": path,
        "est_usd": est_usd, "groups": groups[:5],
    }
    if not allowed:
        entry["reason"] = "rate" if rate else "quota"
    log.info(json.dumps(entry))

    if not allowed:
        _metric("DenyDecisions", dims={"Mode": ENFORCE_MODE, "Reason": entry["reason"]})
        if ENFORCE_MODE == "ENFORCE":
            hdrs = {"Retry-After": "60"} if rate else None
            return _short_circuit(429, deny_body, hdrs)
        # OBSERVE mode: log-only, forward

    # Build what is forwarded before anything is written: a request that cannot
    # be rewritten is refused (outermost handler) and leaves no estimate behind.
    model_raw = str(parsed.get("model", ""))
    parsed = _mutate_request(parsed, path, claims)
    out_headers = _project_header(path, claims)

    try:
        _floor_debit(sub, groups, est_usd, model_raw, path, body_hash)
    except Exception as e:  # noqa: BLE001 — estimate write failure never blocks
        _metric("DegradedChecks", dims={"Reason": "estimate"})
        log.warning(f"floor debit failed for {sub}: {e.__class__.__name__}")

    out = {"body": _encode_body(parsed, was_b64)}
    if out_headers:
        out["headers"] = out_headers
    return {"interceptorOutputVersion": "1.0", "http": {"transformedGatewayRequest": out}}


def _unhandled(event):
    """What is answered when _handle raised. An inference request, or one whose
    path cannot be read, was not metered: _refuse. The models listing, other
    paths and the response phase are forwarded, as they are when nothing fails."""
    http = event.get("http") if isinstance(event, dict) else None
    http = http if isinstance(http, dict) else {}
    req = http.get("gatewayRequest")
    req = req if isinstance(req, dict) else {}
    path = req.get("path")
    known = isinstance(path, str) and path != ""
    if http.get("gatewayResponse") or (known and not _is_inference(path)):
        return _passthrough(req)
    return _refuse("internal", req, path if known else "")


def lambda_handler(event, context):
    # Outermost guard. The platform answers an exception with the Lambda error
    # and its stack trace (spike S7), so nothing may escape: the answer here is
    # either the request as it came or one fixed body, never the exception.
    try:
        return _handle(event)
    except Exception as e:  # noqa: BLE001
        log.error(f"interceptor outer failure: {e.__class__.__name__}: {e}")
        _metric("DegradedChecks", dims={"Reason": "outer"})
        try:
            return _unhandled(event)
        except Exception:  # noqa: BLE001
            if ENFORCE_MODE == "ENFORCE":
                return _INTERNAL_REFUSAL
            return {"interceptorOutputVersion": "1.0", "http": {}}


# built at import, so the last resort above has nothing left that can fail
_INTERNAL_REFUSAL = _refusal_response("internal")
