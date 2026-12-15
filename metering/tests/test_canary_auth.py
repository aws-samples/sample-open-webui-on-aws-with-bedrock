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
    monkeypatch.setattr(canary, "_password", lambda: "example-password")

    assert canary._token() == "token"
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
    """A user pool that has the canary's user, or has not."""

    class exceptions:  # noqa: N801 - boto3's name
        class UserNotFoundException(Exception):
            pass

    def __init__(self, has_user):
        self.has_user = has_user
        self.calls = []

    def admin_get_user(self, **kwargs):
        self.calls.append("admin_get_user")
        if not self.has_user:
            raise self.exceptions.UserNotFoundException()
        return {}

    def admin_create_user(self, **kwargs):
        self.calls.append("admin_create_user")

    def admin_set_user_password(self, **kwargs):
        self.calls.append(("admin_set_user_password", kwargs["Password"], kwargs["Permanent"]))


def test_the_canary_sets_a_password_only_for_a_user_it_creates(monkeypatch):
    """docs/METERING.md, "De-wire the module", sends the reader to delete the
    canaries' users before metering is deployed again: a user left in the pool
    keeps the password of the secret that went with the old Metering stack,
    and the canary does not give it the new one."""
    canary = _load(monkeypatch)
    monkeypatch.setattr(canary, "_password", lambda: "new-secret-password")

    there = _Pool(has_user=True)
    monkeypatch.setattr(canary, "idp", there)
    canary._ensure_user()
    assert there.calls == ["admin_get_user"]

    missing = _Pool(has_user=False)
    monkeypatch.setattr(canary, "idp", missing)
    canary._ensure_user()
    assert missing.calls == [
        "admin_get_user",
        "admin_create_user",
        ("admin_set_user_password", "new-secret-password", True),
    ]
