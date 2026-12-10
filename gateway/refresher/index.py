# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Scheduled model-capability refresher (opt-in).

Bedrock Mantle adds and moves models over time. This Lambda keeps the gateway's
model surface current WITHOUT a human in the loop, and does it safely:

  1. Probe the live Mantle catalog by invocation (gateway/refresher/probe_core),
     producing a fresh capability matrix (chat_completions / responses /
     messages), correctly path-aware and account-gate aware. A probe that
     ended in a timeout, a 429 or a 5xx decides nothing: that model keeps the
     state it has in the served list (in if it was in, out if it was out),
     and the run's report and notification name it.

  2. COLLAPSE GUARD — refuse to apply a matrix that catastrophically shrinks a
     currently-populated lane (a transient Mantle blip can 400 everything). A
     bad probe must never empty every user's model dropdown; instead we alert
     and leave the last-good list in place.

  3. Apply the settled lists where the served list lives (below).

  4. RE-SNAPSHOT THE CONNECTOR — the bedrock-mantle inference connector caches
     its model/path map at target-creation time and does NOT self-refresh, so a
     brand-new model (or one that moved paths) will list but fail to *route*
     until the target is refreshed. A no-op update_gateway_target (re-PUT of the
     identical config) forces a zero-downtime re-snapshot. Without this, new
     models appear in the dropdown but fail on selection. A target that is not
     found under CONNECTOR_TARGET_NAME is a failed re-snapshot, like a refused
     or failed call.

  5. Notify via SNS with a human-readable diff (+added / -removed per lane), or
     an alert if the guard tripped or the run failed. A run that changes
     nothing notifies only when it has undecided models to name, when an
     operator holds the list, or when its re-snapshot failed. A run publishes
     at most one notification: a failed re-snapshot is named in it, whatever
     else it reports, and the handler's return value carries
     `resnapshot_failed` (a run that raises, on a failed read or write of the
     row, has no return value: its notification names the failure). A run
     that does not reach the re-snapshot reports none: in the base sample,
     one the guard refuses or whose read or write of MODEL_CAPS raises.

Where the served list lives, and what a run does to it:

  Base sample (INTERCEPTOR_FUNCTION_NAME set). The models filter reads the
  MODEL_CAPS variable of its own environment and the gateway invokes it
  unqualified, so the run reads that variable, writes it back on a change and
  then re-snapshots the connector.

  Metering module (CAPS_TABLE set). The gateway invokes the metering
  interceptor through the alias `live`, which only a CodeDeploy canary
  deployment moves. The run never touches that function, a version of it or
  the alias. The served list is one row of the metering table
  (gateway/served_caps.py has the row and the one rule that says what is
  served: the row when it holds a valid list, otherwise the file packaged
  with the functions). The run:
    - re-snapshots the connector first, whatever the row says, so that a model
      routes before it lists;
    - reads the row. A read that fails for any reason other than "no such
      row" (the table not existing yet among them: the gateway stack deploys
      before the metering stack) ends the run with a notification and no
      write;
    - compares against the served list by that rule: the row's list, or the
      packaged file when the row is absent, has no `caps` or holds one that
      is not valid;
    - writes nothing while an operator holds the row (`hold`), and says so in
      a notification on every such run;
    - writes the row with one conditional PutItem: the row is as the run read
      it (the same `rev`, or still absent) and is not held. A refused
      condition writes nothing and notifies; the next run decides. The row
      keeps the list it replaced as `previous` (on the first write: the
      packaged file) and never receives a list the rule would not serve.

Idempotent: if the settled lists equal what's already live, it writes nothing
(beyond the connector re-snapshot, which is itself idempotent, and the
notification that names undecided models or a failed re-snapshot when there
are any). The exception
is a row whose `caps` is not valid and that nobody holds: the run replaces it.

