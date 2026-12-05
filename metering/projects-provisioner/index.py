# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
CloudFormation custom resource: Bedrock (mantle) Projects per cost-center group.

Bedrock Projects are the mantle-native attribution primitive (design M2): the
gateway interceptor injects `OpenAI-Project` / `anthropic-workspace-id` per
request, and the projects' cost-allocation tags flow to Cost Explorer / CUR.
This provisioner creates one project per group in config/metering-groups.json
(passed as the Groups property) plus a catch-all, and returns the
group→project-id map the interceptor uses.

Projects cannot be deleted, only archived, and an archived project rejects
inference for good. So on Delete this resource archives only the projects it
names: the prefix plus each configured group, and the catch-all, as exact
names. A project of another deployment or one made by hand is left as it is,
whatever its name starts with. A Delete ends inside the function's time: each
call is given the smaller of 30 seconds and what is left before the function's
deadline, by the clock and not only as a socket timeout, and with too little
left no further call is made; what was not archived by then is named in the
log and stays active. On Update the project of a group that left the
configuration stays active and is named in the log: the previous interceptor
version may still send its id, and a rollback would need it.
CDK custom-resources Provider framework contract: return a dict.
"""

import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

log = logging.getLogger()
log.setLevel(logging.INFO)


def _urlopen_https(target, timeout: float):
    """urlopen restricted to https (Bandit B310 / Ruff S310).

    urlopen honors every scheme its installed openers support — `file:`, `ftp:`,
    and custom schemes included — so a URL that is ever influenced by
    configuration or another service could be turned into a local-file read.
    The region below arrives as a CloudFormation resource property, so the
    assembled endpoint's scheme is checked rather than assumed.
    """
    url = target.full_url if isinstance(target, urllib.request.Request) else str(target)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"refusing URL that is not https://<host>: {url[:80]}")
    return urllib.request.urlopen(target, timeout=timeout)  # nosec B310 — scheme allowlisted above


CALL_TIMEOUT_SECONDS = 30
# A Delete stops calling this long before the function's own timeout, so that
# what it left is logged and the answer reaches the provider framework.
DELETE_MARGIN_SECONDS = 10
# With less than this left a Delete makes no further call.
DELETE_MIN_CALL_SECONDS = 2


class _OutOfTime(Exception):
    """A Delete has too little of the function's time left for another call."""


