#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Turn the application settings of a .env file into the stacks' `appEnv`.

Called by deploy.sh before `cdk deploy` (and usable standalone):

    python3 scripts/deploy-settings.py --env-file .env

Prints one JSON object on stdout: the settings the task definition will carry
beside the stacks' own. Everything else it says goes to stderr.

The names come from config/app-settings.json, which the Compute stack reads
too. Each line of the .env file is one of:

  an operator setting    passed on (`operatorSettings`).
                         One left out gets the stack's default where the
                         file has one (`operatorDefaults`).
  set by the stack       the stack's value stands. The same value in .env is
                         fine; a different one STOPS the deploy, because it
                         would otherwise be dropped without a word. Change the
                         stack (infra/lib/compute-stack.ts) or remove the line.
  derived by the stack   taken from the deployed resources (the address, the
                         client id, the bucket, …). The .env line is not used.
  a credential           STOPS the deploy. Task environment is readable in the
                         task definition; a provider key belongs in Open WebUI's
                         admin connection settings, the stacks' own secrets are
                         in Secrets Manager.
  a deploy input         read by deploy.sh itself (region, sizing, image, …).
  anything else          not passed to the application; named in a note.

Exit status: 0 with the JSON, 2 when a line stops the deploy, 1 on a usage or
file error. Only the standard library is used.
"""

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SETTINGS = os.path.join(HERE, '..', 'config', 'app-settings.json')

# Read by deploy.sh, never by the application.
DEPLOY_INPUTS = {
    'AWS_DEPLOY_PROFILE', 'BEDROCK_REGION', 'APP_DOMAIN', 'CERTIFICATE_ARN',
    'FARGATE_CPU', 'FARGATE_MEMORY', 'METERING', 'METERING_MODE',
    'METERING_GSI_PHASE', 'SELF_SIGNUP', 'WAF', 'SERVICE_STOPPED', 'GATEWAY_GROUP_CHECK', 'OPEN_WEBUI_IMAGE',
    'ENABLE_MODEL_REFRESH', 'MODEL_REFRESH_RATE_HOURS', 'USE_AMBIENT_CREDS',
    'DEPLOY_ACCOUNT_ID',
}
# The task's secrets, injected from Secrets Manager by the stacks.
STACK_SECRETS = {'WEBUI_SECRET_KEY', 'OAUTH_CLIENT_SECRET', 'DATABASE_PASSWORD'}
CREDENTIAL_NAME = re.compile(r'(KEY|KEYS|SECRET|PASSWORD|TOKEN|CREDENTIALS|_PASS)$')
# user:password@host, or a key in the query (?api_key=…, &token=…). A check
# of the usual forms, not a proof that a value holds no credential.
URL_WITH_CREDENTIALS = re.compile(
    r'://[^/@\s]*@|[?&][^=&\s]*(key|token|secret|password|passwd|credential)[^=&\s]*=', re.I)


def read_env_file(path):
    """The file's `NAME=value` lines, the way deploy.sh reads them: blank lines
    and comments skipped, one pair of surrounding quotes removed."""
    pairs = []
    if not os.path.exists(path):
        return pairs
    with open(path, encoding='utf-8') as handle:
        for line in handle.read().splitlines():
            if not line.strip() or line.lstrip().startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            name = name.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            pairs.append((name, value))
    return pairs


def classify(pairs, settings):
    operator = set(settings['operatorSettings'])
    fixed = settings['setByStack']
    derived = set(settings['derivedByStack'])
    app_env, stops, unused, other = {}, [], [], []
    for name, value in pairs:
        if value == '' or name in DEPLOY_INPUTS or name.startswith('AWS_'):
            continue
        if name in operator:
            if URL_WITH_CREDENTIALS.search(value):
                stops.append(f'{name}: the value is a URL with credentials in it; '
                             'task environment is not secret.')
            else:
                app_env[name] = value
        elif name in fixed:
            if value != fixed[name]:
                stops.append(f'{name}: .env says "{value}", the stack sets "{fixed[name]}". '
                             'The stack\'s value would be deployed. Remove the line, or change '
                             'the value in infra/lib/compute-stack.ts and config/app-settings.json.')
        elif name in derived:
            unused.append(name)
        elif name in STACK_SECRETS or CREDENTIAL_NAME.search(name):
            stops.append(f'{name}: a credential is not passed as task environment. Remove the '
                         'line; a provider key is set in Open WebUI\'s admin connection settings.')
        else:
            other.append(name)
    return app_env, stops, unused, other


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--env-file', required=True)
    parser.add_argument('--settings', default=DEFAULT_SETTINGS)
    args = parser.parse_args()

    try:
        with open(args.settings, encoding='utf-8') as handle:
            settings = json.load(handle)
        pairs = read_env_file(args.env_file)
    except (OSError, ValueError) as error:
        print(f'[deploy-settings] {error}', file=sys.stderr)
        return 1

    app_env, stops, unused, other = classify(pairs, settings)
    if unused:
        print('[deploy-settings] set by the stacks from their own resources, .env line not used: '
              + ', '.join(unused), file=sys.stderr)
    if other:
        print('[deploy-settings] not passed to the application: ' + ', '.join(other),
              file=sys.stderr)
    if stops:
        for stop in stops:
            print(f'[deploy-settings] STOP {stop}', file=sys.stderr)
        return 2
    print(json.dumps(app_env, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