Environment:
  INTERCEPTOR_FUNCTION_NAME  base sample: the models filter whose MODEL_CAPS
                             the run updates
  CAPS_TABLE                 metering module: the metering table that holds
                             the row. Exactly one of the two is set.
  GATEWAY_ID                 gateway id, for the connector re-snapshot (required)
  CONNECTOR_TARGET_NAME      connector target name to re-snapshot (default "bedrock")
  CONNECTOR_ID               connector id (default "bedrock-mantle")
  MANTLE_REGION              region to probe (default: the Lambda's region)
  SNS_TOPIC_ARN              topic for diff/alert notifications (optional)
  COLLAPSE_MIN_RATIO         guard: reject if a non-empty lane drops below this
                             fraction of its previous size (default 0.5)

Requires a vendored boto3 >= 1.43 (update_gateway_target with the "inference"
target shape) and requests — installed into this asset at deploy time
(see requirements.txt; gitignored). The gateway stack stages this directory
with gateway/served_caps.py and config/model-capabilities.json beside the
handler.
"""

import json
import os
import sys
import time

import boto3

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.join(_HERE, "..")):  # task root / repo tree
    if _p not in sys.path:
        sys.path.insert(0, _p)

import served_caps  # noqa: E402
from probe_core import CAPS_COMMENT, LANES, kept_text, probe_matrix, settle  # noqa: E402

REGION = os.environ.get("MANTLE_REGION") or os.environ.get("AWS_REGION", "us-east-1")
INTERCEPTOR = os.environ.get("INTERCEPTOR_FUNCTION_NAME", "").strip()
CAPS_TABLE = os.environ.get("CAPS_TABLE", "").strip()
if bool(INTERCEPTOR) == bool(CAPS_TABLE):
    raise RuntimeError("exactly one of INTERCEPTOR_FUNCTION_NAME and CAPS_TABLE must be set")
GATEWAY_ID = os.environ["GATEWAY_ID"]
CONNECTOR_TARGET_NAME = os.environ.get("CONNECTOR_TARGET_NAME", "bedrock")
CONNECTOR_ID = os.environ.get("CONNECTOR_ID", "bedrock-mantle")
SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN", "")
COLLAPSE_MIN_RATIO = float(os.environ.get("COLLAPSE_MIN_RATIO", "0.5"))

_lambda = boto3.client("lambda") if INTERCEPTOR else None
_ddb = boto3.client("dynamodb") if CAPS_TABLE else None
_agc = boto3.client("bedrock-agentcore-control")
_sns = boto3.client("sns") if SNS_TOPIC_ARN else None

ROW_NAME = f"{served_caps.ROW_PK} / {served_caps.ROW_SK}"


def _bundled_caps():
    """The capability file packaged beside the handler (staged by the gateway
    stack), or the repo's config/ when the module runs from the source tree."""
    for cand in (os.path.join(_HERE, "model-capabilities.json"),
                 os.path.join(_HERE, "..", "..", "config", "model-capabilities.json")):
        try:
            with open(cand) as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return {}


BUNDLED_CAPS = _bundled_caps()


def _log(msg):
    print(f"model-refresher: {msg}")


def _notify(subject, message):
    _log(f"{subject} :: {message}")
    if _sns:
        try:
            _sns.publish(TopicArn=SNS_TOPIC_ARN, Subject=subject[:100], Message=message)
        except Exception as e:  # noqa: BLE001 — notification must never crash the run
            _log(f"SNS publish failed: {e}")


def _current_caps():
    """Base sample: (the models filter's variables, the list it serves). The
    gateway invokes the function unqualified, so its configuration is what
    serves."""
    latest = _lambda.get_function_configuration(FunctionName=INTERCEPTOR)
    variables = latest["Environment"]["Variables"]
    return variables, json.loads(variables.get("MODEL_CAPS", "{}"))


def _diff(old, new):
    lines = []
    for lane in LANES:
        o, n = set(old.get(lane, [])), set(new.get(lane, []))
        added, removed = sorted(n - o), sorted(o - n)
        if added or removed:
            parts = []
            if added:
                parts.append("+" + ", +".join(added))
            if removed:
                parts.append("-" + ", -".join(removed))
            lines.append(f"[{lane}] {len(o)}->{len(n)}: " + "; ".join(parts))
    return "\n".join(lines)


def _collapse_tripped(old, new):
    """True if any currently-populated lane would drop below COLLAPSE_MIN_RATIO
    of its size — the signature of a transient probe failure, not a real change."""
    for lane in LANES:
        o, n = len(old.get(lane, [])), len(new.get(lane, []))
        if o > 0 and n < o * COLLAPSE_MIN_RATIO:
            return True, f"[{lane}] {o}->{n} (< {COLLAPSE_MIN_RATIO:.0%} of previous)"
    return False, ""


class TargetNotFound(RuntimeError):
    """No target of the gateway has the name CONNECTOR_TARGET_NAME."""


def _resnapshot_connector():
    """Force the bedrock-mantle connector to re-read its model/path map by
    re-PUTting its identical config. Zero-downtime; the target stays live.
    Raises when the call fails and when no target of the gateway has the
    name: either way nothing was re-snapshotted, and the caller reports it."""
    match, token, seen = None, None, set()
    while match is None:
        page = _agc.list_gateway_targets(
            gatewayIdentifier=GATEWAY_ID, maxResults=50, **({"nextToken": token} if token else {}))
        match = next((t for t in page.get("items", []) if t.get("name") == CONNECTOR_TARGET_NAME), None)
        token = page.get("nextToken")
        # A token given twice would list without end: it ends the listing.
        if not token or token in seen:
            break
        seen.add(token)
    if not match:
        raise TargetNotFound(
            f"connector target {CONNECTOR_TARGET_NAME!r} not found on gateway {GATEWAY_ID}")
    _agc.update_gateway_target(
        gatewayIdentifier=GATEWAY_ID,
        targetId=match["targetId"],
        name=CONNECTOR_TARGET_NAME,
        # The description is sent back as it was read; an update without it
        # could clear it. It is a property of the stack's target
        # (AWS::BedrockAgentCore::GatewayTarget), which CloudFormation would
        # report as drifted, and on a target the earlier custom resource made
        # it is how that resource knows the target as its own
        # (gateway/provisioner/index.py).
        **({"description": match["description"]} if match.get("description") else {}),
        targetConfiguration={"inference": {"connector": {"source": {"connectorId": CONNECTOR_ID}}}},
        credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
    )
    _log(f"connector target {CONNECTOR_TARGET_NAME!r} re-snapshotted")
    return "connector-resnapshotted"


def _try_resnapshot():
    """The re-snapshot's error, or None when the target was re-snapshotted."""
    try:
        _resnapshot_connector()
    except Exception as e:  # noqa: BLE001 — reported by the caller, never fatal
        _log(f"connector re-snapshot failed: {e}")
        return e
    return None


def _notify_resnapshot_failed_unchanged(error, unchanged, unknown_note):
    """The one notification of a run that changes nothing and whose
    re-snapshot failed. Most runs change nothing, so without it a re-snapshot
    that fails on every run would be seen by nobody."""
    _notify(
        "model-refresher: connector re-snapshot FAILED; the list is unchanged",
        f"Region {REGION}. {unchanged} The connector re-snapshot failed, so a "
        f"model that is new or that moved paths under the same id may list yet "
        f"404 on selection until the connector target is refreshed.\n\nError: "
        f"{error}\n\nWhat to check: that gateway {GATEWAY_ID} has a target named "
        f"{CONNECTOR_TARGET_NAME!r} (this function's CONNECTOR_TARGET_NAME; a "
        f"target that was renamed, or deleted and created under another name, "
        f"is not found), and that this function's role still allows "
        f"bedrock-agentcore:ListGatewayTargets and UpdateGatewayTarget on that "
        f"gateway and its targets. The next run tries again.{unknown_note}",
    )


def _unknown_note(kept):
    unknown = kept_text(kept)
    if unknown:
        _log("undecided probes, state kept: " + unknown.replace("\n", " | "))
    return ("\n\nNo answer from these probes (timeout, 429 or 5xx); each model keeps "
            f"the state it had:\n{unknown}" if unknown else "")


def handler(event, context):
    # 1. Probe the live catalog.
    try:
        fresh = probe_matrix(REGION, log=_log)
    except Exception as e:  # noqa: BLE001
        _notify("model-refresher: PROBE FAILED", f"Region {REGION}: {e}\nNo changes applied.")
        raise
    return _run_row(fresh) if CAPS_TABLE else _run_env(fresh)


def _run_env(fresh):
    """Base sample: the list is the models filter's MODEL_CAPS variable."""
    # 2. Compare to what's live. A model the probe could not decide (timeout,
    # 429, 5xx) stays as the served list has it, so it never shows in the diff.
    env_vars, current = _current_caps()
    fresh_caps, kept = settle(fresh, current)
    diff = _diff(current, fresh_caps)
    unknown_note = _unknown_note(kept)

    if not diff:
        # No listing change. Still re-snapshot the connector so any model that
        # changed paths under the same id routes correctly. A failure does
        # not fail the run; it is the run's one notification.
        resnapshot_error = _try_resnapshot()
        _log("no capability change; MODEL_CAPS unchanged")
        out = {"changed": False, "region": REGION, "unknown": kept,
               "caps": {k: len(v) for k, v in fresh_caps.items()}}
        if resnapshot_error is not None:
            _notify_resnapshot_failed_unchanged(resnapshot_error, "MODEL_CAPS unchanged.", unknown_note)
            out["resnapshot_failed"] = True
        elif unknown_note:
            _notify("model-refresher: no change; some probes got no answer",
                    f"Region {REGION}. MODEL_CAPS unchanged.{unknown_note}")
        return out

    # 3. Collapse guard.
    tripped, why = _collapse_tripped(current, fresh_caps)
    if tripped:
        _notify(
            "model-refresher: COLLAPSE GUARD TRIPPED — no changes applied",
            f"Region {REGION}. A lane shrank suspiciously (likely a transient Mantle "
            f"error), so the live list was left untouched.\n\nGuard hit: {why}\n\n"
            f"Proposed diff (NOT applied):\n{diff}{unknown_note}",
        )
        return {"changed": False, "guard_tripped": True, "reason": why, "unknown": kept}

    # 4. Apply the new MODEL_CAPS to the models filter.
    new_env = dict(env_vars)
    new_env["MODEL_CAPS"] = json.dumps(fresh_caps)
    _lambda.update_function_configuration(
        FunctionName=INTERCEPTOR, Environment={"Variables": new_env}
    )
    _log("MODEL_CAPS updated on the models filter")

    # 5. Re-snapshot the connector so newly-listed models actually route.
    resnapshot_error = _try_resnapshot()
    if resnapshot_error is not None:
        _notify(
            "model-refresher: connector re-snapshot FAILED",
            f"Region {REGION}. The connector re-snapshot failed — new models may "
            f"list yet 404 on selection until the connector target is refreshed."
            f"\n\nError: {resnapshot_error}\n\nDiff:\n{diff}{unknown_note}",
        )
        return {"changed": True, "resnapshot_failed": True, "diff": diff, "unknown": kept}
    _notify("model-refresher: model list updated", f"Region {REGION}.\n\n{diff}{unknown_note}")
    return {"changed": True, "region": REGION, "diff": diff, "unknown": kept,
            "caps": {k: len(v) for k, v in fresh_caps.items()}}


def _row_condition(item):
    """The condition of the row write: the row has the `rev` this run read
    (or is still absent) and nobody holds it. Returns (expression, names,
    values). An edit by hand that neither changes `rev` nor sets `hold` is not
    seen: docs/METERING.md tells the operator to set `hold` with it."""
    if not item:
        return "attribute_not_exists(pk)", None, None
    names = {"#h": "hold", "#r": "rev"}
    values = {":f": {"BOOL": False}}
    if "rev" in item:
        same = "#r = :r"
        values[":r"] = item["rev"]
    else:
        same = "attribute_not_exists(#r)"
    return f"{same} AND (attribute_not_exists(#h) OR #h = :f)", names, values


def _next_rev(item):
    try:
        return int((item or {})["rev"]["N"]) + 1
    except (KeyError, TypeError, ValueError):
        return 1


def _is_condition_refusal(e):
    return getattr(e, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _run_row(fresh):
    """Metering module: the list is a row of the metering table."""
    where = f"Table {CAPS_TABLE}, row {ROW_NAME}"

    # 2. Re-snapshot the connector. It does not depend on the row: it runs
    # when the row is held, unreadable or unchanged too, and before the write,
    # so that a model the write lists already routes.
    resnapshot_error = _try_resnapshot()
    # A re-snapshot that failed is named in the one notification this run
    # publishes, whichever it is, and in every return value. A run with
    # nothing else to publish (no change, every probe answered) publishes it
    # alone.
    resnapshot_note = (
        f"\n\nThe connector re-snapshot of this run FAILED — new models may list "
        f"yet 404 on selection until the connector target is refreshed. Error: "
        f"{resnapshot_error}" if resnapshot_error is not None else "")
    failed = {"resnapshot_failed": True} if resnapshot_error is not None else {}

    # 3. Read the row. Only "no such row" is an absent row: any failed read
    # ends the run, because a diff against a guess could overwrite a good list.
    try:
        item = _ddb.get_item(TableName=CAPS_TABLE, Key=served_caps.ROW_KEY, ConsistentRead=True).get("Item")
    except Exception as e:  # noqa: BLE001
        _notify(
            "model-refresher: LIST READ FAILED — nothing written",
            f"Region {REGION}. {where} could not be read, so this run compared and "
            f"wrote nothing; the list being served is unchanged. If the metering "
            f"stack is not deployed yet, the first run after it is writes the row."
            f"\n\nError: {e}{resnapshot_note}",
        )
        raise

    # 4. Compare to the served list, by the one rule.
    state = served_caps.row_state(item)
    current, source = served_caps.served(served_caps.SWITCH_ON, item, BUNDLED_CAPS)
    serving = "the row's list" if source == "row" else "the packaged file"
    fresh_caps, kept = settle(fresh, current)
    diff = _diff(current, fresh_caps)
    unknown_note = _unknown_note(kept)
    counts = {k: len(v) for k, v in fresh_caps.items()}

    # 5. An operator's hold: nothing is written, and every run says so.
    if served_caps.held(item):
        proposed = f"Proposed diff (NOT applied):\n{diff}" if diff else "This run proposes no change."
        _notify(
            "model-refresher: list HELD by an operator — nothing written",
            f"Region {REGION}. {where} has `hold` set; the interceptor serves "
            f"{serving}. To let the refresher write again, remove `hold` or delete "
            f"the row.\n\n{proposed}{unknown_note}{resnapshot_note}",
        )
        return {"changed": False, "held": True, "diff": diff, "unknown": kept, **failed}

    # A row that nobody holds and that the rule does not serve is replaced,
    # change or no change.
    repair = state == served_caps.MALFORMED
    if not diff and not repair:
        _log("no capability change; the row is unchanged")
        if resnapshot_error is not None:
            _notify_resnapshot_failed_unchanged(resnapshot_error, "The list is unchanged.", unknown_note)
        elif unknown_note:
            _notify("model-refresher: no change; some probes got no answer",
                    f"Region {REGION}. The list is unchanged.{unknown_note}")
        return {"changed": False, "region": REGION, "unknown": kept, "caps": counts, **failed}

    # 6. Collapse guard.
    tripped, why = _collapse_tripped(current, fresh_caps)
    if tripped:
        leftover = (
            f"\n\nIf the row is left from an earlier period (the refresher was "
            f"turned off and on again) and the probe is right, delete the row: "
            f"the packaged file is then served and the next run compares against it."
            if source == "row" else
            f"\n\nIf the probe is right (the packaged file was probed in another "
            f"Region or account, or a lane has lost models for good), the guard "
            f"refuses every run until the packaged file agrees: probe again with "
            f"scripts/probe-model-capabilities.py, commit "
            f"config/model-capabilities.json and deploy.")
        _notify(
            "model-refresher: COLLAPSE GUARD TRIPPED — no changes applied",
            f"Region {REGION}. A lane shrank suspiciously (likely a transient Mantle "
            f"error), so the live list ({serving}) was left untouched.\n\nGuard hit: {why}\n\n"
            f"Proposed diff (NOT applied):\n{diff}{leftover}{unknown_note}{resnapshot_note}",
        )
        return {"changed": False, "guard_tripped": True, "reason": why, "unknown": kept, **failed}

    # 7. Never write a list the rule would not serve.
    new_caps = served_caps.normalize(fresh_caps)
    if new_caps is None:
        _notify(
            "model-refresher: probe result is not a servable list — nothing written",
            f"Region {REGION}. The settled list has no chat model or is not three "
            f"lanes of model ids, so the row was left as it is and the interceptor "
            f"serves {serving}.\n\nProposed diff (NOT applied):\n{diff}{unknown_note}{resnapshot_note}",
        )
        return {"changed": False, "refused": True, "diff": diff, "unknown": kept, **failed}

    # 8. Write the row, on the condition that it is as this run read it.
    rev = _next_rev(item)
    condition, names, values = _row_condition(item)
    put = {
        "TableName": CAPS_TABLE,
        "Item": {
            **served_caps.ROW_KEY,
            "caps": {"S": json.dumps(new_caps)},
            "rev": {"N": str(rev)},
            "updated_at": {"N": str(int(time.time()))},
            "previous": {"S": json.dumps(current)},
        },
        "ConditionExpression": condition,
    }
    if names:
        put["ExpressionAttributeNames"] = names
        put["ExpressionAttributeValues"] = values
    try:
        _ddb.put_item(**put)
    except Exception as e:  # noqa: BLE001
        if _is_condition_refusal(e):
            _notify(
                "model-refresher: the list changed during the run — nothing written",
                f"Region {REGION}. {where} was written or held by someone else "
                f"between this run's read and its write, so the write was refused "
                f"and the row is as they left it. The next run compares again."
                f"\n\nProposed diff (NOT applied):\n{diff}{unknown_note}{resnapshot_note}",
            )
            return {"changed": False, "write_refused": True, "diff": diff, "unknown": kept, **failed}
        _notify(
            "model-refresher: LIST WRITE FAILED — nothing written",
            f"Region {REGION}. {where} could not be written; the interceptor still "
            f"serves {serving}. The next run tries again.\n\nError: {e}\n\n"
            f"Proposed diff (NOT applied):\n{diff}{unknown_note}{resnapshot_note}",
        )
        raise
    _log(f"row written at rev {rev}")
    shown = diff or "The row held no valid list and was replaced by the list served in its place."

    if resnapshot_error is not None:
        _notify(
            "model-refresher: connector re-snapshot FAILED",
            f"Region {REGION}. The connector re-snapshot failed — new models may "
            f"list yet 404 on selection until the connector target is refreshed."
            f"\n\nError: {resnapshot_error}\n\nDiff:\n{shown}{unknown_note}",
        )
        return {"changed": True, "resnapshot_failed": True, "rev": rev, "diff": diff, "unknown": kept}
    _notify("model-refresher: model list updated",
            f"Region {REGION}. {where}, rev {rev}.\n\n{shown}{unknown_note}")
    return {"changed": True, "region": REGION, "rev": rev, "diff": diff, "unknown": kept, "caps": counts}


# For the CLI-style comment when a fresh matrix is written elsewhere.
__all__ = ["handler", "CAPS_COMMENT"]
