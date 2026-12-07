# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
The capability list the gateway serves when the metering module is on: one
rule, read by the three functions that need it.

With metering on the list does not live in the interceptor's environment. It
is the file packaged with the functions (config/model-capabilities.json) and,
where the scheduled model refresher is deployed, one row of the metering
table that the refresher writes:

    pk = CONFIG#MODEL_CAPS, sk = CURRENT
      caps        S     JSON {"chat_completions": [...], "responses": [...],
                        "messages": [...]}
      rev         N     1 on the first write, one more on each later write
      updated_at  N     epoch seconds of the write
      previous    S     JSON of the list this write replaced (on the first
                        write: the packaged file)
      hold        BOOL  set by an operator; the refresher writes nothing
                        while it is there with any value but false

THE RULE (served): the row's list is served when the switch is on (the
refresher is deployed: MODEL_CAPS_ROW=on) and the row holds a valid `caps`;
otherwise the packaged file. The interceptor's listing, the model refresher's
diff base and the pricing refresher's coverage join all take what they read
through `served`, so the three never disagree about one row
(metering/tests/test_served_caps.py). What each does when it could not read
the row is its own: the interceptor keeps the last list it read, the model
refresher stops, the coverage join uses the packaged file.

A valid `caps` is a JSON object whose three lanes are each a list of non-empty
strings, with at least one model in the chat lane. Anything else is not
served, and the refresher never writes it.

This file is copied beside each function's handler by the CDK stacks; it
imports nothing outside the standard library.
"""

import json

LANES = ("chat_completions", "responses", "messages")
ROW_PK = "CONFIG#MODEL_CAPS"
ROW_SK = "CURRENT"
ROW_KEY = {"pk": {"S": ROW_PK}, "sk": {"S": ROW_SK}}
SWITCH_ON = "on"

# What `row_state` answers.
ABSENT, NO_CAPS, MALFORMED, VALID = "absent", "no_caps", "malformed", "valid"


def normalize(caps):
    """The three lanes of a valid list, each sorted and without repeats; None
    when `caps` is not a valid list."""
    if not isinstance(caps, dict):
        return None
    out = {}
    for lane in LANES:
        models = caps.get(lane)
        if not isinstance(models, list):
            return None
        if any(not isinstance(m, str) or not m.strip() for m in models):
            return None
        out[lane] = sorted(set(models))
    if not out[LANES[0]]:
        return None
    return out


def row_caps(item):
    """The valid list a row holds (a DynamoDB item in the low-level attribute
    form), or None: no row, no `caps`, or a `caps` that is not valid."""
    if not isinstance(item, dict):
        return None
    attr = item.get("caps")
    if not isinstance(attr, dict) or not isinstance(attr.get("S"), str):
        return None
    try:
        return normalize(json.loads(attr["S"]))
    except (ValueError, RecursionError):  # not JSON, or nested too deep to parse
        return None


def row_state(item):
    """ABSENT (no row), NO_CAPS (a row without `caps`: an operator put the
    packaged list back), MALFORMED (a `caps` that is not valid) or VALID."""
    if not item:
        return ABSENT
    if "caps" not in item:
        return NO_CAPS
    return VALID if row_caps(item) is not None else MALFORMED


def held(item):
    """True when an operator holds the row: `hold` is there and is not false."""
    if not item or "hold" not in item:
        return False
    return item["hold"] != {"BOOL": False}


def bundled_lanes(bundled):
    """The packaged file reduced to the three lanes (it also carries a comment
    and the Region it was probed in)."""
    bundled = bundled if isinstance(bundled, dict) else {}
    return {lane: sorted(set(m for m in (bundled.get(lane) or []) if isinstance(m, str)))
            for lane in LANES}


def served(switch, item, bundled):
    """The rule. `switch` is the function's MODEL_CAPS_ROW value, `item` the
    row as read (None when absent or not read), `bundled` the packaged file.
    Returns (list, "row" | "bundled")."""
    if switch == SWITCH_ON:
        caps = row_caps(item)
        if caps is not None:
            return caps, "row"
    return bundled_lanes(bundled), "bundled"
