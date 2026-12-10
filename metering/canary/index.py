# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering canaries — prove both failure directions hourly (design §4.2/§4.8).

Prior art shows metering and enforcement regress INDEPENDENTLY (LiteLLM
#26672: spend tracked, blocking silently gone), so one canary per direction:

  MODE=block    a synthetic user pinned over a ~zero quota calls the gateway;
                anything other than HTTP 429/quota_exceeded ⇒ BlockCanaryFailure.
  MODE=capture  a synthetic user emits a usage event to the metering bus and
                asserts its counter settles (req_count increments) within 60 s;
                no settle ⇒ CaptureCanaryFailure. This exercises the
                bus → debit → transactional-settle pipeline the seeded filter
                feeds. (Filter emission itself is proven at deploy-verify and
                watched by the capture-liveness alarm.)

The canary manages its own Cognito user at runtime (AdminGetUser →
AdminCreateUser + AdminSetUserPassword from a Secrets Manager password), puts
it in the canaries' group at every run (AdminAddUserToGroup: the gateway's
group check lets that group through, and it gives no role in the application
and no cost-center group) and
discovers the gateway URL from SSM — both written by the gateway stack —
so no CloudFormation cycle exists between the metering and gateway stacks.
Canary traffic is tagged source=CANARY and excluded from spend metrics.

