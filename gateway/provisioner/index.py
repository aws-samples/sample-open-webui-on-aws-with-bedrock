# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
CloudFormation custom resource: AgentCore Gateway inference *target*.

CloudFormation supports AWS::BedrockAgentCore::Gateway natively, but there is
no CFN resource type for inference targets yet. This Lambda is the onEvent
handler for a CDK `custom-resources.Provider`, so it follows the *framework*
contract: it RETURNS a result object ({"PhysicalResourceId", "Data"}) rather
than POSTing to a response URL. The provider framework relays that to
CloudFormation and polls isComplete if configured.

It creates/deletes the inference connector target on the gateway via the
bedrock-agentcore-control API, so the whole gateway lifecycle stays in CDK. The gateway's own execution role provides outbound auth (GATEWAY_IAM_ROLE),
so no credentials are configured on the target.

Properties:
  GatewayIdentifier  - the gateway id (from the CFN Gateway resource)
  TargetName         - inference target name (default "bedrock")
  ConnectorId        - built-in connector id (default "bedrock-mantle")

The physical id is "<gateway id>/<target id>".

Every target this function creates carries, as its description, a mark made
of the stack id and the logical id of the resource it is created for. The mark
is how a later invocation knows a target as this resource's own: a retry has
it, another resource (this one under a new logical id, another stack) does not.
Targets made before the mark was written have none. On an Update that stays on
the gateway, the target in the physical id is this resource's own as well, and
so is a target of the name with no description that holds what is asked (the
old target, when a rename is rolled back). A Create has neither.

Create looks for a target of that name on the gateway first:
  - its own, with the configuration asked for: adopted. That is the target an
    earlier attempt made before its answer was lost;
  - its own, FAILED or with another configuration: deleted and made again;
  - not its own, whatever it holds: the request fails and the target is left
    as it is. Taking it over would let the Delete of the resource that made it
    remove the target under this one.

Update:
  - nothing the target holds changed: no call, the same physical id;
  - another name: the new target is created and its id returned once it is
    READY; CloudFormation then sends Delete for the old physical id, and the
    old target serves until then;
  - the same name with another connector: the name is taken, so this
    resource's target of that name is deleted and the new one created. The
    gateway has no target while that runs. Changing a target in place takes
    UpdateGatewayTarget, which this function's role does not hold. A rollback
    of this case is the same case with the connectors swapped.

