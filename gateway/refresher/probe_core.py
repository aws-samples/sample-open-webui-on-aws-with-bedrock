# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Shared Bedrock Mantle capability-probe logic.

Used by both the CLI (scripts/probe-model-capabilities.py) and the scheduled
refresher Lambda (gateway/refresher/index.py) so the classification rules live
in exactly one place.

What it does: for every model in the Mantle catalog, decide which OpenAI-
compatible "lane" it belongs to by *actually invoking* it — model listings on
Mantle carry no capability metadata, and a listed model is not necessarily
invocable (see the two hard-won facts below).

Two facts this encodes, both learned the hard way against live Mantle:

  1. A lane is served on MORE THAN ONE PATH. OpenAI-branded families (gpt-5.x)
     answer on `/openai/v1/*`; open-weight models (gpt-oss, etc.) answer on the
     generic `/v1/*`. A model is "responses-capable" if EITHER responses path
     returns 200 (and no probe of it left the account gate unseen, see
     classify). Probing only `/v1/responses` yields a literally-true but
     misleading "does not support the '/v1/responses' API" 400 for every gpt-5.x
     model. The gateway's bedrock-mantle connector path-rewrites to whichever
     path a model needs, so "works on either path here" == "works through the
     gateway lane".

  2. The account gate ("Berm is not enabled for this account", HTTP 401) is NOT
     enforced uniformly across paths on the public endpoint — a gated model can
     return 401 on `/v1/*` yet 200 on `/openai/v1/*`. The gateway DOES enforce
     it, so if a model reports the gate on ANY path it is not usable through the
     gateway and must be excluded from every lane. We therefore probe all
     candidate paths (never short-circuit on first success) so the gate is
     always observed.

