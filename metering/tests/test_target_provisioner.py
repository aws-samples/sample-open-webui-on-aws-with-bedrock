# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The gateway target provisioner against a stubbed control client (no AWS).

The stub keeps the gateway's targets and records every call, so a test reads
both what the handler answered and what it did to the gateway on the way.
"""

import importlib.util
import pathlib
import sys
import types

import pytest

HERE = pathlib.Path(__file__).resolve().parent
GW = "gw-abc123"
MANTLE = "bedrock-mantle"
STACK = "arn:aws:cloudformation:us-east-1:111111111111:stack/Gateway/0a1b2c3d"
LOGICAL = "MantleTarget"


def _load():
    spec = importlib.util.spec_from_file_location(
        "target_provisioner", HERE.parent.parent / "gateway" / "provisioner" / "index.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["target_provisioner"] = mod
    spec.loader.exec_module(mod)
    return mod


prov = _load()
# The description of the targets made for the resource the tests' events are for.
OURS = prov._mark(STACK, LOGICAL)


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class _Exceptions:
    ResourceNotFoundException = NotFound
    ConflictException = Conflict


class Control:
    """bedrock-agentcore-control, as far as the provisioner uses it.

    `settle` says what a target that is CREATING becomes, and after how many
    reads; a DELETING target is gone after `delete_reads` reads.

    `put` places a target as this resource made it (with its mark for a
    description); `description=None` places one made by hand, by another
    resource, or by the provisioner before it wrote the mark.
    """

    exceptions = _Exceptions

    def __init__(self, page_size=2):
        self.targets = {}  # (gateway, target id) -> target
        self.calls = []
        self.page_size = page_size
        self.settle = ("READY", 1)
        self.delete_reads = 1
        self.create_conflicts = False
        self.lose_create_answer = False
        self.delete_conflicts = False
        self.vanish_after_list = set()  # target ids deleted between a list and the get
        self._n = 0
        self.mutations = []  # the order targets were made and removed in

    # -- helpers for tests ------------------------------------------------
    def put(self, name, connector=MANTLE, status="READY", gateway=GW,
            providers=("GATEWAY_IAM_ROLE",), reasons=(), configuration=None,
            description=OURS):
        self._n += 1
        target_id = f"T{self._n:03d}"
        self.targets[(gateway, target_id)] = {
            "targetId": target_id, "name": name, "status": status, "reads": 0,
            "statusReasons": list(reasons),
            "targetConfiguration": configuration or {
                "inference": {"connector": {"source": {"connectorId": connector}}}},
        }
        if description is not None:
            self.targets[(gateway, target_id)]["description"] = description
        if providers is not None:
            self.targets[(gateway, target_id)]["credentialProviderConfigurations"] = [
                {"credentialProviderType": p} for p in providers]
        return target_id

    def names(self, gateway=GW):
        return sorted(t["name"] for (g, _), t in self.targets.items() if g == gateway)

    def called(self, op):
        return [c for c in self.calls if c[0] == op]

    # -- the API ----------------------------------------------------------
    def list_gateway_targets(self, gatewayIdentifier, nextToken=None, **kwargs):
        self.calls.append(("list", gatewayIdentifier, nextToken))
        assert not kwargs, kwargs
        items = [{"targetId": t["targetId"], "name": t["name"], "status": t["status"]}
                 for (g, _), t in sorted(self.targets.items()) if g == gatewayIdentifier]
        start = int(nextToken or 0)
        page = {"items": items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            page["nextToken"] = str(start + self.page_size)
        return page

    def get_gateway_target(self, gatewayIdentifier, targetId):
        self.calls.append(("get", gatewayIdentifier, targetId))
        if targetId in self.vanish_after_list:
            self.targets.pop((gatewayIdentifier, targetId), None)
        target = self.targets.get((gatewayIdentifier, targetId))
        if target is None:
            raise NotFound(targetId)
        target["reads"] += 1
        in_progress = ("CREATING", "UPDATING", "SYNCHRONIZING")
        if target["status"] in in_progress and target["reads"] > self.settle[1]:
            target["status"] = self.settle[0]
            if self.settle[0] != "READY":
                target["statusReasons"] = ["the connector refused"]
        if target["status"] == "DELETING" and target["reads"] > self.delete_reads:
            del self.targets[(gatewayIdentifier, targetId)]
            self.mutations.append(("gone", targetId))
            raise NotFound(targetId)
        return {k: v for k, v in target.items() if k != "reads"}

    def create_gateway_target(self, gatewayIdentifier, name, description, targetConfiguration,
                              credentialProviderConfigurations):
        assert 1 <= len(description) <= 200
        self.calls.append(("create", gatewayIdentifier, name))
        connector = targetConfiguration["inference"]["connector"]["source"]["connectorId"]
        providers = [c["credentialProviderType"] for c in credentialProviderConfigurations]
        if self.create_conflicts:
            # Another writer took the name after the provisioner's list.
            self.put(name, connector=connector, status="CREATING", gateway=gatewayIdentifier,
                     description=description)
            raise Conflict(name)
        if name in self.names(gatewayIdentifier):
            raise Conflict(name)
        target_id = self.put(name, connector=connector, status="CREATING",
                             gateway=gatewayIdentifier, providers=providers,
                             description=description)
        self.mutations.append(("created", target_id))
        if self.lose_create_answer:
            raise TimeoutError("the answer was lost")
        return {"targetId": target_id, "status": "CREATING"}

    def delete_gateway_target(self, gatewayIdentifier, targetId):
        self.calls.append(("delete", gatewayIdentifier, targetId))
        target = self.targets.get((gatewayIdentifier, targetId))
        if target is None:
            raise NotFound(targetId)
        if self.delete_conflicts:
            raise Conflict(targetId)
        target["status"], target["reads"] = "DELETING", 0
        self.mutations.append(("delete", targetId))
        return {"targetId": targetId, "status": "DELETING"}


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Context:
    def __init__(self, seconds=360):
        self.seconds = seconds

    def get_remaining_time_in_millis(self):
        return self.seconds * 1000


@pytest.fixture
def control(monkeypatch):
    fake = Control()
    monkeypatch.setattr(prov, "control", fake)
    return fake


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(prov.time, "monotonic", fake.monotonic)
    monkeypatch.setattr(prov.time, "sleep", fake.sleep)
    return fake


def _props(name="bedrock", connector=MANTLE, gateway=GW, **extra):
    return {"ServiceToken": "arn:aws:lambda:us-east-1:111111111111:function:framework",
            "GatewayIdentifier": gateway, "TargetName": name, "ConnectorId": connector, **extra}


def _event(request_type, props=None, old=None, physical_id=None, logical=LOGICAL, stack=STACK):
    event = {"RequestType": request_type, "ResourceProperties": props or _props(),
             "StackId": stack, "LogicalResourceId": logical}
    if old is not None:
        event["OldResourceProperties"] = old
    if physical_id is not None:
        event["PhysicalResourceId"] = physical_id
    return event


# ── Create ──────────────────────────────────────────────────────────────────

def test_create_makes_the_target_and_answers_when_it_is_ready(control, clock):
    control.settle = ("READY", 2)

    result = prov.handler(_event("Create"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/T001",
                      "Data": {"TargetId": "T001", "TargetName": "bedrock"}}
    target = control.targets[(GW, "T001")]
    assert target["status"] == "READY"
    assert target["targetConfiguration"] == {
        "inference": {"connector": {"source": {"connectorId": MANTLE}}}}
    assert target["credentialProviderConfigurations"] == [
        {"credentialProviderType": "GATEWAY_IAM_ROLE"}]
    assert clock.slept == [prov.POLL_SECONDS] * 2


def test_create_applies_the_defaults_for_name_and_connector(control, clock):
    result = prov.handler(
        _event("Create", props={"GatewayIdentifier": GW}), Context())

    assert result["Data"] == {"TargetId": "T001", "TargetName": "bedrock"}
    connector = control.targets[(GW, "T001")]["targetConfiguration"]["inference"]["connector"]
    assert connector == {"source": {"connectorId": MANTLE}}


def test_create_without_a_gateway_fails_before_any_call(control, clock):
    with pytest.raises(KeyError):
        prov.handler(_event("Create", props={"TargetName": "bedrock"}), Context())
    assert control.calls == []


def test_create_after_a_lost_answer_adopts_the_target_it_made(control, clock):
    """The first attempt's create reached the service and its answer did not
    come back; the second attempt must end with one target, not two and not a
    name conflict."""
    control.lose_create_answer = True
    with pytest.raises(TimeoutError):
        prov.handler(_event("Create"), Context())
    control.lose_create_answer = False

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"
    assert control.names() == ["bedrock"]
    assert len(control.called("create")) == 1
    assert control.targets[(GW, "T001")]["status"] == "READY"


def test_create_adopts_a_ready_target_without_waiting(control, clock):
    control.put("other")
    control.put("another")
    wanted = control.put("bedrock")  # on the second page of the list

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{wanted}"
    assert control.called("create") == []
    assert [c[2] for c in control.called("list")] == [None, "2"]
    assert clock.slept == []


def test_create_writes_this_resource_s_mark_on_the_target(control, clock):
    prov.handler(_event("Create"), Context())
    prov.handler(_event("Create", props=_props(name="second"), logical="Other"), Context())
    prov.handler(_event("Create", props=_props(name="third"), stack=STACK + "x"), Context())

    marks = [control.targets[(GW, t)]["description"] for t in ("T001", "T002", "T003")]
    assert marks[0] == OURS and len(set(marks)) == 3
    # Nothing of the stack id (the account is in it) is readable in the mark.
    assert "111111111111" not in marks[0] and "Gateway" not in marks[0]


def test_a_resource_under_a_new_logical_id_does_not_take_the_target_over(control, clock):
    """The resource moves to another logical id: CloudFormation sends Create
    for the new one first and Delete for the old one in cleanup. Were the
    Create to adopt the serving target, that Delete would remove it and the
    stack would end complete with no target."""
    first = prov.handler(_event("Create"), Context())

    with pytest.raises(RuntimeError, match="did not make") as raised:
        prov.handler(_event("Create", logical="MantleTargetMoved"), Context())

    assert "(T001: connector 'bedrock-mantle'" in str(raised.value)
    assert len(control.called("create")) == 1 and control.called("delete") == []
    # The update rolls back; the old resource still holds its target.
    result = prov.handler(
        _event("Update", props=_props(Revision="2"), old=_props(),
               physical_id=first["PhysicalResourceId"]), Context())
    assert result["PhysicalResourceId"] == first["PhysicalResourceId"]
    assert control.names() == ["bedrock"]
    assert control.targets[(GW, "T001")]["status"] == "READY"


def test_the_same_resource_in_another_stack_does_not_take_the_target_over(control, clock):
    prov.handler(_event("Create"), Context())

    with pytest.raises(RuntimeError, match="did not make"):
        prov.handler(_event("Create", stack=STACK + "-2"), Context())

    assert control.names() == ["bedrock"] and control.called("delete") == []


@pytest.mark.parametrize("status", ["READY", "FAILED", "CREATING", "UPDATE_UNSUCCESSFUL"])
def test_create_leaves_a_target_of_that_name_it_did_not_make(control, clock, status):
    """Made by hand, by another resource, or before the mark was written:
    the same name and configuration do not make it this resource's."""
    control.put("bedrock", status=status, description=None)

    with pytest.raises(RuntimeError, match="did not make"):
        prov.handler(_event("Create"), Context())

    assert control.called("create") == [] and control.called("delete") == []
    assert control.targets[(GW, "T001")]["status"] == status


