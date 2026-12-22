# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The function that sets the app client's secret (auth/app-client-secret), with no AWS.

A faked pool stands where `cognito_call` is, a faked secret where
`secrets_manager` is, and a faked token address and CloudFormation answer
address where `_open` is. What each test holds is what a deployment relies
on: which of the client's secrets is left, what the secret holds, and that
no value the client ever had, plain or in the form the token address is sent,
is in a log line or in the answer to CloudFormation. A fake that is used in a
way the real service refuses records it (`problems`), since the handler
catches what it raises.
"""

import base64
import importlib.util
import io
import json
import logging
import pathlib
import re
import sys
import urllib.error
import urllib.parse

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

HERE = pathlib.Path(__file__).resolve().parent
POOL = "us-east-1_EXAMPLE"
CLIENT = "exampleclientid"
SECRET_ARN = "arn:aws:secretsmanager:us-east-1:111111111111:secret:open-webui/app-client-secret-AbCdEf"
TOKEN_URL = "https://sign-in.example/oauth2/token"
REDIRECT_URI = "https://app.example/oauth/oidc/callback"
RESPONSE_URL = "https://cloudformation-custom-resource-response.example/answer?signature=abc"
GENERATED = "GeneratedByCognitoWhenTheClientWasMade0000000000000"


def _load():
    spec = importlib.util.spec_from_file_location(
        "app_client_secret", HERE.parent.parent / "auth" / "app-client-secret" / "index.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["app_client_secret"] = mod
    spec.loader.exec_module(mod)
    return mod


fn = _load()


problems = []


def must(condition, what):
    """A use of a fake that the real service refuses: recorded, since the handler catches the raise."""
    if not condition:
        problems.append(what)
        raise AssertionError(what)


class Pool:
    """An app client's secrets: at most two, the last never deleted."""

    def __init__(self):
        self.secrets = {}  # id -> (value, created)
        self.ever = set()  # every value the client had at any time
        self.clock = 1000.0
        self.calls = []
        self.refuse = {}  # action -> error type
        self.page = 60

    def add(self, value, tick=1):
        self.clock += tick
        secret_id = f"id-{len(self.ever)}-{len(self.calls)}"
        self.secrets[secret_id] = (value, self.clock)
        self.ever.add(value)
        return secret_id

    def call(self, action, payload):
        self.calls.append(action)
        must(payload["UserPoolId"] == POOL and payload["ClientId"] == CLIENT, "a call for another pool or client")
        if action in self.refuse:
            raise fn.Refused(f"{action} was refused: 400 {self.refuse[action]}")
        if action == "ListUserPoolClientSecrets":
            # Newest first, to hold the function to sorting by date itself;
            # with the values, as the service answers.
            listed = sorted(self.secrets.items(), key=lambda item: -item[1][1])
            start = int(payload.get("NextToken") or 0)
            answer = {"ClientSecrets": [
                {"ClientSecretId": i, "ClientSecretValue": v, "ClientSecretCreateDate": c}
                for i, (v, c) in listed[start:start + self.page]]}
            if start + self.page < len(listed):
                answer["NextToken"] = str(start + self.page)
            return answer
        if action == "AddUserPoolClientSecret":
            must(len(self.secrets) < 2, "a client takes two secrets at most")
            must(re.fullmatch(r"[\w+]{24,64}", payload["ClientSecret"]), "not a value Cognito takes")
            secret_id = self.add(payload["ClientSecret"])
            return {"ClientSecretDescriptor": {"ClientSecretId": secret_id,
                                                "ClientSecretValue": payload["ClientSecret"],
                                                "ClientSecretCreateDate": self.clock}}
        if action == "DeleteUserPoolClientSecret":
            must(len(self.secrets) > 1, "the last secret cannot be deleted")
            must(payload["ClientSecretId"] in self.secrets, "no such client secret")
            del self.secrets[payload["ClientSecretId"]]
            return {}
        raise AssertionError(action)

    def values(self):
        return {value for value, _ in self.secrets.values()}


