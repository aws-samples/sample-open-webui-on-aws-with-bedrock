# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
The served check: on a schedule, is a request the gateway admits answered by
a model, on each lane?

Opt-in (`servedCheck=on`, infra/lib/served-check-settings.ts) and made by the
Gateway stack, so it needs no metering module. A run signs in as the check's
own user, sends one request on each lane named in LANES (chat/completions,
responses, messages), asking for the fewest output tokens the lane takes, and
holds every answer to 200 with a model's reply. It exercises the gateway's
authorizer (the app client and, where the group check is on, the group), the
interceptor, the gateway role's call to Amazon Bedrock and the model's answer.

The user. The function makes it in the pool's own directory at its first run
(AdminGetUser, then AdminCreateUser) and, at every run, sets its password to
that of a secret the stack generates (AdminSetUserPassword) and puts it in
the check's group (AdminAddUserToGroup). Setting the password every run is
what lets the check sign in after the secret has been made again
(`servedCheck` turned off and on) and after a first run that made the user
and went no further. It signs in through the check's app client,
which offers one flow, ADMIN_USER_PASSWORD_AUTH: only a caller with
cognito-idp:AdminInitiateAuth on the pool gets a token through it. The group
is the check's alone: it is in the gateway's list where the group check is
on, it is not a role of the application (the user cannot open it: no
password sign-in there, and no group of OAUTH_ALLOWED_ROLES) and it is no
cost-center group.

What a run reports. Every run that reaches its verdict writes exactly one of
ServedCheckOK or ServedCheckFailure (namespace METRIC_NAMESPACE). A failed run
(a lane refused, not answered, or answered with something that is not a
model's reply; or a run that could not get that far) writes ServedCheckFailure
and then raises, so the invocation itself fails: an alarm on the function's
Errors sees it as well as one on the metric. The log line of a failed lane
names the lane, the status and the error code. A run the function's
time-out ends writes neither metric: the invocation fails (the function's
Errors), and the silent alarm sees two such hours.

With the metering module on, the interceptor reserves an estimate for each of
the check's requests and nothing settles it (the check sends no usage event),
so the sweeper refunds it: the check's calls are billed by Amazon Bedrock and
are in no ledger row (docs/AWS_DEPLOYMENT_GUIDE.md, "The served check").

On the Responses lane the request says `store: false`: Amazon Bedrock keeps a
response for 30 days otherwise, and nothing reads this one again.
"""

import http.client
import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.config import Config

log = logging.getLogger()
log.setLevel(logging.INFO)

USER_POOL_ID = os.environ["USER_POOL_ID"]
CLIENT_ID = os.environ["CLIENT_ID"]
PASSWORD_SECRET_ARN = os.environ["PASSWORD_SECRET_ARN"]
# The gateway's inference address (…/inference), from the stack that makes both.
GATEWAY_URL = os.environ["GATEWAY_URL"]
USERNAME = os.environ.get("USERNAME", "served-check@example.invalid")
GROUP = os.environ.get("GROUP", "served-check")
TARGET_PREFIX = os.environ.get("TARGET_PREFIX", "bedrock/")
# Lane → model id, a JSON object (infra/lib/served-canary-settings.ts checks
# it, infra/lib/gateway-stack.ts sets it).
LANES = os.environ.get("LANES", '{"chat/completions": "qwen.qwen3-32b", "responses": "openai.gpt-oss-20b"}')
METRIC_NAMESPACE = os.environ.get("METRIC_NAMESPACE", "OpenWebUI/ServedCheck")

# Seconds a lane's call may wait for the connection and for each read of the
# answer. Three lanes that each give no answer and the sign-in fit the
# function's two minutes; it is a limit on each wait and not on the whole
# call, so a lane that answers slowly in pieces can outlast it, and then the
# function's time-out ends the run.
TIMEOUT_S = 30

# The calls before the lanes do not wait long either: a service that does not
# answer fails the run in seconds, with its report, and not at the time-out.
_AWS = Config(connect_timeout=3, read_timeout=5, retries={"total_max_attempts": 2, "mode": "standard"})
idp = boto3.client("cognito-idp", config=_AWS)
sm = boto3.client("secretsmanager", config=_AWS)
cw = boto3.client("cloudwatch", config=_AWS)


class ServedCheckFailed(Exception):
    """A run whose verdict is Failure: it has been reported; the invocation fails."""


def _metric(name: str):
    cw.put_metric_data(
        Namespace=METRIC_NAMESPACE,
        MetricData=[{"MetricName": name, "Value": 1, "Unit": "Count"}],
    )


def _password() -> str:
    return sm.get_secret_value(SecretId=PASSWORD_SECRET_ARN)["SecretString"]


def _ensure_user(password: str) -> None:
    try:
        idp.admin_get_user(UserPoolId=USER_POOL_ID, Username=USERNAME)
    except idp.exceptions.UserNotFoundException:
        idp.admin_create_user(UserPoolId=USER_POOL_ID, Username=USERNAME, MessageAction="SUPPRESS")
    # Every run, not only after the create: the secret is made again when the
    # check is turned off and on while the user stays in the pool, and a run
    # that made the user and ended before this call left it without a
    # permanent password. Setting the same password again changes nothing.
    idp.admin_set_user_password(UserPoolId=USER_POOL_ID, Username=USERNAME, Password=password, Permanent=True)


def _ensure_group() -> None:
    """Put the check's user in the check's group, every run: the token carries
    the groups the user is in when it is issued, and a user that exists may
    have been taken out of it. Adding a member again changes nothing."""
    idp.admin_add_user_to_group(UserPoolId=USER_POOL_ID, Username=USERNAME, GroupName=GROUP)


def _token(password: str) -> str:
    # The check's client offers only the admin flow: this call is signed with
    # the function's role (cognito-idp:AdminInitiateAuth on the pool).
    resp = idp.admin_initiate_auth(
        UserPoolId=USER_POOL_ID,
        ClientId=CLIENT_ID,
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": USERNAME, "PASSWORD": password},
    )
    return resp["AuthenticationResult"]["AccessToken"]


def _urlopen_https(target, timeout: float):
    """urlopen restricted to https (Bandit B310 / Ruff S310): urlopen honors
    every scheme its openers support, `file:` included, and the address comes
    from configuration, so the scheme is checked and not assumed."""
    url = target.full_url if isinstance(target, urllib.request.Request) else str(target)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"refusing URL that is not https://<host>: {url[:80]}")
    return urllib.request.urlopen(target, timeout=timeout)  # nosec B310 — scheme allowlisted above


def _post(token: str, url: str, payload: dict) -> tuple[int, dict]:
    """POST a JSON body to the gateway as the check's user: (status, the
    answer's JSON object; {} for an answer that is not one)."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with _urlopen_https(req, timeout=TIMEOUT_S) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, TypeError):
        return status, {}
    return status, body if isinstance(body, dict) else {}


def _chat(model: str) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "check"}], "max_tokens": 1}