def test_create_leaves_a_target_with_another_description(control, clock):
    control.put("bedrock", description="the team's inference target")

    with pytest.raises(RuntimeError, match="did not make"):
        prov.handler(_event("Create"), Context())

    assert control.called("create") == [] and control.called("delete") == []


FOREIGN = {
    "another connector": {"connector": "some-other-connector"},
    "another credential provider": {"providers": ("OAUTH",)},
    "a second credential provider": {"providers": ("GATEWAY_IAM_ROLE", "OAUTH")},
    "no credential provider": {"providers": ()},
    "no credential list at all": {"providers": None},
    "an MCP target": {"configuration": {"mcp": {"lambda": {"lambdaArn": "arn"}}}},
    "an inference target with a provider, not a connector": {
        "configuration": {"inference": {"provider": {"endpoint": "https://example.com"}}}},
    "an inference target with an empty connector": {
        "configuration": {"inference": {"connector": {}}}},
    "no configuration at all": {"configuration": {"http": None}},
}


@pytest.mark.parametrize("what", sorted(FOREIGN))
def test_create_leaves_a_target_of_that_name_that_holds_something_else(control, clock, what):
    control.put("bedrock", description=None, **FOREIGN[what])

    with pytest.raises(RuntimeError, match="did not make") as raised:
        prov.handler(_event("Create"), Context())

    # The error names the target and what it holds, for the operator to compare.
    assert "(T001: connector " in str(raised.value)
    assert control.called("create") == [] and control.called("delete") == []
    assert control.targets[(GW, "T001")]["status"] == "READY"