Delete addresses the gateway named in the physical id.
"""

import hashlib
import time

import boto3

control = boto3.client("bedrock-agentcore-control")

POLL_SECONDS = 5
# What is kept of the invocation's time for the answer to the framework.
RESERVE_SECONDS = 20
# Used when the context does not say how long is left.
DEFAULT_BUDGET_SECONDS = 330

# A target in one of these is no longer on its way to another status.
SETTLED = ("READY", "FAILED", "UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL")
# Statuses of a target that exists with its configuration. The last two are a
# later update or synchronization that failed (the refresher's, for one): the
# target is still the one asked for, and is adopted as it is.
ADOPTED = ("READY", "UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL")


def _deadline(context):
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    budget = remaining() / 1000 - RESERVE_SECONDS if remaining else DEFAULT_BUDGET_SECONDS
    return time.monotonic() + budget


def _configuration(connector_id):
    return {"inference": {"connector": {"source": {"connectorId": connector_id}}}}


def _held_by(target):
    """(connector id, credential provider types) of a target read with GetGatewayTarget."""
    inference = (target.get("targetConfiguration") or {}).get("inference") or {}
    source = (inference.get("connector") or {}).get("source") or {}
    providers = [c.get("credentialProviderType")
                 for c in target.get("credentialProviderConfigurations") or []]
    return source.get("connectorId"), providers


def _is_asked(target, connector_id):
    """Whether a target read with GetGatewayTarget is the one this resource asks for."""
    return _held_by(target) == (connector_id, ["GATEWAY_IAM_ROLE"])


def _mark(stack_id, logical_id):
    """The description of the targets made for one resource of one stack."""
    digest = hashlib.sha256(f"{stack_id}/{logical_id}".encode()).hexdigest()[:32]
    return f"CloudFormation custom resource {digest}"


def _reasons(target):
    return "; ".join(target.get("statusReasons") or []) or "no reason given"


def _find(gateway_id, target_name):
    """The target of that name on the gateway (GetGatewayTarget's answer), or None."""
    token = None
    while True:
        page = control.list_gateway_targets(
            gatewayIdentifier=gateway_id, **({"nextToken": token} if token else {}))
        for item in page.get("items", []):
            if item.get("name") == target_name:
                try:
                    return control.get_gateway_target(
                        gatewayIdentifier=gateway_id, targetId=item["targetId"])
                except control.exceptions.ResourceNotFoundException:
                    return None  # deleted between the two calls
        token = page.get("nextToken")
        if not token:
            return None


def _wait_settled(gateway_id, target_id, deadline):
    """The target once it is in a settled status; None when it is gone."""
    while True:
        try:
            target = control.get_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
        except control.exceptions.ResourceNotFoundException:
            return None
        if target["status"] in SETTLED:
            return target
        if time.monotonic() + POLL_SECONDS > deadline:
            raise RuntimeError(
                f"inference target {target_id} is still {target['status']}; "
                "this invocation has no time left to wait for it")
        time.sleep(POLL_SECONDS)


def _wait_gone(gateway_id, target_id, deadline):
    while True:
        try:
            status = control.get_gateway_target(
                gatewayIdentifier=gateway_id, targetId=target_id)["status"]
        except control.exceptions.ResourceNotFoundException:
            return
        if time.monotonic() + POLL_SECONDS > deadline:
            raise RuntimeError(
                f"inference target {target_id} is still {status} after its delete; "
                "this invocation has no time left to wait for it")
        time.sleep(POLL_SECONDS)


def _delete(gateway_id, target_id, deadline):
    try:
        control.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
    except control.exceptions.ResourceNotFoundException:
        return
    _wait_gone(gateway_id, target_id, deadline)


def _foreign(gateway_id, target_name, found):
    connector, providers = _held_by(found)
    return RuntimeError(
        f"gateway {gateway_id} already has a target named {target_name!r} "
        f"({found['targetId']}: connector {connector!r}, credential providers {providers}) "
        "that this resource did not make; it was left as it is")


def _ensure(gateway_id, target_name, connector_id, deadline, mark, own_id="", updating=False):
    """The id of this resource's target of that name and configuration:
    adopted or created.

    `mark` is the description of the targets made for this resource and
    `own_id` the target in its physical id on this gateway, if any;
    `updating` says the request is an Update on that gateway.
    """
    target_id = _adopt(
            gateway_id, target_name, connector_id, deadline, mark, own_id, updating)
    if target_id:
        return target_id
    try:
        target_id = control.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name=target_name,
            description=mark,
            targetConfiguration=_configuration(connector_id),
            credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
        )["targetId"]
    except control.exceptions.ConflictException:
        # The name was taken between the list and the create: the target that
        # has it now is read by the same rules as one found at first.
        target_id = _adopt(
            gateway_id, target_name, connector_id, deadline, mark, own_id, updating)
        if target_id:
            return target_id
        raise

    settled = _wait_settled(gateway_id, target_id, deadline)
    if settled and settled["status"] == "READY":
        return target_id
    if not settled:
        raise RuntimeError(f"inference target {target_id} was deleted while it was awaited")
    error = RuntimeError(
        f"inference target {target_id} reached status {settled['status']}, not READY: "
        f"{_reasons(settled)}")
    if settled["status"] == "FAILED":
        # Nothing was told of this target's id, so nothing else would remove it.
        try:
            _delete(gateway_id, target_id, deadline)
        except Exception as exc:  # the failure to report is the create's
            print(f"failed target {target_id} was not removed: {type(exc).__name__}")
    raise error


