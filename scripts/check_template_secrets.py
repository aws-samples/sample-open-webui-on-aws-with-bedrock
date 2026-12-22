#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""No template hands a secret return value to a resource property or an output.

    python3 scripts/check_template_secrets.py PATH [PATH ...]

Each PATH is a template file (JSON, or YAML when PyYAML can be imported) or a directory: a synthesized cloud
assembly (infra/cdk.out), whose *.template.json files are read, nested stacks' and Stages' included. Prints one line per
template read and one per hit, and exits 1 when there is a hit, 2 when a PATH holds no template or one is not a
template it can parse.

Why: CloudFormation keeps a resource's resolved properties in every stack event of it, for the stack's lifetime,
and an event cannot be deleted. A secret that a template hands to a property by Fn::GetAtt, Fn::Sub or Fn::Join
(a Cognito app client's `ClientSecret` into a secret's `SecretString`, say) is in clear there for every role that
may call `describe-stack-events`, as long as that secret lives; an output's value is in `describe-stacks`. A
dynamic reference (`{{resolve:secretsmanager:…}}`) stays unresolved in the events, a NoEcho parameter shows as
stars and `GenerateSecretString` leaves no value, so none of them is a hit. The fix is a stack that makes the
secret empty or generated, and a function of the stack that writes the value.

A hit is an Fn::GetAtt, or a `${Name.Attribute}` of an Fn::Sub, anywhere in a resource's Properties or an
output's Value, whose attribute is a secret:
  - one of SECRET_ATTRIBUTES, the return values the CloudFormation registry schemas (2026-12-19) mark read-only
    and whose value is the secret itself;
  - any attribute of a custom resource (Custom::…, AWS::CloudFormation::CustomResource) whose name says it is a
    secret (CUSTOM_SECRET) and whose last segment does not end as an ARN, id, name or address does (NOT_A_VALUE).
    CDK's `userPoolClient.userPoolClientSecret` and an AwsCustomResource's
    `getResponseField('UserPoolClient.ClientSecret')` are such. So is a custom resource's `Parameter.Value` (an SSM
    getParameter's answer, a SecureString's value when it asks WithDecryption);
  - an output of a stack the template makes (AWS::CloudFormation::Stack, AWS::Serverless::Application) whose name
    says it is a secret, by the same CUSTOM_SECRET, and does not end as an ARN, id, name or address does
    (NOT_A_VALUE).