@pytest.mark.parametrize("what", sorted(FOREIGN))
def test_its_own_target_that_holds_something_else_is_made_again(control, clock, what):
    """The mark says whose the target is; what it holds says whether it can
    stay. This role cannot change it in place."""
    stale = control.put("bedrock", **FOREIGN[what])

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.mutations == [("delete", stale), ("gone", stale), ("created", "T002")]
    assert prov._is_asked(control.get_gateway_target(GW, "T002"), MANTLE)


def test_create_makes_the_target_when_the_one_listed_is_gone_at_the_read(control, clock):
    gone = control.put("bedrock")
    control.vanish_after_list.add(gone)

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.names() == ["bedrock"]


@pytest.mark.parametrize("status", ["CREATING", "UPDATING", "SYNCHRONIZING"])
def test_create_waits_for_a_found_target_that_is_on_its_way(control, clock, status):
    found = control.put("bedrock", status=status)
    control.settle = ("READY", 3)

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{found}"
    assert control.called("create") == []
    assert clock.slept == [prov.POLL_SECONDS] * 2  # the find's own read is the first


def test_create_replaces_a_failed_target_of_that_name(control, clock):
    failed = control.put("bedrock", status="FAILED", reasons=["first try failed"])

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert (GW, failed) not in control.targets
    assert control.mutations == [("delete", failed), ("gone", failed), ("created", "T002")]


def test_create_waits_for_a_deleting_target_of_that_name_then_creates(control, clock):
    leaving = control.put("bedrock", status="DELETING")
    control.delete_reads = 3

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.called("delete") == []
    assert control.mutations == [("gone", leaving), ("created", "T002")]


def test_create_adopts_when_the_name_is_taken_between_list_and_create(control, clock):
    control.create_conflicts = True

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"
    assert control.names() == ["bedrock"]
    assert control.targets[(GW, "T001")]["status"] == "READY"


def _taken_by(control, **target):
    """The create finds the name taken by a target the list did not show."""
    def create(**kwargs):
        control.calls.append(("create", kwargs["gatewayIdentifier"], kwargs["name"]))
        if "bedrock" not in control.names():
            control.put("bedrock", **target)
        raise Conflict("bedrock")
    control.create_gateway_target = create


def test_create_conflict_with_a_foreign_target_names_it_and_leaves_it(control, clock):
    _taken_by(control, description=None)

    with pytest.raises(RuntimeError, match=r"\(T001: .*did not make"):
        prov.handler(_event("Create"), Context())

    assert control.called("delete") == []
    assert control.targets[(GW, "T001")]["status"] == "READY"


@pytest.mark.parametrize("status", ["UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL"])
def test_create_conflict_adopts_by_the_same_rules_as_a_target_found_first(control, clock, status):
    _taken_by(control, status=status)

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"
    assert control.called("delete") == []


def test_create_conflict_with_nothing_under_the_name_is_raised(control, clock):
    """A conflict that is not about the name (or a target already gone again)
    is the service's answer, passed on."""
    def create(**kwargs):
        raise Conflict("bedrock")
    control.create_gateway_target = create

    with pytest.raises(Conflict):
        prov.handler(_event("Create"), Context())


def test_create_conflict_with_a_failed_target_removes_it_and_is_raised(control, clock):
    """The failed target gives way as one found first does; this attempt does
    not create a second time, the next one finds the name free."""
    _taken_by(control, status="FAILED")

    with pytest.raises(Conflict):
        prov.handler(_event("Create"), Context())

    assert control.targets == {}
    assert len(control.called("create")) == 1


