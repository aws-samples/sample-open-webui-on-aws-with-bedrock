# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The canary signs in through the administrative flow only.

The canary app client (infra/lib/gateway-stack.ts) offers a single flow,
ADMIN_USER_PASSWORD_AUTH, and the canary role holds
cognito-idp:AdminInitiateAuth (infra/test/sign-in-surface.test.ts). This test
holds the function's side of that contract: a canary that went back to the
public InitiateAuth call would be refused by Cognito at run time."""

import importlib.util
import pathlib

import pytest

HERE = pathlib.Path(__file__).parent

ENV = {
    "MODE": "block",
    "TABLE": "t",
    "BUS": "b",
    "USER_POOL_ID": "us-east-1_EXAMPLE",
    "CLIENT_ID": "example-client-id",
    "PASSWORD_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:111111111111:secret:example",
    "GATEWAY_URL_PARAM": "/example/gateway-url",
    "USERNAME": "metering-block-canary@example.invalid",
}


def _load(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("canary", HERE.parent / "canary" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Idp:
    def __init__(self):
        self.calls = []

    def admin_initiate_auth(self, **kwargs):
        self.calls.append(("admin_initiate_auth", kwargs))
        return {"AuthenticationResult": {"AccessToken": "token"}}

    def __getattr__(self, name):  # any other sign-in call is a regression
        raise AssertionError(f"canary called cognito-idp {name}")


def test_token_uses_the_admin_flow_on_the_pool(monkeypatch):
    canary = _load(monkeypatch)
    idp = _Idp()
    monkeypatch.setattr(canary, "idp", idp)
    assert canary._token("example-password") == "token"
    assert idp.calls == [
        (
            "admin_initiate_auth",
            {
                "UserPoolId": "us-east-1_EXAMPLE",
                "ClientId": "example-client-id",
                "AuthFlow": "ADMIN_USER_PASSWORD_AUTH",
                "AuthParameters": {
                    "USERNAME": "metering-block-canary@example.invalid",
                    "PASSWORD": "example-password",
                },
            },
        )
    ]


class _Pool:
    """A user pool that holds each user's password, as _ensure_user leaves it.

    A user made and given no password yet holds None, as one does that a run
    created before it ended; a sign-in passes only with the password the pool
    holds."""

    class exceptions:  # noqa: N801 - boto3's name
        class UserNotFoundException(Exception):
            pass

        class NotAuthorizedException(Exception):
            pass

    def __init__(self, users=None):
        self.users = dict(users or {})
        self.calls = []

    def _call(self, name, kwargs):
        assert kwargs["UserPoolId"] == ENV["USER_POOL_ID"]
        self.calls.append(name)

    def admin_get_user(self, **kwargs):
        self._call("admin_get_user", kwargs)
        if kwargs["Username"] not in self.users:
            raise self.exceptions.UserNotFoundException()
        return {}

    def admin_create_user(self, **kwargs):
        self._call("admin_create_user", kwargs)
        assert kwargs["MessageAction"] == "SUPPRESS"
        self.users[kwargs["Username"]] = None

    def admin_set_user_password(self, **kwargs):
        self._call("admin_set_user_password", kwargs)
        assert kwargs["Username"] in self.users, "a password is set for a user that does not exist"
        assert kwargs["Permanent"] is True
        self.users[kwargs["Username"]] = kwargs["Password"]

    def admin_add_user_to_group(self, **kwargs):
        self._call("admin_add_user_to_group", kwargs)

    def admin_initiate_auth(self, **kwargs):
        self._call("admin_initiate_auth", kwargs)
        auth = kwargs["AuthParameters"]
        if self.users.get(auth["USERNAME"]) != auth["PASSWORD"]:
            raise self.exceptions.NotAuthorizedException("Incorrect username or password.")
        return {"AuthenticationResult": {"AccessToken": "token"}}


class _Secrets:
    def __init__(self, password):
        self.password = password
        self.asked = []

    def get_secret_value(self, **kwargs):
        self.asked.append(kwargs)
        return {"SecretString": self.password}


USER = ENV["USERNAME"]
SET_AND_SIGN_IN = ["admin_set_user_password", "admin_add_user_to_group", "admin_initiate_auth"]


@pytest.mark.parametrize(
    "left, calls",
    [
        # Left in the pool by a Metering stack that was deleted: the password of that stack's secret.
        ({USER: "password-of-the-deleted-stack"}, ["admin_get_user", *SET_AND_SIGN_IN]),
        # Made by a run that ended before it set a password.
        ({USER: None}, ["admin_get_user", *SET_AND_SIGN_IN]),
        # The run before this one: the same password, set again.
        ({USER: "new-secret-password"}, ["admin_get_user", *SET_AND_SIGN_IN]),
        # No user yet: this run makes it.
        ({}, ["admin_get_user", "admin_create_user", *SET_AND_SIGN_IN]),
    ],
    ids=["another stack's password", "no password", "the same password", "no user"],
)
def test_every_run_gives_the_user_the_secrets_password_whether_it_made_the_user_or_found_it(monkeypatch, left, calls):
    """docs/METERING.md, "De-wire the module": the canaries' users stay in the
    pool when the module is taken out, and a Metering stack deployed later has
    a new password. A canary that set the password only of a user it creates
    would be refused at every sign-in from then on (NotAuthorizedException)."""
    canary = _load(monkeypatch)
    pool, secrets, ran = _Pool(left), _Secrets("new-secret-password"), []
    monkeypatch.setattr(canary, "idp", pool)
    monkeypatch.setattr(canary, "sm", secrets)
    monkeypatch.setattr(canary, "_metric", lambda name, value=1: pytest.fail(f"the run reported {name}"))
    monkeypatch.setattr(canary, "_sub", lambda token: "sub")
    monkeypatch.setitem(canary.RUNS, "block", lambda sub, token: ran.append((sub, token)))

    canary.handler({}, None)

    assert pool.users == {USER: "new-secret-password"}
    assert pool.calls == calls
    assert ran == [("sub", "token")]
    # One read of the secret a run: the password set is the password signed in with.
    assert secrets.asked == [{"SecretId": ENV["PASSWORD_SECRET_ARN"]}]


def test_a_run_that_cannot_read_its_password_reports_failure_and_calls_nothing_in_the_pool(monkeypatch):
    canary = _load(monkeypatch)
    pool, metrics = _Pool(), []
    monkeypatch.setattr(canary, "idp", pool)
    monkeypatch.setattr(canary, "_metric", lambda name, value=1: metrics.append(name))

    def refused(**kwargs):
        raise RuntimeError("secret not readable")

    monkeypatch.setattr(canary.sm, "get_secret_value", refused)

    with pytest.raises(RuntimeError):
        canary.handler({}, None)

    assert pool.calls == [] and pool.users == {}
    assert metrics == ["BlockCanaryFailure"]


def test_a_run_whose_password_the_pool_refuses_reports_failure_and_does_not_sign_in(monkeypatch):
    """The call is made for a user that exists too, so a pool that refuses it
    (a policy the secret's password does not meet, a throttled call) fails
    the run, as any step before the verdict does: reported, not passed over."""
    canary = _load(monkeypatch)
    pool, metrics = _Pool({USER: "password-of-the-deleted-stack"}), []
    monkeypatch.setattr(canary, "idp", pool)
    monkeypatch.setattr(canary, "sm", _Secrets("new-secret-password"))
    monkeypatch.setattr(canary, "_metric", lambda name, value=1: metrics.append(name))

    def refused(**kwargs):
        pool.calls.append("admin_set_user_password")
        raise RuntimeError("InvalidPasswordException")

    monkeypatch.setattr(pool, "admin_set_user_password", refused)

    with pytest.raises(RuntimeError):
        canary.handler({}, None)

    assert pool.calls == ["admin_get_user", "admin_set_user_password"]
    assert pool.users == {USER: "password-of-the-deleted-stack"}
    assert metrics == ["BlockCanaryFailure"]