Auth: SigV4 with the caller's AWS credentials, signing service "bedrock"
(bedrock-mantle's HTTP API accepts SigV4; API keys are only needed for the
OpenAI SDK).
"""

import concurrent.futures
import json

import boto3
import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

ANTHROPIC_BEDROCK_VERSION = "bedrock-2023-05-31"

# Candidate paths per lane (all probed; classify() says what a 200 on one decides).
CHAT_PATHS = ["/v1/chat/completions", "/openai/v1/chat/completions"]
RESP_PATHS = ["/v1/responses", "/openai/v1/responses"]
MSG_PATHS = ["/anthropic/v1/messages"]

# Big enough that reasoning models (gpt-5.x reject a tiny budget as "below
# minimum" — which is NOT an unsupported-API signal) accept the probe.
PROBE_MAX_TOKENS = 1024

# The account-gate marker. A model reporting this on any path is excluded.
GATE_MARKER = "not enabled for this account"


LANES = ("chat_completions", "responses", "messages")

# How one probe ended.
YES, NO, UNKNOWN = "yes", "no", "unknown"
# A probe the service took and did not answer in time. Kept apart from the
# other unknowns: the account gate answers at once, so a request that reached
# the service and is still being worked on is not a place a gate can hide.
TIMEOUT = "timeout"
# A probe that never reached the service (no connection in time): it says
# nothing, the gate included.
UNREACHED = "unreached"


def _signer(region, creds):
    def signed(method, path, payload=None, timeout=45):
        base = f"https://bedrock-mantle.{region}.api.aws"
        body = json.dumps(payload).encode() if payload is not None else None
        req = AWSRequest(method=method, url=f"{base}{path}", data=body,
                         headers={"Content-Type": "application/json"})
        SigV4Auth(creds, "bedrock", region).add_auth(req)
        try:
            r = requests.request(method, f"{base}{path}", data=body,
                                 headers=dict(req.headers), timeout=timeout)
        except requests.exceptions.ConnectTimeout:
            return UNREACHED, ""
        except requests.exceptions.Timeout:
            return TIMEOUT, ""
        try:
            err = r.json().get("error", {}).get("message", "")
        except Exception:
            err = ""
        return r.status_code, err if isinstance(err, str) else ""

    return signed


def answer(status):
    """What one probe's status says about the model on that path.

    Only 200 is YES. A timeout (ours, or the service's own 408), a 429 or a
    5xx is UNKNOWN: the model was slow, the account was throttled or the
    service failed, and none of those says whether the model serves the lane.
    Every other status is the service refusing the request, NO."""
    if status == 200:
        return YES
    if status in (TIMEOUT, UNREACHED, 408, 429):
        return UNKNOWN
    if isinstance(status, int) and 500 <= status <= 599:
        return UNKNOWN
    return NO


def classify(probes):
    """One model's verdict per lane, from its probes on every path.

    probes: {lane: [(status, error_text), ...]}, one pair per candidate path.
    Returns {lane: YES | NO | UNKNOWN}.

      - The account gate, reported on any path, is NO for every lane (fact 2).
      - A lane with a 200 is YES. It is held at UNKNOWN when any probe of the
        model ended in 408, 429 or 5xx or never reached the service: that
        path's answer might have been the gate. A probe the service took and
        did not answer in time (TIMEOUT) holds nothing: the gate answers at once.
      - A lane with no 200 is UNKNOWN when one of its own paths gave no answer
        (timeout, 408, 429, 5xx), NO when every path refused."""
    refusals = " ".join(err for answers in probes.values()
                        for status, err in answers if answer(status) == NO)
    if GATE_MARKER in refusals:
        return {lane: NO for lane in probes}
    gate_unseen = any(answer(status) == UNKNOWN and status != TIMEOUT
                      for answers in probes.values() for status, _ in answers)
    verdicts = {}
    for lane, answers in probes.items():
        kinds = [answer(status) for status, _ in answers]
        if YES in kinds:
            verdicts[lane] = UNKNOWN if gate_unseen else YES
        elif UNKNOWN in kinds:
            verdicts[lane] = UNKNOWN
        else:
            verdicts[lane] = NO
    return verdicts


def fetch_catalog(region, creds):
    """Return the list of 'available' model ids from Mantle's /v1/models."""
    url = f"https://bedrock-mantle.{region}.api.aws/v1/models"
    req = AWSRequest(method="GET", url=url)
    SigV4Auth(creds, "bedrock", region).add_auth(req)
    r = requests.get(url, headers=dict(req.headers), timeout=30)
    r.raise_for_status()
    return [m["id"] for m in r.json().get("data", [])
            if m.get("status", "available") == "available"]


def probe_matrix(region, creds=None, max_workers=4, log=None):
    """Probe the whole catalog and return the capability matrix dict:
        {"region", "chat_completions": [...], "responses": [...], "messages": [...],
         "unknown": {"chat_completions": [...], "responses": [...], "messages": [...]}}

    The lane lists hold the models the probe saw answer. "unknown" holds, per
    lane, the models it could not decide (see classify): the caller keeps
    their previous state with settle(), it must not read them as removed.

    creds: frozen AWS credentials; defaults to the ambient boto3 session (the
    Lambda execution role / the CLI caller). max_workers kept modest because
    each model now issues up to 5 probes and the account throttles bursts.
    """
    creds = creds or boto3.Session().get_credentials().get_frozen_credentials()
    signed = _signer(region, creds)
    models = fetch_catalog(region, creds)
    if log:
        log(f"probing {len(models)} models across "
            f"{len(CHAT_PATHS)}+{len(RESP_PATHS)}+{len(MSG_PATHS)} paths on bedrock-mantle.{region}")

    def every(paths, body):
        # Every candidate path, even after a success: the account gate may show
        # on one path while another returns 200 (fact 2 above).
        return [signed("POST", p, body) for p in paths]

    def probe(mid):
        hi = [{"role": "user", "content": "hi"}]
        # `store: false` on the two OpenAI lanes: without it Amazon Bedrock
        # keeps each answered Responses probe for 30 days in the account that
        # ran it. The Messages lane has no such field.
        return mid, classify({
            "chat_completions": every(CHAT_PATHS, {
                "model": mid, "messages": hi, "max_tokens": PROBE_MAX_TOKENS, "store": False}),
            "responses": every(RESP_PATHS, {
                "model": mid, "input": hi, "max_output_tokens": PROBE_MAX_TOKENS, "store": False}),
            "messages": every(MSG_PATHS, {
                "model": mid, "anthropic_version": ANTHROPIC_BEDROCK_VERSION,
                "max_tokens": PROBE_MAX_TOKENS, "messages": hi}),
        })

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        for mid, verdicts in ex.map(probe, models):
            results[mid] = verdicts

    matrix = {"region": region}
    for lane in LANES:
        matrix[lane] = sorted(m for m, v in results.items() if v[lane] == YES)
    matrix["unknown"] = {lane: sorted(m for m, v in results.items() if v[lane] == UNKNOWN)
                         for lane in LANES}
    return matrix


def settle(matrix, previous):
    """Lane lists with every undecided model left in the state it had.

    matrix: what probe_matrix returned. previous: the lane lists the models
    are judged against (the served list for the refresher, the snapshot file
    for the CLI); a lane it lacks is empty.

    Returns (caps, kept): caps is {lane: sorted ids}, a model the probe could
    not decide being in a lane only if previous had it there. kept is
    {lane: {"in": [...], "out": [...]}} for the lanes with such models, so a
    report can name them."""
    caps, kept = {}, {}
    for lane in LANES:
        before = set((previous or {}).get(lane) or [])
        undecided = set((matrix.get("unknown") or {}).get(lane) or [])
        stay = undecided & before
        caps[lane] = sorted(set(matrix[lane]) | stay)
        if undecided:
            kept[lane] = {"in": sorted(stay), "out": sorted(undecided - before)}
    return caps, kept


def kept_text(kept):
    """One line per lane naming the models settle() left as they were."""
    lines = []
    for lane in LANES:
        if lane not in kept:
            continue
        parts = [f"{label}: {', '.join(kept[lane][key])}"
                 for key, label in (("in", "kept in"), ("out", "kept out")) if kept[lane][key]]
        lines.append(f"[{lane}] " + "; ".join(parts))
    return "\n".join(lines)


CAPS_COMMENT = (
    "Mantle model capability matrix by OpenAI-compatible API. The gateway "
    "models-filter interceptor filters /v1/models to these lists so Open WebUI "
    "only surfaces models that actually work on each connection's API. "
    "Regenerate with scripts/probe-model-capabilities.py (or the opt-in "
    "scheduled refresher). Account-gated models are excluded. Probed by "
    "invocation across /v1/* and /openai/v1/* paths — listing is not "
    "capability-aware."
)