def test_create_fails_with_the_reason_and_removes_the_target_it_made_when_it_fails(control, clock):
    """Nothing was told of the failed target's id, so nothing else would
    remove it; the name is free for the next attempt."""
    control.settle = ("FAILED", 1)

    with pytest.raises(RuntimeError, match="T001 reached status FAILED, not READY: "
                                           "the connector refused"):
        prov.handler(_event("Create"), Context())

    assert control.targets == {}
    assert control.mutations == [("created", "T001"), ("delete", "T001"), ("gone", "T001")]


def test_create_reports_the_failed_create_when_its_target_cannot_be_removed(control, clock, capsys):
    control.settle = ("FAILED", 1)
    control.delete_conflicts = True

    with pytest.raises(RuntimeError, match="reached status FAILED"):
        prov.handler(_event("Create"), Context())

    assert "failed target T001 was not removed: Conflict" in capsys.readouterr().out


def test_create_says_so_when_a_failed_target_gives_no_reason(control, clock, capsys):
    failed = control.put("bedrock", status="FAILED")
    del control.targets[(GW, failed)]["statusReasons"]

    prov.handler(_event("Create"), Context())

    assert f"target {failed} is FAILED (no reason given); replacing it" in capsys.readouterr().out


def test_a_created_target_that_ends_in_another_status_is_an_error_and_is_left(control, clock):
    control.settle = ("UPDATE_UNSUCCESSFUL", 1)

    with pytest.raises(RuntimeError, match="reached status UPDATE_UNSUCCESSFUL, not READY"):
        prov.handler(_event("Create"), Context())

    assert control.called("delete") == []


def test_a_created_target_that_is_deleted_while_awaited_is_an_error(control, clock):
    real_get = control.get_gateway_target

    def get(gatewayIdentifier, targetId):
        if control.called("create"):
            control.targets.pop((gatewayIdentifier, targetId), None)
        return real_get(gatewayIdentifier=gatewayIdentifier, targetId=targetId)

    control.get_gateway_target = get
    with pytest.raises(RuntimeError, match="T001 was deleted while it was awaited"):
        prov.handler(_event("Create"), Context())


@pytest.mark.parametrize("status", ["UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL"])
def test_create_adopts_as_it_is_a_target_whose_later_change_failed(control, clock, status, capsys):
    """The target exists with the configuration asked for; a refresh of it
    that failed afterwards is not the provisioner's to undo by deleting it."""
    found = control.put("bedrock", status=status, reasons=["sync failed"])

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{found}"
    assert control.called("delete") == [] and control.called("create") == []
    assert f"adopted target {found} ({status}: sync failed)" in capsys.readouterr().out


def test_create_stops_waiting_before_the_invocation_ends(control, clock):
    """A target that never settles ends in an error the framework receives,
    not in the function's timeout."""
    control.settle = ("READY", 10_000)
    start = clock.now

    with pytest.raises(RuntimeError, match="still CREATING"):
        prov.handler(_event("Create"), Context(seconds=360))

    assert clock.now - start <= 360 - prov.RESERVE_SECONDS
    assert clock.now - start > 360 - prov.RESERVE_SECONDS - 2 * prov.POLL_SECONDS


def test_the_wait_has_a_bound_without_a_context(control, clock):
    control.settle = ("READY", 10_000)
    start = clock.now

    with pytest.raises(RuntimeError, match="T001 is still CREATING"):
        prov.handler(_event("Create"), None)

    assert clock.now - start <= prov.DEFAULT_BUDGET_SECONDS
    assert clock.now - start > prov.DEFAULT_BUDGET_SECONDS - 2 * prov.POLL_SECONDS


def test_with_less_time_left_than_the_reserve_nothing_is_waited_for(control, clock):
    start = clock.now

    with pytest.raises(RuntimeError, match="still CREATING"):
        prov.handler(_event("Create"), Context(seconds=prov.RESERVE_SECONDS - 5))

    assert clock.now == start and clock.slept == []


# ── Update ──────────────────────────────────────────────────────────────────

def test_update_with_nothing_the_target_holds_changed_makes_no_call(control, clock):
    target = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(Revision="2"), old=_props(Revision="1"),
               physical_id=f"{GW}/{target}"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/{target}",
                      "Data": {"TargetId": target, "TargetName": "bedrock"}}
    assert control.calls == []


def test_update_treats_an_absent_property_as_its_default(control, clock):
    target = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(), old={"GatewayIdentifier": GW},
               physical_id=f"{GW}/{target}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{target}"
    assert control.calls == []


def test_update_to_a_new_name_creates_first_and_deletes_nothing(control, clock):
    """CloudFormation deletes the old target itself once it has the new
    physical id; until then the old one serves."""
    old = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(name="bedrock2"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/T002",
                      "Data": {"TargetId": "T002", "TargetName": "bedrock2"}}
    assert control.called("delete") == []
    assert control.targets[(GW, old)]["status"] == "READY"
    assert control.targets[(GW, "T002")]["status"] == "READY"

    # ... and the Delete CloudFormation then sends carries the old properties.
    prov.handler(_event("Delete", props=_props(), physical_id=f"{GW}/{old}"), Context())
    assert control.names() == ["bedrock2"]