def _responses(model: str) -> dict:
    # 16 is the least the Responses API takes for max_output_tokens. `store`
    # false: the response is not kept (30 days otherwise).
    return {"model": model, "input": "check", "max_output_tokens": 16, "store": False}


def _messages(model: str) -> dict:
    return {
        "model": model,
        "anthropic_version": "bedrock-2023-05-31",
        "messages": [{"role": "user", "content": "check"}],
        "max_tokens": 1,
    }


def _is_chat_reply(body: dict) -> bool:
    choices = body.get("choices")
    return isinstance(choices, list) and len(choices) > 0 and not body.get("error")


def _is_responses_reply(body: dict) -> bool:
    # "incomplete" is a reply cut at the output-token limit asked for; the
    # output list of a reasoning model can be empty at that limit.
    return body.get("object") == "response" and body.get("status") in ("completed", "incomplete") and not body.get("error")


def _is_messages_reply(body: dict) -> bool:
    return body.get("type") == "message" and isinstance(body.get("content"), list)


# lane → (the request's body for a model, what a model's reply looks like)
LANE = {
    "chat/completions": (_chat, _is_chat_reply),
    "responses": (_responses, _is_responses_reply),
    "messages": (_messages, _is_messages_reply),
}


def _lanes() -> dict:
    """LANES as lane → model id. A value that is not that fails the run."""
    try:
        lanes = json.loads(LANES)
    except ValueError:
        lanes = None
    if (
        not isinstance(lanes, dict)
        or not lanes
        or any(lane not in LANE or not isinstance(model, str) or not model for lane, model in lanes.items())
    ):
        raise ValueError(f"LANES must be a JSON object of lane ({', '.join(LANE)}) to model id, got {LANES[:200]!r}")
    return lanes


def _error_code(body: dict) -> str:
    """The error code of a refusal: `error.code` as the gateway, the
    interceptor and the OpenAI lanes write it, `error.type` as the Messages
    lane does."""
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or error.get("type") or "")[:64]
    return ""


def _failed_lanes(token: str, lanes: dict) -> list:
    """Call every lane, also after one that failed: the log says which."""
    url = GATEWAY_URL.rstrip("/")
    failed = []
    for lane, model in lanes.items():
        payload, is_reply = LANE[lane]
        try:
            status, body = _post(token, f"{url}/v1/{lane}", payload(f"{TARGET_PREFIX}{model}"))
        except (OSError, ValueError, http.client.HTTPException) as e:
            # no answer: refused connection, time-out, an answer cut short, an
            # address that is not https
            failed.append(lane)
            log.error(f"SERVED CHECK FAILED: lane={lane} status=none code={type(e).__name__} body={{}}")
            continue
        if status == 200 and is_reply(body):
            continue
        failed.append(lane)
        log.error(
            f"SERVED CHECK FAILED: lane={lane} status={status} code={_error_code(body)} "
            f"body={json.dumps(body).replace(token, '[token]')[:300]}"
        )
    return failed


def handler(event, context):
    try:
        lanes = _lanes()
        password = _password()
        _ensure_user(password)
        _ensure_group()
        failed = _failed_lanes(_token(password), lanes)
    except Exception:
        # A run that cannot reach its verdict is a failed run: report it and
        # let the invocation fail. If the report cannot be written either, the
        # invocation still fails, and the silent alarm sees a check that
        # reports neither OK nor Failure.
        log.exception("served check could not complete its run")
        try:
            _metric("ServedCheckFailure")
        except Exception:
            log.exception("served check could not report its failure")
        raise
    if failed:
        # The invocation fails whether or not the report could be written.
        try:
            _metric("ServedCheckFailure")
        except Exception:
            log.exception("served check could not report its failure")
        raise ServedCheckFailed(f"no model's reply on {', '.join(failed)}")
    # A report that cannot be written raises: no run ends without an error
    # and without a report.
    _metric("ServedCheckOK")
    log.info(f"served check OK (200 with a model's reply on {', '.join(lanes)})")