class Secret:
    """The Secrets Manager secret: versions by id, one of them current. No read."""

    def __init__(self):
        self.versions = {}
        self.current = None
        self.refuse_put = False
        self.refuse_describe = False
        self.put_answer_lost = False

    def set_by_cloudformation(self, value):
        self.versions["cfn-version"] = value
        self.current = "cfn-version"

    def describe_secret(self, SecretId):
        must(SecretId == SECRET_ARN, "another secret described")
        if self.refuse_describe:
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "DescribeSecret")
        stages = {version: ["AWSCURRENT"] if version == self.current else ["AWSPREVIOUS"]
                  for version in self.versions}
        return {"ARN": SECRET_ARN, "VersionIdsToStages": stages}

    def put_secret_value(self, SecretId, ClientRequestToken, SecretString):
        must(SecretId == SECRET_ARN, "another secret written")
        if self.refuse_put:
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": f"no, {SecretString}"}},
                              "PutSecretValue")
        self.versions[ClientRequestToken] = SecretString
        self.current = ClientRequestToken
        if self.put_answer_lost:
            raise ReadTimeoutError(endpoint_url="https://secretsmanager.example/")

    def value(self):
        return self.versions.get(self.current)

    def get_secret_value(self, **_):
        raise AssertionError("the function never reads the secret")


class Web:
    """The token address, which knows the pool's secrets, and CloudFormation's answer address."""

    def __init__(self, pool):
        self.pool = pool
        self.answers = []
        self.token_requests = 0
        self.unknown_for = 0  # the first N questions are answered invalid_client
        self.down = False
        self.says = None  # (status, body) the token address answers whatever it is asked
        self.lost_answers = 0  # the first N answers to CloudFormation are not delivered

    def open(self, request, timeout):
        url = request.full_url
        must(timeout and timeout <= 10, "a request without a short timeout")
        if url == RESPONSE_URL:
            must(request.get_method() == "PUT", "the answer is not a PUT")
            if self.lost_answers:
                self.lost_answers -= 1
                raise urllib.error.URLError("unreachable")
            answer = json.loads(request.data)
            must(set(answer) == {"Status", "Reason", "PhysicalResourceId", "StackId", "RequestId", "LogicalResourceId"},
                 "the answer's fields")
            must((answer["StackId"], answer["RequestId"], answer["LogicalResourceId"]) == ("stack", "request", "Resource"),
                 "the answer names another request")
            self.answers.append(answer)
            return io.BytesIO(b"")
        must(url == TOKEN_URL and request.get_method() == "POST", f"a request to another address: {url}")
        self.token_requests += 1
        if self.down:
            raise urllib.error.URLError("unreachable")
        client, _, value = base64.b64decode(request.headers["Authorization"].split()[1]).decode().partition(":")
        form = urllib.parse.parse_qs(request.data.decode())
        must(client == CLIENT and form["grant_type"] == ["authorization_code"], "the token request's client or grant")
        must(form["redirect_uri"] == [REDIRECT_URI] and len(form["code"][0]) > 20,
             "the token request's code or redirect")
        if self.says:
            status, body = self.says
            if status == 200:
                answer = io.BytesIO(body)
                answer.status = 200
                return answer
            raise urllib.error.HTTPError(url, status, "", {}, io.BytesIO(body))
        known = value in self.pool.values() and self.token_requests > self.unknown_for
        body = json.dumps({"error": "invalid_grant" if known else "invalid_client"}).encode()
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body))


class Context:
    def get_remaining_time_in_millis(self):
        return 170_000


@pytest.fixture
def world(monkeypatch, caplog):
    pool, secret = Pool(), Secret()
    web = Web(pool)
    monkeypatch.setattr(fn, "cognito_call", pool.call)
    monkeypatch.setattr(fn, "secrets_manager", lambda: secret)
    monkeypatch.setattr(fn, "_open", web.open)
    monkeypatch.setattr(fn.time, "sleep", lambda seconds: None)
    for name, value in (("USER_POOL_ID", POOL), ("CLIENT_ID", CLIENT), ("SECRET_ARN", SECRET_ARN),
                        ("TOKEN_URL", TOKEN_URL), ("REDIRECT_URI", REDIRECT_URI)):
        monkeypatch.setenv(name, value)
    problems.clear()
    caplog.set_level(logging.DEBUG)
    return pool, secret, web