def test_update_to_a_new_name_retried_adopts_the_new_target(control, clock):
    old = control.put("bedrock")
    event = _event("Update", props=_props(name="bedrock2"), old=_props(),
                   physical_id=f"{GW}/{old}")
    control.lose_create_answer = True
    with pytest.raises(TimeoutError):
        prov.handler(event, Context())
    control.lose_create_answer = False

    result = prov.handler(event, Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.names() == ["bedrock", "bedrock2"]
    assert len(control.called("create")) == 1


def test_update_to_a_new_name_that_fails_keeps_the_old_target(control, clock):
    old = control.put("bedrock")
    control.settle = ("FAILED", 1)

    with pytest.raises(RuntimeError, match="not READY"):
        prov.handler(
            _event("Update", props=_props(name="bedrock2"), old=_props(),
                   physical_id=f"{GW}/{old}"), Context())

    assert control.targets[(GW, old)]["status"] == "READY"
    # Only the failed new target was removed: no orphan is left under the new name.
    assert control.called("delete") == [("delete", GW, "T002")]
    assert control.names() == ["bedrock"]


def test_update_rolled_back_to_the_old_name_adopts_the_old_target(control, clock):
    """A rollback sends an Update with the properties swapped and the new
    physical id; the old target is still there and is taken again."""
    old = control.put("bedrock")
    new = control.put("bedrock2")

    result = prov.handler(
        _event("Update", props=_props(), old=_props(name="bedrock2"),
               physical_id=f"{GW}/{new}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{old}"
    assert control.called("create") == [] and control.called("delete") == []


def test_a_failed_rename_rolled_back_keeps_a_target_made_before_the_mark(control, clock):
    """The rename failed, so the physical id is still the old target. That
    target has no mark (it was made before the mark was written): it is this
    resource's by its id."""
    old = control.put("bedrock", description=None)

    result = prov.handler(
        _event("Update", props=_props(), old=_props(name="bedrock2"),
               physical_id=f"{GW}/{old}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{old}"
    assert control.called("create") == [] and control.called("delete") == []


def test_a_rename_rolled_back_takes_again_a_target_made_before_the_mark(control, clock):
    """The rename succeeded and something later in the stack update failed:
    the rollback has the new target in the physical id, and the old one, made
    before the mark was written, is under the old name."""
    old = control.put("bedrock", description=None)
    forward = prov.handler(
        _event("Update", props=_props(name="bedrock2"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())
    assert forward["PhysicalResourceId"] == f"{GW}/T002"

    result = prov.handler(
        _event("Update", props=_props(), old=_props(name="bedrock2"),
               physical_id=forward["PhysicalResourceId"]), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{old}"
    assert len(control.called("create")) == 1 and control.called("delete") == []
    # CloudFormation then deletes the new target; the old one serves.
    prov.handler(_event("Delete", physical_id=forward["PhysicalResourceId"]), Context())
    assert control.names() == ["bedrock"]
    assert control.targets[(GW, old)]["status"] == "READY"


@pytest.mark.parametrize("target", [
    {"description": "the team's inference target"},
    {"description": None, "connector": "some-other-connector"},
    {"description": None, "providers": ("OAUTH",)},
])
def test_an_update_leaves_an_unmarked_target_that_is_described_or_holds_something_else(
        control, clock, target):
    control.put("bedrock", **target)

    with pytest.raises(RuntimeError, match="did not make"):
        prov.handler(
            _event("Update", props=_props(), old=_props(name="bedrock2"),
                   physical_id=f"{GW}/T000"), Context())

    assert control.called("delete") == [] and control.called("create") == []


def test_the_target_in_the_physical_id_is_its_own_on_that_gateway_only(control, clock):
    there = control.put("bedrock", gateway="gw-new", description=None)

    with pytest.raises(RuntimeError, match="did not make"):
        prov.handler(
            _event("Update", props=_props(gateway="gw-new"), old=_props(),
                   physical_id=f"{GW}/{there}"), Context())

    assert control.called("delete") == [] and control.called("create") == []


def test_update_to_another_gateway_creates_there_and_the_delete_goes_to_the_old_one(control, clock):
    """The stub refuses nothing. The role in infra/lib/gateway-stack.ts covers
    one gateway, so in a deployment the Delete is refused once the gateway
    was replaced; what is held here is which gateway each call names."""
    old = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(gateway="gw-new"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())

    assert result["PhysicalResourceId"] == "gw-new/T002"
    assert control.called("delete") == []
    assert control.targets[(GW, old)]["status"] == "READY"

    # The Delete of the old physical id goes to the gateway in that id.
    prov.handler(_event("Delete", props=_props(), physical_id=f"{GW}/{old}"), Context())
    assert control.called("delete") == [("delete", GW, old)]
    assert control.names(GW) == [] and control.names("gw-new") == ["bedrock"]


def test_update_same_name_other_connector_replaces_a_target_made_before_the_mark(control, clock):
    old = control.put("bedrock", description=None)

    result = prov.handler(
        _event("Update", props=_props(connector="other-connector"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.mutations == [("delete", old), ("gone", old), ("created", "T002")]
    assert control.targets[(GW, "T002")]["description"] == OURS


def test_update_same_name_other_connector_deletes_then_creates(control, clock):
    """The case that is left: the name is taken until the old target is gone.
    The create starts only after the old target is gone."""
    old = control.put("bedrock")
    control.delete_reads = 2

    result = prov.handler(
        _event("Update", props=_props(connector="other-connector"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.mutations == [("delete", old), ("gone", old), ("created", "T002")]
    connector = control.targets[(GW, "T002")]["targetConfiguration"]["inference"]["connector"]
    assert connector == {"source": {"connectorId": "other-connector"}}


def test_update_same_name_other_connector_retried_after_the_delete(control, clock):
    old = control.put("bedrock")
    event = _event("Update", props=_props(connector="other-connector"), old=_props(),
                   physical_id=f"{GW}/{old}")
    control.lose_create_answer = True
    with pytest.raises(TimeoutError):
        prov.handler(event, Context())
    control.lose_create_answer = False

    result = prov.handler(event, Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.names() == ["bedrock"]
    assert len(control.called("create")) == 1


def test_update_same_name_other_connector_rolled_back_after_the_new_target_failed(control, clock):
    """The forward update deleted the old target and its new one failed. The
    rollback is the same case with the connectors swapped and must end with a
    serving target, whatever the first attempt left under the name."""
    old = control.put("bedrock")
    control.settle = ("FAILED", 1)
    with pytest.raises(RuntimeError, match="not READY"):
        prov.handler(
            _event("Update", props=_props(connector="other-connector"), old=_props(),
                   physical_id=f"{GW}/{old}"), Context())
    control.settle = ("READY", 1)

    result = prov.handler(
        _event("Update", props=_props(), old=_props(connector="other-connector"),
               physical_id=f"{GW}/{old}"), Context())

    assert control.names() == ["bedrock"]
    target_id = result["PhysicalResourceId"].split("/")[1]
    assert control.targets[(GW, target_id)]["status"] == "READY"
    connector = control.targets[(GW, target_id)]["targetConfiguration"]["inference"]["connector"]
    assert connector == {"source": {"connectorId": MANTLE}}


def test_update_same_name_other_connector_rolled_back_over_a_remnant_of_the_new_target(control, clock):
    """The forward attempt ended before its new target settled; the rollback
    finds that target, with the connector being rolled back from, under the name."""
    remnant = control.put("bedrock", connector="other-connector")

    result = prov.handler(
        _event("Update", props=_props(), old=_props(connector="other-connector"),
               physical_id=f"{GW}/T000"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.mutations == [("delete", remnant), ("gone", remnant), ("created", "T002")]


def test_update_same_name_other_connector_leaves_a_target_it_did_not_make(control, clock):
    """Neither the mark nor the physical id says the target under the name is
    this resource's, and it does not hold what is asked."""
    for connector in (MANTLE, "a-third-connector"):
        control.targets.clear()
        control.put("bedrock", connector=connector, description=None)

        with pytest.raises(RuntimeError, match="did not make"):
            prov.handler(
                _event("Update", props=_props(connector="other-connector"), old=_props(),
                       physical_id=f"{GW}/T000"), Context())

    assert control.called("delete") == [] and control.called("create") == []


def test_update_same_name_other_connector_fails_when_the_old_target_cannot_be_deleted(control, clock):
    """A target in the middle of another change (the refresher's update) is
    refused by the service; nothing is created over it."""
    old = control.put("bedrock")
    control.delete_conflicts = True

    with pytest.raises(Conflict):
        prov.handler(
            _event("Update", props=_props(connector="other-connector"), old=_props(),
                   physical_id=f"{GW}/{old}"), Context())

    assert control.called("create") == []
    assert control.targets[(GW, old)]["status"] == "READY"


def test_update_to_a_new_name_leaves_a_target_it_did_not_make_under_that_name(control, clock):
    old = control.put("bedrock")
    control.put("bedrock2", description=None)

    with pytest.raises(RuntimeError, match="did not make"):
        prov.handler(
            _event("Update", props=_props(name="bedrock2", connector="other-connector"),
                   old=_props(), physical_id=f"{GW}/{old}"), Context())

    assert control.called("delete") == []


def test_update_to_a_new_name_replaces_its_own_remnant_under_that_name(control, clock):
    """An earlier rename to that name ended before its target settled and was
    rolled back; the target it left has the mark and another connector."""
    old = control.put("bedrock")
    remnant = control.put("bedrock2")

    result = prov.handler(
        _event("Update", props=_props(name="bedrock2", connector="other-connector"),
               old=_props(), physical_id=f"{GW}/{old}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T003"
    assert control.mutations == [("delete", remnant), ("gone", remnant), ("created", "T003")]
    assert control.targets[(GW, old)]["status"] == "READY"


def test_update_with_no_usable_physical_id_ensures_the_target(control, clock):
    result = prov.handler(
        _event("Update", props=_props(), old=_props(), physical_id="not-ours"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"


# ── The hand-over to CloudFormation's own type ──────────────────────────────
# The properties the stack gives the resource for the hand-over
# (infra/lib/gateway-stack.ts): the name as before, a connector id that is not
# the earlier one, and `HandOver`.

HANDED_OVER = "handed-over"


def _hand_over(**extra):
    return _props(connector=HANDED_OVER, HandOver="InferenceTarget", **extra)


def test_hand_over_update_deletes_its_target_and_keeps_the_physical_id(control, clock):
    target = control.put("bedrock")
    control.delete_reads = 2

    result = prov.handler(
        _event("Update", props=_hand_over(), old=_props(), physical_id=f"{GW}/{target}"),
        Context())

    # The same physical id: CloudFormation sends no Delete for a replacement.
    assert result == {"PhysicalResourceId": f"{GW}/{target}"}
    assert control.targets == {}
    # Answered once the target is gone, so the name is free for the type.
    assert control.mutations == [("delete", target), ("gone", target)]
    assert clock.slept == [prov.POLL_SECONDS] * 2
    assert control.called("create") == [] and control.called("list") == []


def test_hand_over_update_deletes_a_target_made_before_the_mark(control, clock):
    target = control.put("bedrock", description=None)

    result = prov.handler(
        _event("Update", props=_hand_over(), old=_props(), physical_id=f"{GW}/{target}"),
        Context())

    assert result == {"PhysicalResourceId": f"{GW}/{target}"}
    assert control.targets == {}


def test_hand_over_update_repeated_finds_the_target_gone(control, clock):
    result = prov.handler(
        _event("Update", props=_hand_over(), old=_props(), physical_id=f"{GW}/T404"),
        Context())

    assert result == {"PhysicalResourceId": f"{GW}/T404"}
    assert control.calls == [("delete", GW, "T404")]


def test_hand_over_update_after_the_hand_over_makes_no_call(control, clock):
    """An Update of a resource that had `HandOver` already: its target was
    deleted by the Update that brought the property."""
    result = prov.handler(
        _event("Update", props=_hand_over(Other="changed"), old=_hand_over(),
               physical_id=f"{GW}/T404"),
        Context())

    assert result == {"PhysicalResourceId": f"{GW}/T404"}
    assert control.calls == []


def test_hand_over_update_after_the_gateway_was_replaced_makes_no_call(control, clock):
    """The function's role holds the targets of the stack's current gateway
    only: a call for the gateway in the physical id would be refused, and the
    update that replaces the gateway would fail."""
    result = prov.handler(
        _event("Update", props=_hand_over(gateway="gw-new"), old=_hand_over(),
               physical_id=f"{GW}/T404"),
        Context())

    assert result == {"PhysicalResourceId": f"{GW}/T404"}
    assert control.calls == []


def test_hand_over_update_touches_only_the_target_in_the_physical_id(control, clock):
    """The type's target has the name by then when an Update comes again, and
    another target may be on the gateway: neither is this resource's."""
    ours = control.put("web-search", description=None)
    theirs = control.put("bedrock", description="Inference target of Gateway")

    prov.handler(
        _event("Update", props=_hand_over(), old=_props(), physical_id=f"{GW}/T404"), Context())

    assert sorted(t for _, t in control.targets) == [ours, theirs]
    assert control.called("list") == []


def test_hand_over_update_on_a_new_gateway_leaves_the_earlier_target(control, clock):
    """The gateway is replaced in the update that hands over. The role cannot
    reach the earlier gateway's target, and the name is free on the new one."""
    target = control.put("bedrock", gateway="gw-old")

    result = prov.handler(
        _event("Update", props=_hand_over(), old=_props(gateway="gw-old"),
               physical_id=f"gw-old/{target}"),
        Context())

    assert result == {"PhysicalResourceId": f"gw-old/{target}"}
    assert control.calls == []
    assert [t for _, t in control.targets] == [target]


def test_hand_over_update_fails_when_the_target_cannot_be_deleted(control, clock):
    target = control.put("bedrock")
    control.delete_conflicts = True

    with pytest.raises(Conflict):
        prov.handler(
            _event("Update", props=_hand_over(), old=_props(), physical_id=f"{GW}/{target}"),
            Context())
    assert control.names() == ["bedrock"]


def test_hand_over_update_that_does_not_finish_is_an_error(control, clock):
    target = control.put("bedrock")
    control.delete_reads = 10_000

    with pytest.raises(RuntimeError, match=f"{target} is still DELETING after its delete"):
        prov.handler(
            _event("Update", props=_hand_over(), old=_props(), physical_id=f"{GW}/{target}"),
            Context())


@pytest.mark.parametrize("physical_id", [None, "", f"{GW}/none"])
def test_hand_over_update_with_no_target_in_the_physical_id_makes_no_call(
        control, clock, physical_id):
    result = prov.handler(
        _event("Update", props=_hand_over(), old=_hand_over(), physical_id=physical_id),
        Context())

    assert result == {"PhysicalResourceId": physical_id or f"{GW}/none"}
    assert control.calls == []


def test_hand_over_create_makes_nothing(control, clock):
    control.put("bedrock", description="Inference target of Gateway")

    result = prov.handler(_event("Create", props=_hand_over()), Context())

    assert result == {"PhysicalResourceId": f"{GW}/none"}
    assert control.calls == []


def test_hand_over_without_a_gateway_fails_before_any_call(control, clock):
    with pytest.raises(KeyError):
        prov.handler(_event("Create", props={"HandOver": "InferenceTarget"}), Context())
    assert control.calls == []


def test_hand_over_delete_after_the_hand_over_finds_the_target_gone(control, clock):
    """The stack's deletion, or the removal of the resource in a later release:
    the physical id still names the target the hand-over deleted."""
    theirs = control.put("bedrock", description="Inference target of Gateway")

    result = prov.handler(
        _event("Delete", props=_hand_over(), physical_id=f"{GW}/T404"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/T404"}
    assert control.calls == [("delete", GW, "T404")]
    assert list(control.targets) == [(GW, theirs)]


def test_hand_over_delete_after_the_gateway_was_replaced_makes_no_call(control, clock):
    """The gateway was replaced after the hand-over: the physical id still
    names the earlier gateway, where this function's role is refused. The
    target was deleted at the hand-over."""
    result = prov.handler(
        _event("Delete", props=_hand_over(gateway="gw-new"), physical_id=f"{GW}/T404"),
        Context())

    assert result == {"PhysicalResourceId": f"{GW}/T404"}
    assert control.calls == []


def test_hand_over_delete_after_a_hand_over_on_a_new_gateway_makes_no_call(control, clock):
    """The gateway was replaced in the update that handed over: the earlier
    target was left on the earlier gateway, and is left there by the Delete."""
    target = control.put("bedrock", gateway="gw-old")

    result = prov.handler(
        _event("Delete", props=_hand_over(), physical_id=f"gw-old/{target}"), Context())

    assert result == {"PhysicalResourceId": f"gw-old/{target}"}
    assert control.calls == []
    assert [t for _, t in control.targets] == [target]


def test_delete_without_the_hand_over_still_addresses_the_gateway_of_the_physical_id(
        control, clock):
    """Only the hand-over leaves a physical id on another gateway with
    nothing to delete; a resource of an earlier release is deleted where it is."""
    target = control.put("bedrock", gateway="gw-old")

    prov.handler(_event("Delete", props=_props(), physical_id=f"gw-old/{target}"), Context())

    assert control.called("delete") == [("delete", "gw-old", target)]


def test_hand_over_rolled_back_by_the_code_without_it_makes_the_target_again(control, clock):
    """A stack update that fails after the hand-over is rolled back by the
    function code the stack had before: the path of this function for
    properties without `HandOver`, which that code has too. It makes the
    target again because the connector differs between the two sets of
    properties; with the same name and connector it would make no call."""
    result = prov.handler(
        _event("Update", props=_props(), old=_hand_over(), physical_id=f"{GW}/T404"),
        Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"
    assert control.targets[(GW, "T001")]["status"] == "READY"
    assert control.targets[(GW, "T001")]["description"] == OURS

    same = _props(HandOver="InferenceTarget")
    assert prov._held(same) == prov._held(_props())
    assert prov._held(_hand_over()) != prov._held(_props())


def test_hand_over_rolled_back_leaves_the_type_s_target_and_fails(control, clock):
    """When the type's target exists by the time of the rollback, the earlier
    code finds a target of the name that is not its own (it has a description
    that is not the mark) and fails: the target is left serving."""
    theirs = control.put("bedrock", description="Inference target of Gateway")

    with pytest.raises(RuntimeError, match="that this resource did not make"):
        prov.handler(
            _event("Update", props=_props(), old=_hand_over(), physical_id=f"{GW}/T404"),
            Context())
    assert control.targets[(GW, theirs)]["status"] == "READY"
    assert control.called("delete") == [] and control.called("create") == []


# ── Delete ──────────────────────────────────────────────────────────────────

def test_delete_removes_the_target_and_waits_until_it_is_gone(control, clock):
    target = control.put("bedrock")
    control.delete_reads = 2

    result = prov.handler(_event("Delete", physical_id=f"{GW}/{target}"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/{target}"}
    assert control.targets == {}
    assert clock.slept == [prov.POLL_SECONDS] * 2


def test_delete_of_a_target_that_is_gone_succeeds(control, clock):
    result = prov.handler(_event("Delete", physical_id=f"{GW}/T404"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/T404"}
    assert control.calls == [("delete", GW, "T404")]


def test_delete_needs_only_the_physical_id(control, clock):
    target = control.put("bedrock")

    result = prov.handler(
        {"RequestType": "Delete", "PhysicalResourceId": f"{GW}/{target}"}, Context())

    assert result == {"PhysicalResourceId": f"{GW}/{target}"}
    assert control.targets == {}


def test_delete_refused_by_the_service_is_an_error(control, clock):
    target = control.put("bedrock")
    control.delete_conflicts = True

    with pytest.raises(Conflict):
        prov.handler(_event("Delete", physical_id=f"{GW}/{target}"), Context())


def test_delete_leaves_other_targets_of_the_gateway(control, clock):
    ours = control.put("bedrock")
    control.put("web-search")

    prov.handler(_event("Delete", physical_id=f"{GW}/{ours}"), Context())

    assert control.names() == ["web-search"]


@pytest.mark.parametrize("physical_id", [None, "", "no-slash", f"{GW}/none"])
def test_delete_with_no_target_in_the_physical_id_makes_no_call(control, clock, physical_id):
    result = prov.handler(_event("Delete", physical_id=physical_id), Context())

    assert result == {"PhysicalResourceId": physical_id or f"{GW}/none"}
    assert control.calls == []


def test_delete_that_does_not_finish_is_an_error(control, clock):
    target = control.put("bedrock")
    control.delete_reads = 10_000

    with pytest.raises(RuntimeError, match=f"{target} is still DELETING after its delete"):
        prov.handler(_event("Delete", physical_id=f"{GW}/{target}"), Context())


def test_an_unknown_request_type_is_refused(control, clock):
    with pytest.raises(ValueError):
        prov.handler(_event("Replace"), Context())
    assert control.calls == []


# ── The refresher's update of the same target ───────────────────────────────

@pytest.fixture
def refresher(monkeypatch):
    monkeypatch.setenv("INTERCEPTOR_FUNCTION_NAME", "interceptor")
    monkeypatch.setenv("GATEWAY_ID", GW)
    # The probe (and its HTTP client) is not what is under test here.
    # Whatever the refresher imports from it is there, and is nothing.
    probe = types.ModuleType("probe_core")
    probe.__getattr__ = lambda name: None
    monkeypatch.setitem(sys.modules, "probe_core", probe)
    spec = importlib.util.spec_from_file_location(
        "model_refresher", HERE.parent.parent / "gateway" / "refresher" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Updates:
    def __init__(self, items):
        self.items, self.updates = items, []

    def list_gateway_targets(self, **kwargs):
        return {"items": self.items}

    def update_gateway_target(self, **kwargs):
        self.updates.append(kwargs)


@pytest.mark.parametrize("summary, sent", [
    ({"description": OURS}, {"description": OURS}),
    ({}, {}),  # a target made before the mark: no description is invented
    # the stack's own target (AWS::BedrockAgentCore::GatewayTarget)
    ({"description": "Inference target of Gateway"}, {"description": "Inference target of Gateway"}),
])
def test_the_refresher_s_update_sends_the_target_s_description_back(refresher, summary, sent):
    """The refresher sends the target's whole configuration again; the
    description must be in it as it was read: it is a property of the stack's
    target, and it was the mark of the target the provisioner made."""
    fake = _Updates([{"targetId": "T001", "name": "bedrock", **summary}])
    refresher._agc = fake

    assert refresher._resnapshot_connector() == "connector-resnapshotted"

    (update,) = fake.updates
    assert {k: v for k, v in update.items() if k == "description"} == sent
    assert update["targetId"] == "T001" and update["name"] == "bedrock"
