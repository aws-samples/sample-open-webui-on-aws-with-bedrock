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