def event(action, kind="Create", serial="1", old=None, **extra):
    properties = {"ServiceToken": "arn:aws:lambda:us-east-1:111111111111:function:f", "Action": action,
                  "Serial": serial, "UserPoolId": POOL, "ClientId": CLIENT, "SecretArn": SECRET_ARN}
    properties.update(extra)
    made = {"RequestType": kind, "ResponseURL": RESPONSE_URL, "StackId": "stack", "RequestId": "request",
            "LogicalResourceId": "Resource", "ResourceProperties": properties}
    if kind != "Create":
        made["PhysicalResourceId"] = f"app-client-secret-{action}"
    if kind == "Update":
        made["OldResourceProperties"] = {**properties, **(old or {})}
    return made


def run(world, *args, **kwargs):
    _, _, web = world
    before = len(web.answers)
    fn.handler(event(*args, **kwargs), Context())
    assert problems == []
    assert len(web.answers) == before + 1, "CloudFormation is answered exactly once"
    return web.answers[-1]


def assert_no_value_leaves(world, caplog, *values):
    pool, secret, web = world
    told = caplog.text + json.dumps(web.answers)
    every = {*values, *pool.ever, *secret.versions.values()}
    assert len(every) >= 1
    for value in every:
        assert value not in told
        # The form it has in the token request, and on its own.
        assert base64.b64encode(f"{CLIENT}:{value}".encode()).decode() not in told
        assert base64.b64encode(value.encode()).decode()[:-4] not in told


def test_an_installation_before_this_function_gets_a_second_secret_and_keeps_the_first(world, caplog):
    pool, secret, web = world
    generated = pool.add(GENERATED)
    secret.set_by_cloudformation(GENERATED)

    answer = run(world, "rotate")

    assert answer["Status"] == "SUCCESS"
    assert "Data" not in answer and "NoEcho" not in answer
    assert answer["PhysicalResourceId"] == "app-client-secret-rotate"
    assert len(pool.secrets) == 2 and generated in pool.secrets
    new_value = secret.value()
    assert new_value != GENERATED and new_value in pool.values()
    assert len(new_value) == fn.VALUE_LENGTH and set(new_value) <= set(fn.ALPHABET)
    assert 24 <= fn.VALUE_LENGTH <= 64 and re.fullmatch(r"[A-Za-z0-9]+", fn.ALPHABET) and len(fn.ALPHABET) == 62
    assert_no_value_leaves(world, caplog, GENERATED, new_value)

    # The Compute stack's resource, once the service is steady.
    assert run(world, "retire")["Status"] == "SUCCESS"
    assert pool.values() == {new_value}
    assert generated not in pool.secrets
    assert secret.value() == new_value
    assert_no_value_leaves(world, caplog, GENERATED, new_value)


def test_a_new_installation_ends_with_one_secret_which_is_not_the_generated_one(world):
    pool, secret, _ = world
    pool.add(GENERATED)  # the secret resource has no value yet
    assert run(world, "rotate")["Status"] == "SUCCESS"
    assert run(world, "retire")["Status"] == "SUCCESS"
    assert pool.values() == {secret.value()} and secret.value() != GENERATED


def test_a_deployment_with_the_serial_it_had_changes_nothing(world):
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    held, calls = secret.value(), len(pool.calls)
    # Another property changed (the function's ARN, say); the serial did not.
    assert run(world, "rotate", kind="Update", old={"ServiceToken": "arn:other"})["Status"] == "SUCCESS"
    assert run(world, "retire", kind="Update")["Status"] == "SUCCESS"
    assert secret.value() == held and len(pool.calls) == calls


@pytest.mark.parametrize("name", ["UserPoolId", "ClientId", "SecretArn"])
def test_an_update_that_names_another_pool_client_or_secret_than_before_makes_a_new_value(world, name):
    # The client was replaced, say: the serial is what it was and the value is not this client's.
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    held = secret.value()
    assert run(world, "rotate", kind="Update", old={name: "what-it-was-before"})["Status"] == "SUCCESS"
    assert secret.value() != held and len(pool.secrets) == 2