Resources an Fn::ForEach makes are read too.
This sample's build runs it on its own templates, after each synthesis: `npm run check:template-secrets` in
infra/, which reads infra/cdk.out (standard library only, and it makes no AWS call). How the sample keeps its own
secret out of its templates: docs/AWS_DEPLOYMENT_GUIDE.md, "The app client's secret".
"""
import json
import re
import sys
from pathlib import Path

# type -> the attributes whose value is a secret. Read from the registry schemas' readOnlyProperties
# (https://schema.cloudformation.us-east-1.amazonaws.com/CloudformationSchema.zip, 2026-12-19): every name that
# says secret, password, token or key, less the ones that are an id, an ARN, a name or a public value.
SECRET_ATTRIBUTES = {
    "AWS::Cognito::UserPoolClient": ("ClientSecret",),
    "AWS::IAM::AccessKey": ("SecretAccessKey",),
    "AWS::AppSync::ApiKey": ("ApiKey",),
    "AWS::IVS::StreamKey": ("Value",),
    "AWS::IVS::IngestConfiguration": ("StreamKey",),
    "AWS::Route53GlobalResolver::AccessToken": ("Value",),
    # the token AMB Access takes to call a node
    "AWS::ManagedBlockchain::Accessor": ("BillingToken",),
    # HlsIngest.ingestEndpoints holds each endpoint's Password
    "AWS::MediaPackage::Channel": ("HlsIngest",),
}
CUSTOM_TYPES = ("AWS::CloudFormation::CustomResource",)
# a stack whose outputs another template makes: GetAtt Outputs.<name>
STACK_TYPES = ("AWS::CloudFormation::Stack", "AWS::Serverless::Application")
CUSTOM_SECRET = re.compile(r"secret|password|passwd|private.?key|access.?key|api.?key|token|credential", re.I)
# a name that says a secret's ARN, id, name or address is not the secret: CDK's nested-stack outputs end Arn or Ref,
# an AwsCustomResource's answer ends .ARN (SecretList.0.ARN). Read on the last dotted segment.
NOT_A_VALUE = re.compile(r"(?:Arn|ARN|Ids?|IDs?|Name|Url|URL|Uri|URI|Endpoint|Ref)$")
# an AwsCustomResource's SSM getParameter answer: a SecureString's value when it asks WithDecryption
CUSTOM_VALUES = ("Parameter.Value",)
SUB_NAME = re.compile(r"\$\{(?!!)([^}]+)\}")


def secret_attribute(resource_type: str, attribute: str) -> bool:
    """Whether Fn::GetAtt of ATTRIBUTE on a resource of RESOURCE_TYPE gives a secret."""
    first = attribute.split(".", 1)[0]
    if first in SECRET_ATTRIBUTES.get(resource_type, ()):
        return True
    if resource_type in STACK_TYPES:
        output = attribute.split(".", 1)[-1]
        return first == "Outputs" and bool(CUSTOM_SECRET.search(output)) and not NOT_A_VALUE.search(output)
    if resource_type.startswith("Custom::") or resource_type in CUSTOM_TYPES:
        return attribute in CUSTOM_VALUES or (
            bool(CUSTOM_SECRET.search(attribute)) and not NOT_A_VALUE.search(attribute.rsplit(".", 1)[-1]))
    return False


def get_atts(node, path: str):
    """(path, logical id, attribute) of each Fn::GetAtt and Fn::Sub `${Id.Attribute}` under NODE."""
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}"
            if key == "Fn::GetAtt":
                if isinstance(value, str) and "." in value:
                    yield here, *value.split(".", 1)
                    continue
                if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], str):
                    yield here, value[0], value[1]
                    continue
            if key == "Fn::Sub":
                text, names = (value, {}) if isinstance(value, str) else (value[0], value[1]) \
                    if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], dict) \
                    else (None, None)
                if text is not None:
                    for name in SUB_NAME.findall(text):
                        name = name.strip()
                        if "." in name and name not in names and not name.startswith("AWS::"):
                            yield here, *name.split(".", 1)
                    yield from get_atts(names, f"{here}[1]")
                    continue
            yield from get_atts(value, here)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from get_atts(value, f"{path}[{index}]")


def resources_of(resources, path: str = "Resources"):
    """(path, logical id, body) of each resource, those an Fn::ForEach makes included (their ids still templated)."""
    for name, body in (resources.items() if isinstance(resources, dict) else ()):
        if name.startswith("Fn::ForEach::") and isinstance(body, list) and len(body) == 3:
            yield from resources_of(body[2], f"{path}.{name}[2]")
        elif isinstance(body, dict):
            yield f"{path}.{name}", name, body


def hits(template: dict) -> list[str]:
    """One line per secret attribute the template hands to a property or an output."""
    resources = list(resources_of(template.get("Resources")))
    types = {name: body.get("Type", "") for _path, name, body in resources}
    for name, resource_type in types.items():
        if not isinstance(resource_type, str):
            raise ValueError(f"not a template: the Type of {name} is a {type(resource_type).__name__}, not a string")
    found = []
    places = [(f"{path}.Properties", body.get("Properties")) for path, _name, body in resources]
    outputs = template.get("Outputs")
    places += [(f"Outputs.{name}", body) for name, body in (outputs.items() if isinstance(outputs, dict) else ())]
    for where, node in places:
        for path, logical_id, attribute in get_atts(node, where):
            resource_type = types.get(logical_id)
            if resource_type and secret_attribute(resource_type, attribute):
                found.append(f"{path}: {logical_id}.{attribute} ({resource_type})")
    return found


def _yaml_loader():
    """A PyYAML loader that reads CloudFormation's short tags (!GetAtt, !Sub, …) as their long form, or None."""
    try:
        import yaml
    except ImportError:
        return None

    class Loader(yaml.SafeLoader):
        pass

    def construct(loader, suffix, node):
        name = "Ref" if suffix == "Ref" else f"Fn::{suffix}"
        if isinstance(node, yaml.ScalarNode):
            value = loader.construct_scalar(node)
            if suffix == "GetAtt" and isinstance(value, str):
                value = value.split(".", 1)
        elif isinstance(node, yaml.SequenceNode):
            value = loader.construct_sequence(node, deep=True)
        else:
            value = loader.construct_mapping(node, deep=True)
        return {name: value}

    Loader.add_multi_constructor("!", construct)
    def read(text: str):
        try:
            return yaml.load(text, Loader=Loader)
        except yaml.YAMLError as error:
            raise ValueError(f"not YAML: {error}".splitlines()[0]) from error

    return read


def load(path: Path) -> dict:
    text = path.read_text()
    try:
        return json.loads(text)
    except ValueError:
        if path.suffix == ".json":
            raise
    loader = _yaml_loader()
    if loader is None:
        raise ValueError("a YAML template, and PyYAML cannot be imported")
    return loader(text)


def templates(argv: list[str]) -> list[Path]:
    """The files named, and each *.template.json under a directory named: a Stage's nested assembly
    (assembly-<Stage>/) included, its assets (asset.*/) not."""
    out = []
    for arg in argv:
        path = Path(arg)
        if path.is_dir():
            out += sorted(p for p in path.rglob("*.template.json")
                          if not any(part.startswith("asset.") for part in p.relative_to(path).parts))
        else:
            out.append(path)
    return out


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    paths = templates(argv[1:])
    if not paths:
        print(f"template-secrets: no template in {' '.join(argv[1:])}", file=sys.stderr)
        return 2
    total, unread = 0, 0
    for path in paths:
        try:
            template = load(path)
            if not isinstance(template, dict):
                raise ValueError(f"not a template: its top is a {type(template).__name__}, not a mapping")
            found = hits(template)
        except (OSError, ValueError) as error:
            print(f"template-secrets: {path}: cannot read it: {error}", file=sys.stderr)
            unread += 1
            continue
        total += len(found)
        print(f"template-secrets: {path}: {len(found)} secret attribute(s) handed to a property or an output")
        for line in found:
            print(f"template-secrets: {path}: {line}", file=sys.stderr)
    if total:
        print(f"template-secrets: {total} hit(s). CloudFormation keeps every resolved property in the stack's events "
              f"for the stack's life: make the secret empty or generated in the stack and have a function of the stack "
              f"write the value (docs/AWS_DEPLOYMENT_GUIDE.md, \"The app client's secret\")", file=sys.stderr)
        return 1
    return 2 if unread else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