def _call(
    method: str, path: str, region: str, payload: dict | None = None, timeout: float = CALL_TIMEOUT_SECONDS
) -> tuple[int, dict]:
    url = f"https://bedrock-mantle.{region}.api.aws{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = AWSRequest(method=method, url=url, data=data, headers={"Content-Type": "application/json"})
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    SigV4Auth(creds, "bedrock", region).add_auth(req)
    http_req = urllib.request.Request(url, data=data, headers=dict(req.headers), method=method)
    try:
        with _urlopen_https(http_req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _deadline_call(context):
    """The `_call` of a Delete: one that ends before the function's deadline.

    Before each call it reads what the function has left from `context`, less
    the margin. With less than the floor it raises _OutOfTime and calls
    nothing. Otherwise the call gets the smaller of the usual timeout and what
    is left, twice: as its socket timeout, and as the time this waits for it.
    The socket timeout alone is no bound: it restarts for each address a
    connection is tried on and for each read, and the name lookup has none. A
    call still running when the wait ends is abandoned and raises
    TimeoutError; whether the endpoint received it is not known.

    A `context` without the method (none at all, in a test) gives `_call`
    itself, with the usual timeout. One whose method fails makes every call
    fail, so nothing is called and the caller names what it left.
    """
    remaining_ms = getattr(context, "get_remaining_time_in_millis", None)
    if not callable(remaining_ms):
        return _call

    def call(method: str, path: str, region: str, payload: dict | None = None) -> tuple[int, dict]:
        remaining = remaining_ms() / 1000
        left = remaining - DELETE_MARGIN_SECONDS
        if left < DELETE_MIN_CALL_SECONDS:
            raise _OutOfTime(f"out of time ({remaining:.0f} s of the function's time left)")
        seconds = min(CALL_TIMEOUT_SECONDS, left)
        outcome: dict = {}

        def run() -> None:
            try:
                outcome["answer"] = _call(method, path, region, payload, timeout=seconds)
            except BaseException as e:  # noqa: BLE001 — handed to the waiting caller
                outcome["error"] = e

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(seconds)
        if worker.is_alive():
            raise TimeoutError(f"no answer in {seconds:.0f} s")
        if "error" in outcome:
            raise outcome["error"]
        return outcome["answer"]

    return call


MAX_LIST_PAGES = 50


def _own_names(groups: list[str], prefix: str) -> list[tuple[str, str]]:
    """(group, project name) for every project this resource names, catch-all last."""
    return [(g, f"{prefix}{'unassigned' if g == '*' else g}") for g in [*groups, "*"]]


def _list_projects(region: str, call=_call) -> list[dict]:
    """Every project of the account: the list is read to its last page, each with `call`."""
    projects: list[dict] = []
    after = None
    for _ in range(MAX_LIST_PAGES):
        query = f"?after={urllib.parse.quote(after, safe='')}" if after else ""
        status, body = call("GET", f"/v1/organization/projects{query}", region)
        if status != 200:
            raise RuntimeError(f"list projects failed: {status} {json.dumps(body)[:200]}")
        projects.extend(p for p in body.get("data") or [] if isinstance(p, dict))
        last = body.get("last_id")
        if not body.get("has_more") or not last or last == after:
            return projects
        after = last
    raise RuntimeError(f"list projects failed: more than {MAX_LIST_PAGES} pages")


def _ensure_projects(groups: list[str], prefix: str, region: str, tags: dict) -> dict:
    # An archived project keeps its name, so a name can be listed more than
    # once (a stack deleted and deployed again): only an active one is reused.
    active = {p.get("name"): p for p in _list_projects(region) if p.get("status") == "active"}
    mapping: dict[str, str] = {}
    for group, name in _own_names(groups, prefix):
        proj = active.get(name)
        if proj:
            mapping[group] = proj["id"]
            continue
        status, body = _call(
            "POST", "/v1/organization/projects", region,
            {"name": name, "tags": {**tags, "CostCenter": "unassigned" if group == "*" else group}},
        )
        if status != 200:
            raise RuntimeError(f"create project {name} failed: {status} {json.dumps(body)[:200]}")
        mapping[group] = body["id"]
        active[name] = body  # a group named like the catch-all shares its project
        log.info(f"created project {name} -> {body['id']}")
    return mapping


def _archive_own_projects(groups: list[str], prefix: str, region: str, call=_call) -> None:
    """Archive the active projects with this resource's exact names, each call made with `call`.

    What could not be listed or archived, for a failed call or for lack of
    time (`call` raised _OutOfTime), is logged by name and stays active.
    """
    names = {name for _, name in _own_names(groups, prefix)}
    try:
        projects = _list_projects(region, call)
    except Exception as e:  # noqa: BLE001 — teardown must end
        log.warning(f"delete: could not list projects, left active: {sorted(names)}: {e}")
        return
    own = [p for p in projects if p.get("name") in names and p.get("status") == "active"]
    for i, p in enumerate(own):
        name = p.get("name")
        try:
            status, body = call("POST", f"/v1/organization/projects/{p['id']}/archive", region)
        except _OutOfTime as e:
            left = [f"{q.get('name')} ({q.get('id')})" for q in own[i:]]
            log.warning(f"delete: {e}, not archived, left active: {left}")
            return
        except Exception as e:  # noqa: BLE001 — teardown must end
            log.warning(f"delete: archive of project {name} ({p.get('id')}) failed, left active: {e}")
            continue
        if status == 200:
            log.info(f"delete: archived project {name} ({p['id']})")
        else:
            log.warning(
                f"delete: archive of project {name} ({p['id']}) failed, left active: "
                f"{status} {json.dumps(body)[:200]}"
            )


def _log_left_projects(event: dict, groups: list[str], prefix: str, region: str) -> None:
    """Name the projects an Update no longer maps. They stay active."""
    old = event.get("OldResourceProperties") or {}
    old_prefix = old.get("NamePrefix", prefix)
    if old_prefix != prefix:
        return  # a new prefix is a new physical id: the old one gets its own Delete
    try:
        old_names = {name for _, name in _own_names(json.loads(old.get("Groups", "[]")), prefix)}
    except (TypeError, ValueError):
        return
    old_region = old.get("Region", region)
    if old_region != region:
        log.warning(
            f"update: the Region changed, projects {sorted(old_names)} in {old_region} are no "
            "longer mapped and stay active; this stack's delete will not archive them"
        )
        return
    kept = {name for _, name in _own_names(groups, prefix)}
    for name in sorted(old_names - kept):
        log.warning(
            f"update: group left the configuration, project {name} is no longer mapped "
            "and stays active; this stack's delete will not archive it"
        )


def handler(event, context):
    request_type = event["RequestType"]
    props = event.get("ResourceProperties", {}) or {}
    prefix = props.get("NamePrefix", "owui-metering-")
    region = props.get("Region")

    if request_type in ("Create", "Update"):
        groups = json.loads(props.get("Groups", "[]"))
        tags = {"App": props.get("AppTag", "open-webui-sample")}
        mapping = _ensure_projects(groups, prefix, region, tags)
        if request_type == "Update":
            try:
                _log_left_projects(event, groups, prefix, region)
            except Exception as e:  # noqa: BLE001 — a log line must not fail the update
                log.warning(f"update: could not compare with the previous configuration: {e}")
        return {
            "PhysicalResourceId": f"metering-projects-{prefix}",
            "Data": {"ProjectMapJson": json.dumps(mapping)},
        }

    if request_type == "Delete":
        old = event.get("PhysicalResourceId", "")
        try:
            _archive_own_projects(
                json.loads(props.get("Groups", "[]")), prefix, region, _deadline_call(context)
            )
        except Exception as e:  # noqa: BLE001 — a stack's delete must end
            log.warning(f"delete: projects named {prefix}… left active: {e}")
        return {"PhysicalResourceId": old or f"metering-projects-{prefix}"}

    raise ValueError(f"unexpected RequestType {request_type}")