def test_a_new_serial_makes_a_new_value_and_the_one_before_goes_after_the_service(world, caplog):
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    first = secret.value()

    assert run(world, "rotate", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    second = secret.value()
    assert second != first and pool.values() == {first, second}  # tasks on the first still sign in
    assert run(world, "retire", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    assert pool.values() == {second}
    assert_no_value_leaves(world, caplog, first, second)


def test_two_secrets_and_the_newer_is_held_nothing_is_added_or_deleted(world):
    # The Auth stack's run ended, the Compute stack's did not; or
    # CloudFormation rolls the Auth stack back and sends the old serial.
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate", serial="2")
    held, both = secret.value(), dict(pool.secrets)

    for serial, old in (("3", "2"), ("1", "2")):
        assert run(world, "rotate", kind="Update", serial=serial, old={"Serial": old})["Status"] == "SUCCESS"
        assert pool.secrets == both and secret.value() == held
    assert pool.calls[-2:] == ["ListUserPoolClientSecrets"] * 2

    assert run(world, "retire", kind="Update", serial="3", old={"Serial": "2"})["Status"] == "SUCCESS"
    assert pool.values() == {held}


def test_two_secrets_and_the_older_is_held_the_newer_is_deleted_and_the_run_goes_on(world, caplog):
    # A run added a secret and ended before it wrote it.
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    kept = secret.value()
    orphan = pool.add("AddedByARunThatDidNotFinish000000000000")

    assert run(world, "rotate", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    assert orphan not in pool.secrets and kept in pool.values()
    assert secret.value() not in (kept, GENERATED) and len(pool.secrets) == 2
    assert_no_value_leaves(world, caplog, GENERATED)


def test_two_secrets_made_in_the_same_instant_count_as_the_newer_held(world):
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    kept = secret.value()
    pool.add("AddedInTheSameInstantAsTheOneHeld0000000", tick=0)
    assert run(world, "rotate", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    assert secret.value() == kept and len(pool.secrets) == 2


@pytest.mark.parametrize("which", ["newer", "older", "neither"])
def test_two_secrets_and_a_value_the_function_did_not_write_nothing_is_deleted(world, caplog, which):
    # Someone added a second secret and wrote one of the two to the secret by
    # hand; or CloudFormation set the secret from the template before this
    # function existed. Which one the tasks use is not known here.
    pool, secret, _ = world
    values = [GENERATED, "WrittenByHandAndNotByTheFunction000000000"]
    for value in values:
        pool.add(value)
    if which != "neither":
        secret.set_by_cloudformation(values[which == "newer"])
    both = dict(pool.secrets)

    for action in ("rotate", "retire"):
        answer = run(world, action)
        assert answer["Status"] == "FAILED" and "none was deleted" in answer["Reason"]
        assert pool.secrets == both and secret.versions.get("cfn-version") == secret.value()
    assert "DeleteUserPoolClientSecret" not in pool.calls and "AddUserPoolClientSecret" not in pool.calls
    assert_no_value_leaves(world, caplog)


def test_the_way_out_of_two_unknown_secrets_is_one_deleted_by_hand_and_another_deploy(world):
    pool, secret, _ = world
    unused = pool.add(GENERATED)
    pool.add("WrittenByHandAndNotByTheFunction000000000")
    secret.set_by_cloudformation("WrittenByHandAndNotByTheFunction000000000")
    assert run(world, "rotate")["Status"] == "FAILED"

    del pool.secrets[unused]  # a person, with the command in the guide
    assert run(world, "rotate")["Status"] == "SUCCESS"
    # The tasks' value is still the client's until the service has new tasks.
    assert "WrittenByHandAndNotByTheFunction000000000" in pool.values()
    assert run(world, "retire")["Status"] == "SUCCESS"
    assert pool.values() == {secret.value()}


def test_a_rollback_and_a_second_run_of_the_same_request_change_nothing(world):
    # CloudFormation rolls the Auth stack back after the value was made (an
    # Update with the serial of before), and Lambda runs a request again when
    # the answer was not delivered.
    pool, secret, web = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    assert run(world, "rotate", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    held, both = secret.value(), dict(pool.secrets)

    web.down = True  # even with the token address away
    assert run(world, "rotate", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    assert run(world, "rotate", kind="Update", serial="1", old={"Serial": "2"})["Status"] == "SUCCESS"
    assert pool.secrets == both and secret.value() == held

    # The Compute stack rolled back after its resource ran: one secret, nothing to do.
    run(world, "retire", kind="Update", serial="2", old={"Serial": "1"})
    assert run(world, "retire", kind="Update", serial="1", old={"Serial": "2"})["Status"] == "SUCCESS"
    assert pool.values() == {held}


def test_the_token_address_answers_for_a_new_secret_after_a_moment(world):
    pool, secret, web = world
    pool.add(GENERATED)
    web.unknown_for = 3
    assert run(world, "rotate")["Status"] == "SUCCESS"
    assert web.token_requests == 4 and secret.value() in pool.values()


@pytest.mark.parametrize("fault", ["unknown", "down"])
def test_a_secret_the_token_address_does_not_accept_is_not_written_and_is_deleted_again(world, caplog, fault):
    pool, secret, web = world
    generated = pool.add(GENERATED)
    secret.set_by_cloudformation(GENERATED)
    web.unknown_for = 99
    web.down = fault == "down"

    answer = run(world, "rotate")

    assert answer["Status"] == "FAILED"
    assert "did not accept the new client secret" in answer["Reason"]
    assert web.token_requests == fn.VERIFY_TRIES
    assert list(pool.secrets) == [generated] and secret.value() == GENERATED
    assert len(pool.ever) == 2  # the value that was made and deleted again is checked too
    assert_no_value_leaves(world, caplog, GENERATED)


@pytest.mark.parametrize("status, body, seen", [
    (200, b'{"access_token": "x"}', "200 with no error"),
    (400, b'{"error": "invalid_grant, or so it says"}', "400 another answer"),
    (400, b'not json', "400 another answer"),
    (302, b'', "302 another answer"),
    (400, b'{"error": "invalid_client"}', "400 invalid_client"),
])
def test_only_invalid_grant_is_acceptance_and_no_other_answer_is_repeated(world, caplog, status, body, seen):
    pool, secret, web = world
    pool.add(GENERATED)
    web.says = (status, body)
    answer = run(world, "rotate")
    assert answer["Status"] == "FAILED"
    assert answer["Reason"] == f"the token address did not accept the new client secret: {seen}"
    assert "or so it says" not in caplog.text and "access_token" not in caplog.text
    assert pool.values() == {GENERATED} and secret.value() is None
    assert_no_value_leaves(world, caplog)


def test_the_questions_stop_when_the_functions_time_is_nearly_up(world, monkeypatch):
    pool, secret, web = world
    pool.add(GENERATED)
    web.unknown_for = 99

    class Short:
        def get_remaining_time_in_millis(self):
            return (fn.RESERVE_SECONDS + 5) * 1000
    fn.handler(event("rotate"), Short())
    assert problems == [] and web.answers[-1]["Status"] == "FAILED"
    assert web.token_requests == 1  # no second question: it would end after the time kept back
    assert pool.values() == {GENERATED}


def test_a_token_address_that_is_not_https_is_never_asked(world, monkeypatch):
    pool, secret, web = world
    pool.add(GENERATED)
    monkeypatch.setenv("TOKEN_URL", "http://sign-in.example/oauth2/token")
    answer = run(world, "rotate")
    assert answer["Status"] == "FAILED" and answer["Reason"] == "TOKEN_URL is not an https address"
    assert web.token_requests == 0 and pool.values() == {GENERATED}


def test_a_request_cannot_name_another_client_secret_or_token_address(world, caplog):
    pool, secret, web = world
    pool.add(GENERATED)
    for extra in ({"ClientId": "anotherclient"}, {"UserPoolId": "us-east-1_OTHER"},
                  {"SecretArn": SECRET_ARN.replace("app-client-secret", "another")}):
        for action in ("rotate", "retire"):
            answer = run(world, action, **extra)
            assert answer["Status"] == "FAILED"
            assert answer["Reason"] == "the request names another pool, client or secret than this function's"
    assert pool.calls == [] and web.token_requests == 0

    # A token address in the request is not used: the question goes to the function's own.
    assert run(world, "rotate", TokenUrl="https://elsewhere.example/oauth2/token")["Status"] == "SUCCESS"
    assert problems == [] and web.token_requests == 1


def test_no_request_follows_a_redirect_or_leaves_over_plain_http():
    import urllib.request
    handler = fn._NoRedirect()
    request = urllib.request.Request(TOKEN_URL, data=b"x", headers={"Authorization": "Basic abc"}, method="POST")
    for code in (301, 302, 303, 307, 308):
        assert handler.redirect_request(request, None, code, "", {}, "https://elsewhere.example/") is None
    assert any(isinstance(h, fn._NoRedirect) for h in fn._OPENER.handlers)
    assert not any(type(h) is urllib.request.HTTPRedirectHandler for h in fn._OPENER.handlers)
    with pytest.raises(fn.Refused):
        fn._open(urllib.request.Request("http://sign-in.example/oauth2/token"), 1)
    with pytest.raises(fn.Refused):
        fn._open(urllib.request.Request("file:///etc/hosts"), 1)


def test_a_refused_write_fails_the_resource_without_the_refusal_text(world, caplog):
    pool, secret, _ = world
    generated = pool.add(GENERATED)
    secret.refuse_put = True  # the refusal's message holds the value

    answer = run(world, "rotate")

    assert answer == {**answer, "Status": "FAILED", "Reason": "PutSecretValue was refused: AccessDeniedException"}
    assert list(pool.secrets) == [generated] and secret.value() is None
    assert "no, " not in caplog.text
    assert_no_value_leaves(world, caplog)


def test_a_write_whose_answer_was_lost_is_found_made_and_the_new_secret_stays(world, caplog):
    pool, secret, _ = world
    generated = pool.add(GENERATED)
    secret.put_answer_lost = True

    assert run(world, "rotate")["Status"] == "SUCCESS"
    assert len(pool.secrets) == 2 and secret.value() in pool.values() and secret.value() != GENERATED

    assert_no_value_leaves(world, caplog)


def test_a_failed_write_that_cannot_be_looked_up_leaves_the_new_secret(world, monkeypatch):
    pool, secret, _ = world
    pool.add(GENERATED)
    real_put = secret.put_secret_value

    def put_then_no_describe(**kwargs):
        secret.refuse_describe = True
        secret.put_answer_lost = True
        return real_put(**kwargs)
    secret.put_secret_value = put_then_no_describe

    answer = run(world, "rotate")
    assert answer["Status"] == "SUCCESS"
    assert len(pool.secrets) == 2 and secret.value() in pool.values()


def test_a_secret_that_cannot_be_deleted_again_does_not_hide_why_the_run_failed(world):
    pool, secret, web = world
    pool.add(GENERATED)
    web.unknown_for = 99
    pool.refuse["DeleteUserPoolClientSecret"] = "TooManyRequestsException"
    answer = run(world, "rotate")
    assert answer["Status"] == "FAILED" and "did not accept the new client secret" in answer["Reason"]


def test_a_refused_describe_fails_with_its_code(world):
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    secret.refuse_describe = True
    for action in ("rotate", "retire"):
        answer = run(world, action, kind="Update", serial="2", old={"Serial": "1"})
        assert answer == {**answer, "Status": "FAILED", "Reason": "DescribeSecret was refused: AccessDeniedException"}
    assert len(pool.secrets) == 2


def test_an_error_of_another_kind_is_named_by_its_type_alone(world, caplog, monkeypatch):
    pool, _, _ = world
    pool.add(GENERATED)

    def broken(token_url, client_id, redirect_uri, value, deadline):
        raise RuntimeError(f"something with {value} in it")
    monkeypatch.setattr(fn, "verify", broken)

    answer = run(world, "rotate")
    assert answer["Status"] == "FAILED" and answer["Reason"] == "unexpected RuntimeError"
    assert "something with" not in caplog.text
    assert pool.values() == {GENERATED}


def test_retire_with_one_secret_and_delete_do_nothing(world):
    pool, _, _ = world
    pool.add(GENERATED)
    assert run(world, "retire")["Status"] == "SUCCESS"
    calls = len(pool.calls)
    for action in ("rotate", "retire"):
        answer = run(world, action, kind="Delete")
        assert answer["Status"] == "SUCCESS" and answer["PhysicalResourceId"] == f"app-client-secret-{action}"
    assert len(pool.calls) == calls and pool.values() == {GENERATED}


def test_the_resource_keeps_the_id_it_has_so_cloudformation_never_replaces_it(world):
    pool, _, _ = world
    pool.add(GENERATED)
    made = event("rotate", kind="Update", serial="2", old={"Serial": "1"})
    made["PhysicalResourceId"] = "an-id-from-an-earlier-version"
    fn.handler(made, Context())
    assert world[2].answers[-1]["PhysicalResourceId"] == "an-id-from-an-earlier-version"


def test_the_list_is_read_to_its_last_page(world):
    pool, secret, _ = world
    pool.page = 1
    pool.add(GENERATED)
    run(world, "rotate")
    assert pool.calls.count("ListUserPoolClientSecrets") == 1
    # Two secrets on two pages: retire sees both and deletes the earlier one.
    assert run(world, "retire")["Status"] == "SUCCESS"
    assert pool.values() == {secret.value()}


def test_an_answer_that_is_not_delivered_is_sent_again_and_then_ends_the_invocation(world):
    pool, _, web = world
    pool.add(GENERATED)
    web.lost_answers = 3
    assert run(world, "retire")["Status"] == "SUCCESS"
    web.lost_answers = 4
    with pytest.raises(RuntimeError):  # Lambda runs the request again
        fn.handler(event("retire"), Context())


def test_a_client_without_a_secret_and_an_unknown_action_are_refused(world):
    assert "has no secret" in run(world, "rotate")["Reason"]
    answer = run(world, "describe")
    assert answer["Status"] == "FAILED" and answer["Reason"] == "Action must be rotate or retire"


def test_a_refused_pool_call_fails_with_the_error_type(world):
    pool, _, _ = world
    pool.add(GENERATED)
    pool.refuse["AddUserPoolClientSecret"] = "LimitExceededException"
    answer = run(world, "rotate")
    assert answer["Reason"] == "AddUserPoolClientSecret was refused: 400 LimitExceededException"
    assert pool.values() == {GENERATED}


def test_the_pool_call_is_signed_posted_to_the_region_and_keeps_only_the_error_type(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEEXAMPLE00")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    seen = []

    def opened(request, timeout):
        seen.append(request)
        if len(seen) == 1:
            return io.BytesIO(b'{"ClientSecrets": []}')
        body = json.dumps({"__type": "com.amazonaws#NotAuthorizedException", "message": "text not repeated"}).encode()
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))
    monkeypatch.setattr(fn, "_open", opened)

    assert fn.cognito_call("ListUserPoolClientSecrets", {"UserPoolId": POOL, "ClientId": CLIENT}) == {"ClientSecrets": []}
    request = seen[0]
    assert request.full_url == "https://cognito-idp.eu-west-1.amazonaws.com/"
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["x-amz-target"] == "AWSCognitoIdentityProviderService.ListUserPoolClientSecrets"
    assert headers["content-type"] == "application/x-amz-json-1.1"
    assert "Credential=AKIAEXAMPLEEXAMPLE00/" in headers["authorization"] and "/eu-west-1/cognito-idp/" in headers["authorization"]
    assert json.loads(request.data) == {"UserPoolId": POOL, "ClientId": CLIENT}

    with pytest.raises(fn.Refused) as refused:
        fn.cognito_call("AddUserPoolClientSecret", {"UserPoolId": POOL, "ClientId": CLIENT, "ClientSecret": "v" * 30})
    assert str(refused.value) == "AddUserPoolClientSecret was refused: 400 NotAuthorizedException"
    assert len(seen) == 2


def test_a_denial_is_asked_again_while_the_roles_policy_comes_into_force(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEEXAMPLE00")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    monkeypatch.setattr(fn.time, "sleep", lambda seconds: None)
    tries = []

    def opened(request, timeout):
        tries.append(request)
        if len(tries) <= denied:
            body = json.dumps({"__type": "AccessDeniedException", "Message": "not repeated"}).encode()
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))
        return io.BytesIO(b"{}")
    monkeypatch.setattr(fn, "_open", opened)

    denied = 2
    assert fn.cognito_call("ListUserPoolClientSecrets", {}) == {}
    assert len(tries) == 3
    denied, tries[:] = 99, []
    with pytest.raises(fn.Refused) as refused:
        fn.cognito_call("ListUserPoolClientSecrets", {})
    assert str(refused.value) == "ListUserPoolClientSecrets was refused: 400 AccessDeniedException"
    assert len(tries) == fn.DENIED_TRIES


def test_the_version_id_names_the_client_secret_and_is_one_secrets_manager_takes():
    one, other = fn.version_for(CLIENT, "id-1"), fn.version_for(CLIENT, "id-2")
    assert one != other and one == fn.version_for(CLIENT, "id-1")
    assert 32 <= len(one) <= 64