def _adopt(gateway_id, target_name, connector_id, deadline, mark, own_id, updating):
    """The id of the target of that name when it is this resource's, is the
    one asked for and exists to stay; None when the name is free, or was made
    free here. Raises for a target that is not this resource's."""
    found = _find(gateway_id, target_name)
    if not found:
        return None
    target_id = found["targetId"]
    # On an Update on the same gateway the resource exists already, and a target of the name with
    # no description and what is asked is the one it had before the mark was
    # written: a rename rolled back finds it so, with the new target in the
    # physical id. On a Create nothing of the kind can be this resource's.
    unmarked = updating and not found.get("description") and _is_asked(found, connector_id)
    if found.get("description") != mark and target_id != own_id and not unmarked:
        raise _foreign(gateway_id, target_name, found)
    if not _is_asked(found, connector_id):
        # This resource's target with what it held before: the name is taken
        # until it is gone, and this role cannot update one in place.
        print(f"replacing target {target_id} named {target_name!r} "
              f"(connector {_held_by(found)[0]!r}): delete, then create")
        _delete(gateway_id, target_id, deadline)
        return None
    print(f"found target {target_id} named {target_name!r} ({found['status']})")
    settled = _wait_settled(gateway_id, target_id, deadline)
    if not settled:
        return None  # it was being deleted and is gone
    if settled["status"] in ADOPTED:
        print(f"adopted target {target_id} ({settled['status']}: {_reasons(settled)})"
              if settled["status"] != "READY" else f"adopted target {target_id}")
        return target_id
    # A create that failed serves nothing and holds the name.
    print(f"target {target_id} is FAILED ({_reasons(settled)}); replacing it")
    _delete(gateway_id, target_id, deadline)
    return None


def _result(gateway_id, target_id, target_name):
    return {"PhysicalResourceId": f"{gateway_id}/{target_id}",
            "Data": {"TargetId": target_id, "TargetName": target_name}}


def _held(props):
    """What of the properties the target itself holds, defaults applied."""
    props = props or {}
    return (props.get("GatewayIdentifier"), props.get("TargetName", "bedrock"),
            props.get("ConnectorId", "bedrock-mantle"))


def handler(event, context):
    """CDK custom-resources.Provider onEvent contract: return a dict; raise to fail."""
    request_type = event["RequestType"]
    gateway_id, target_name, connector_id = _held(event.get("ResourceProperties"))
    physical_id = event.get("PhysicalResourceId") or ""
    # The physical id says where the target is.
    old_gateway_id, _, old_target_id = physical_id.partition("/")
    if old_target_id == "none":  # the id a Delete with no physical id was answered with
        old_target_id = ""
    deadline = _deadline(context)

    if request_type == "Delete":
        if old_target_id:
            _delete(old_gateway_id, old_target_id, deadline)
        return {"PhysicalResourceId": physical_id or f"{gateway_id}/none"}

    if request_type not in ("Create", "Update"):
        raise ValueError(f"unexpected RequestType {request_type}")
    if not gateway_id:
        raise KeyError("GatewayIdentifier")

    if request_type == "Update":
        old = _held(event.get("OldResourceProperties"))
        if old_target_id and old == (gateway_id, target_name, connector_id):
            print(f"nothing of target {old_target_id} changed; no call")
            return _result(gateway_id, old_target_id, target_name)
    mark = _mark(event["StackId"], event["LogicalResourceId"])
    # What the physical id says of this resource holds on its gateway only.
    same_gateway = old_gateway_id == gateway_id
    own_id = old_target_id if same_gateway else ""
    return _result(
        gateway_id, _ensure(gateway_id, target_name, connector_id, deadline, mark, own_id,
                            request_type == "Update" and same_gateway),
        target_name)
