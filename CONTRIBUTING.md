# Contributing guidelines

Thank you for contributing fixes, documentation, tests, or focused features.
Open WebUI itself is a separate upstream project: this repository deploys its
official image but does not vendor, fork, or patch it. Send upstream application
changes to the [Open WebUI repository](https://github.com/open-webui/open-webui).

## Before opening work

- Search existing open and recently closed issues and pull requests.
- Open an issue before a significant architecture, dependency, security, or
  behavior change so scope and ownership are clear.
- Work from current `main` and keep the pull request focused. Avoid unrelated
  formatting or generated-file churn.
- Never commit `.env`, credentials, tokens, deployment identifiers, customer
  data, real user details, or private screenshots.

GitHub documents how to [fork a repository](https://docs.github.com/en/get-started/quickstart/fork-a-repo)
and [create a pull request](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/proposing-changes-to-your-work-with-pull-requests/creating-a-pull-request).

## Validate the affected area

Run the smallest relevant checks during development and the complete affected
set before opening a pull request.

### Documentation and assets

```bash
node scripts/docs-integrity.mjs
node scripts/docs-check.mjs
```

`docs-integrity.mjs` also scans every tracked file, code and configuration
included, for deployment identifiers: an AWS account ID in an ARN, in an
account, owner, or principal field, in an ECR or sign-in hostname, or before a
Region in a resource name; CloudFront, API Gateway, load balancer, Cognito
hosted-domain, and AgentCore gateway hostnames; Cognito user-pool IDs; and a
Cognito app client ID on a client-ID field. In examples and tests use the
placeholder account IDs `000000000000`, `111111111111`, or `123456789012`;
an account ID has no other exempt form. Write any other example value so that
it is visibly not real: mask it with four or more `X` or with `REDACTED`
(`us-east-1_XXXXXXXXX`), use `abcdefghij` in place of a generated suffix
(`name-abcdefghij`), or start a hostname with `example` or `your-`. After
changing the scan
(`scripts/identifier-scan.mjs`), run its tests:

```bash
node --test scripts/identifier-scan.test.mjs
```

It also checks that a tracked source file begins with the copyright line and
the SPDX line, as its first two lines or right after a `#!` line:

```text
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
```

The kinds it reads, and the comment prefix of each (`# `, `// `, or `%% `),
are in `scripts/source-headers.mjs`: Python, shell, TypeScript, JavaScript,
YAML, and Mermaid sources. Markdown, HTML, JSON, lock files, requirement
files, and images are outside it, and an empty file passes. The check keeps
no list of exceptions. After changing the check, run its tests:

```bash
node --test scripts/source-headers.test.mjs
```

If diagram source changes, regenerate and recheck it:

```bash
node scripts/render-doc-diagrams.mjs
node scripts/docs-integrity.mjs
```

Inspect light and dark output, provide meaningful alt text, keep assets small,
and follow [`docs/images/SCREENSHOT-SPEC.md`](docs/images/SCREENSHOT-SPEC.md)
for any authenticated UI capture.

### Gateway function packages

`gateway/refresher/requirements.txt` is a lock file: exact versions with
hashes, generated from the `requirements.in` beside it (the command is in the
file's header; run it from the repository root, with `--upgrade` to move the
versions). `scripts/vendor-gateway-packages.sh --refresher` (which `deploy.sh`
runs when the model refresher is on) installs it with `--require-hashes` as
the function's platform (CPython 3.12 on x86_64 Linux), and installs again
when the lock file has changed since its last run. The packages are not in
git, and the Gateway stack refuses to synthesize the function when its
directory does not hold the packages of its current lock file. Change a range in `requirements.in`,
regenerate, commit both files, and run the command again before the next
synthesis or test run in that checkout.

### Metering Python

The tests need `pytest`, `boto3`, `cryptography`, `pydantic`, and `requests`, pinned in
`metering/tests/requirements.txt` (generated from `requirements.in`; the
command is in its header):

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r metering/tests/requirements.txt
.venv/bin/python -m pytest metering/tests -q
```

### CDK infrastructure

These need no AWS credentials and make no AWS call; the vendoring command
needs Python 3 with pip and the package index. `synth:offline` pins a
placeholder account, `us-east-1`, and that region's CloudFront origin-facing
prefix list id, with lookups off; `infra/cdk.json` answers the
availability-zone lookup for the placeholder. It also names a placeholder
image digest and application address, which have no default:

```bash
cd infra
npm ci
npm run build
npx tsc --noEmit
npm test
../scripts/vendor-gateway-packages.sh --refresher   # only for -c enableModelRefresh=true
npm run synth:offline
npm run check:template-secrets
```

The last command reads the templates the synthesis left in `cdk.out` and
fails when one hands a secret attribute of a resource (an app client's
`ClientSecret`, for one) to another resource's property or to an output:
CloudFormation keeps such a value in the stack's events. Run it after each
synthesis, the two below included. When it stops a build, its message names
the passage to read:
[The app client's secret](docs/AWS_DEPLOYMENT_GUIDE.md#the-app-clients-secret),
which is how this sample gives a secret its value with none in a template.

With the model refresher on, the Gateway stack packages one function with
its own Python packages, which are not in git, and refuses to synthesize
until the command has installed them from the current lock file. In a checkout where it has never
run, the tests stand in a placeholder for the length of a run, which counts
nowhere else; where it has run, they use what it left, so after a lock file
changes they refuse, as a synthesis does, until it has run again.

Synthesis with metering on packages the built console, so build it first
(next section), then, from `infra/`:

```bash
npm run synth:offline -- -c metering=on
```

A plain `npx cdk synth --quiet` looks up the prefix list and the availability
zones in your account and therefore needs credentials; it also needs
`-c openWebuiImage=<digest>` and an address (`-c appHost=<host>` or a domain).
Run `npx cdk diff` only with an account/profile you have independently verified.
Do not deploy resources merely to make a contribution check pass.

### Metering console

```bash
cd console
npm ci
npm run build
```

### Deployment script

```bash
bash -n deploy.sh
bash -n scripts/vendor-gateway-packages.sh
```

## Pull-request expectations

- Explain the user/operator value and any compatibility or migration impact.
- Include tests for behavior changes where a practical seam exists.
- Update the guide that owns changed behavior rather than duplicating prose.
- Preserve the metering-off default and unmodified-upstream-image boundary.
- Preserve copyright and SPDX headers on authored source files, and begin a
  new one with them; `docs-integrity.mjs` fails a source file without them.
- Use inclusive language and accessible images/tables.
- Respond to the repository's read-only workflows and reviewer findings
  without bypassing checks. `.github/workflows/checks.yml` runs every command
  in this guide on each pull request; its last job, `sample-checks`, fails
  when any of them failed. There the infrastructure tests run as several
  jobs at once, each with its share of the test files (Jest's `--shard`; the
  workflow has the count); `npm test` on your machine runs them all.

## Code of conduct

This project has adopted the [Amazon Open Source Code of Conduct](https://aws.github.io/code-of-conduct).
See the [Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or
contact opensource-codeofconduct@amazon.com with questions.

## Security issues

Do not report a potential vulnerability in a public GitHub issue. Follow
[`SECURITY.md`](SECURITY.md).

## Licensing

Contributions are accepted under the repository's [MIT-0 license](LICENSE).
Confirm that new dependencies/assets can be redistributed and update
[`THIRD-PARTY-LICENSES.md`](THIRD-PARTY-LICENSES.md) when required.