Every run that completes reports exactly one of <Mode>CanaryOK or
<Mode>CanaryFailure; a run that ends in an error reports Failure and fails.
The stack alarms on a reported Failure and, separately, on a canary that has
reported neither (metering-stack.ts, the "-canary-silent" alarms).
"""

import base64
import json
import logging
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

MODE = os.environ["MODE"]  # block | capture
TABLE = os.environ["TABLE"]
BUS = os.environ.get("BUS", "")
USER_POOL_ID = os.environ["USER_POOL_ID"]
CLIENT_ID = os.environ["CLIENT_ID"]
PASSWORD_SECRET_ARN = os.environ["PASSWORD_SECRET_ARN"]
GATEWAY_URL_PARAM = os.environ["GATEWAY_URL_PARAM"]
USERNAME = os.environ.get("USERNAME", f"metering-{MODE}-canary@example.invalid")
# The group the gateway's group check lets the canaries through by
# (infra/lib/gateway-stack.ts makes it, with the canary app client).
CANARY_GROUP = os.environ.get("CANARY_GROUP", "metering-canary")
MODEL = os.environ.get("CANARY_MODEL", "qwen.qwen3-32b")
TARGET_PREFIX = os.environ.get("TARGET_PREFIX", "bedrock/")

idp = boto3.client("cognito-idp")
ddb = boto3.client("dynamodb")
ssm = boto3.client("ssm")
sm = boto3.client("secretsmanager")
events = boto3.client("events")
cw = boto3.client("cloudwatch")


def _metric(name: str, value: float = 1):
    cw.put_metric_data(
        Namespace="Metering",
        MetricData=[{"MetricName": name, "Value": value, "Unit": "Count"}],
    )


def _password() -> str:
    return sm.get_secret_value(SecretId=PASSWORD_SECRET_ARN)["SecretString"]


def _ensure_user() -> None:
    try:
        idp.admin_get_user(UserPoolId=USER_POOL_ID, Username=USERNAME)
    except idp.exceptions.UserNotFoundException:
        idp.admin_create_user(UserPoolId=USER_POOL_ID, Username=USERNAME, MessageAction="SUPPRESS")
        idp.admin_set_user_password(
            UserPoolId=USER_POOL_ID, Username=USERNAME, Password=_password(), Permanent=True
        )


def _ensure_group() -> None:
    """Put the canary user in the canaries' group, every run.

    The gateway refuses a token that holds none of its permitted groups
    (403 insufficient_scope), and the canaries' own group is in that list.
    _ensure_user adds nothing to a user that exists, so this is a step of its
    own, before the sign-in: the token carries the groups the user is in when
    it is issued. Adding a user that is already a member changes nothing.
    """
    idp.admin_add_user_to_group(UserPoolId=USER_POOL_ID, Username=USERNAME, GroupName=CANARY_GROUP)


def _token() -> str:
    # The canary client offers only the admin flow: this call is signed with the
    # function's role (cognito-idp:AdminInitiateAuth on the pool).
    resp = idp.admin_initiate_auth(
        UserPoolId=USER_POOL_ID,
        ClientId=CLIENT_ID,
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": USERNAME, "PASSWORD": _password()},
    )
    return resp["AuthenticationResult"]["AccessToken"]


def _sub(token: str) -> str:
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return claims["sub"]


def _set_policy(sub: str, hard_usd: str):
    """Set the canary user's policy row to the canary's own values, every run.

    The row is this function's: a run does not depend on what an earlier run,
    or anyone else, left in it. The limits and the note are written again, and
    what an edit through the admin API adds (a time box, who edited and when)
    is removed, so the row a run leaves is the row a first run creates.
    created_at is written once and kept (the console's policy list shows it).
    """
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": f"POLICY#USER#{sub}"}, "sk": {"S": "POLICY"}},
        UpdateExpression=(
            "SET hard_limit_usd = :limit, soft_limit_usd = :limit, rpm_limit = :rpm, #note = :note, "
            # estimates-GSI stamp: the console's policy list queries state=POLICY
            "#state = :policy, created_at = if_not_exists(created_at, :now) "
            "REMOVE override_until, updated_by, updated_at"
        ),
        ExpressionAttributeNames={"#state": "state", "#note": "note"},
        ExpressionAttributeValues={
            ":limit": {"N": hard_usd},
            ":rpm": {"N": "60"},
            ":note": {"S": f"metering {MODE} canary policy (managed by the canary Lambda)"},
            ":policy": {"S": "POLICY"},
            ":now": {"N": str(int(time.time()))},
        },
    )


def _gateway_url() -> str:
    return ssm.get_parameter(Name=GATEWAY_URL_PARAM)["Parameter"]["Value"].rstrip("/")


def _urlopen_https(target, timeout: float):
    """urlopen restricted to https (Bandit B310 / Ruff S310).

    urlopen honors every scheme its installed openers support — `file:`, `ftp:`,
    and custom schemes included — so a URL that is ever influenced by
    configuration or another service could be turned into a local-file read.
    The gateway URL here comes from an SSM parameter, so the scheme is checked
    rather than assumed.
    """
    url = target.full_url if isinstance(target, urllib.request.Request) else str(target)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"refusing URL that is not https://<host>: {url[:80]}")
    return urllib.request.urlopen(target, timeout=timeout)  # nosec B310 — scheme allowlisted above


def _chat(token: str, url: str) -> tuple[int, dict]:
    body = json.dumps(
        {
            "model": f"{TARGET_PREFIX}{MODEL}",
            "messages": [{"role": "user", "content": "canary"}],
            "max_tokens": 4,
        }
    ).encode()
    req = urllib.request.Request(
        f"{url}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with _urlopen_https(req, timeout=45) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except (ValueError, TypeError):
            return e.code, {}


# Tries of the block canary's write to its own counter: the first, and one
# more each time DynamoDB refuses it because a transaction (the admission or
# the settlement of an earlier run's request) holds the row. Before each
# further try it waits a random time up to PIN_BACKOFF_S, doubled each time
# (0.16 s before the last), as the interceptor does for its own.
PIN_ATTEMPTS = 5
PIN_BACKOFF_S = 0.02


def _pin_counter(sub: str, window: str):
    """Set the counter's recorded spend to the pinned value. A write refused
    for a transaction's hold is tried again; any other error, and the conflict
    of the last try, is raised."""
    for attempt in range(PIN_ATTEMPTS):
        try:
            ddb.update_item(
                TableName=TABLE,
                Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
                UpdateExpression="SET used_usd = :one",
                ExpressionAttributeValues={":one": {"N": "1"}},
            )
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "TransactionConflictException" or attempt + 1 == PIN_ATTEMPTS:
                raise
        time.sleep(random.uniform(0, PIN_BACKOFF_S * 2 ** attempt))  # nosec B311 — jitter, not a secret


def _counter(sub: str, window: str) -> dict:
    return ddb.get_item(
        TableName=TABLE,
        Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        ConsistentRead=True,
    ).get("Item") or {}


def run_block(sub: str, token: str):
    # Pin the canary over its limit so EVERY call must be denied. Both rows
    # are set on every run, not only created: a policy that was raised or a
    # counter that was reset since the last run is put back before the call.
    window = time.strftime("%Y-%m", time.gmtime())
    _set_policy(sub, "0.000001")
    _pin_counter(sub, window)
    status, body = _chat(token, _gateway_url())
    code = ((body or {}).get("error") or {}).get("code", "")
    if status == 429 and code == "quota_exceeded":
        _metric("BlockCanaryOK")
        log.info("block canary OK (429 quota_exceeded)")
    else:
        _metric("BlockCanaryFailure")
        log.error(f"BLOCK CANARY FAILED: status={status} code={code} body={json.dumps(body)[:300]}")


def run_capture(sub: str, token: str):
    # The policy is set each run; the counter is the pipeline's to write and
    # this canary only reads it.
    _set_policy(sub, "1000")
    window = time.strftime("%Y-%m", time.gmtime())
    before = int(_counter(sub, window).get("req_count", {}).get("N", "0"))
    events.put_events(
        Entries=[
            {
                "Source": "openwebui.metering",
                "DetailType": "usage",
                "EventBusName": BUS,
                "Detail": json.dumps(
                    {
                        "sub": sub,
                        "groups": ["canary"],
                        "model": MODEL,
                        "response_id": f"canary-{uuid.uuid4().hex}",
                        "input_tokens": 1000,
                        "output_tokens": 100,
                        "source": "CANARY",
                        "ts": int(time.time()),
                    }
                ),
            }
        ]
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        after = int(_counter(sub, window).get("req_count", {}).get("N", "0"))
        if after > before:
            _metric("CaptureCanaryOK")
            log.info(f"capture canary OK (req_count {before}→{after})")
            return
        time.sleep(5)
    _metric("CaptureCanaryFailure")
    log.error("CAPTURE CANARY FAILED: usage event did not settle within 60s")


def handler(event, context):
    try:
        _ensure_user()
        _ensure_group()
        token = _token()
        sub = _sub(token)
        if MODE == "block":
            run_block(sub, token)
        else:
            run_capture(sub, token)
    except Exception:
        # A run that cannot reach its verdict is a failed run: report it, so
        # the failure alarm fires, and let the invocation fail as before. If
        # this report cannot be written either, the "silent" alarm of the
        # stack sees a canary that reports neither OK nor Failure.
        log.exception("%s canary could not complete its run", MODE)
        try:
            _metric("BlockCanaryFailure" if MODE == "block" else "CaptureCanaryFailure")
        except Exception:
            log.exception("%s canary could not report its failure", MODE)
        raise
