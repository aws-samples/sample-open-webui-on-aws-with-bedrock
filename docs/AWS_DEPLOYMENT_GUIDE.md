# Deploy and operate the sample on AWS

[Documentation home](README.md) · [Architecture](GATEWAY_INTEGRATION_GUIDE.md) ·
[Metering](METERING.md) · [Upgrades](UPGRADE_RUNBOOK.md) · [Costs](COSTS.md)

This guide is the supported consumer path for configuring, deploying,
validating, operating, and removing the sample. It assumes a test or evaluation
environment.

> [!CAUTION]
> This repository is sample code, has not been through an application security
> review, and is not suitable for production use as-is. You own the deployed
> third-party application, security review, threat model, hardening, scale
> testing, data lifecycle, operations, and cost. See [`DISCLAIMER.txt`](../DISCLAIMER.txt).

## Before you deploy

### Architecture at a glance

![Architecture flow from a user and Cognito through CloudFront, private Open WebUI on Fargate, an AgentCore gateway, Amazon Bedrock, and optional metering services.](images/architecture-light.svg#gh-light-mode-only)
![Architecture flow from a user and Cognito through CloudFront, private Open WebUI on Fargate, an AgentCore gateway, Amazon Bedrock, and optional metering services.](images/architecture-dark.svg#gh-dark-mode-only)

The [gateway integration guide](GATEWAY_INTEGRATION_GUIDE.md) owns the diagram,
identity boundary, and lane mechanics. Important deployment facts:

- the repository runs an unmodified official Open WebUI image and builds no
  application image;
- Cognito authenticates the user at Open WebUI and AgentCore validates the
  user's JWT, while the gateway IAM role invokes Mantle;
- CloudFront viewer traffic is HTTPS, but the VPC-origin and ALB-to-task hops
  are HTTP;
- the ALB, Fargate tasks, Aurora, and Redis are private; NAT and managed-service
  egress still exist; and
- metering is optional and off by default.

### Prerequisites

Install or obtain:

- an AWS account and a least-privilege deployment role authorized for the
  resources in the stack;
- AWS CLI v2 with a working profile/session;
- Node.js 20 or newer and npm;
- Python 3 and pip; and
- Git.

Docker is not required. `deploy.sh` installs infrastructure dependencies,
vendors the Python SDK packages needed by Lambda assets, and resolves the
upstream container reference.

Confirm credentials before deployment:

```bash
aws sts get-caller-identity --profile YOUR_PROFILE
```

Treat an unknown account or role as a stop condition.

### VPC Block Public Access

[VPC Block Public Access](https://docs.aws.amazon.com/vpc/latest/userguide/security-vpc-bpa.html)
is a setting of one account in one Region that blocks internet traffic through
the internet gateways of every VPC there; an organization can set it for its
accounts with a
[declarative policy](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_declarative_policies.html).
Where it is on, this sample does not deploy as it is. Read it before the first
deploy:

```bash
aws ec2 describe-vpc-block-public-access-options \
  --profile YOUR_PROFILE --region YOUR_DEPLOYMENT_REGION \
  --query 'VpcBlockPublicAccessOptions.[InternetGatewayBlockMode,ExclusionsAllowed,ManagedBy]' \
  --output text
```

- `off`: nothing to do.
- `block-ingress` or `block-bidirectional`: the deployment stops at its last
  stack. `OpenWebUI-Compute` puts a CloudFront VPC origin on the internal load
  balancer, and CloudFront refuses one in a subnet under the block. The stack
  rolls back, and the stacks made before it stay up and billed
  ([Troubleshooting](#compute-stack-fails-with-block-public-access-enabled)).

What you can do where it is on:

- **An exclusion for the load balancer's subnets.** An exclusion takes one
  VPC or subnet out of the block. The second value of the read says whether
  this account may make one: with `not-allowed` its organization forbids them.
  An exclusion is made in the account that owns the VPC, by someone allowed to
  (`ec2:CreateVpcBlockPublicAccessExclusion`); the sample's stacks never make
  one, because the block is a decision of whoever runs the account, and
  opening it is theirs as well. The subnets to exclude are the two private
  subnets of `OpenWebUI-Network`: the internal load balancer is in them, they
  have no route to an internet gateway, and the public subnets, where the NAT
  gateways are, stay under the block. They are made by `OpenWebUI-Network`,
  so that stack has to exist before they can be excluded:

  1. Deploy the network stack alone. `--network-only` goes with the options of
     your deploy command ([Deploy](#deploy)); it makes `OpenWebUI-Network`,
     prints the VPC's id and the ids of its private subnets, and stops.

     ```bash
     ./deploy.sh --image-latest --profile YOUR_PROFILE --region us-east-1 --network-only
     ```

     To read the private subnets again later (the stack's output
     `PrivateSubnetIds` names the same two):

     ```bash
     aws ec2 describe-subnets \
       --profile YOUR_PROFILE --region us-east-1 \
       --filters "Name=tag:aws:cloudformation:stack-name,Values=OpenWebUI-Network" \
                 "Name=tag:aws-cdk:subnet-type,Values=Private" \
       --query 'Subnets[].[SubnetId,AvailabilityZone]' --output text
     ```

  2. Have each private subnet excluded, in both directions: the command once
     for each of the two.

     ```bash
     aws ec2 create-vpc-block-public-access-exclusion \
       --profile YOUR_PROFILE --region us-east-1 \
       --subnet-id subnet-XXXXXXXXXXXXXXXXX \
       --internet-gateway-exclusion-mode allow-bidirectional
     ```

  3. Wait until the `State` of both is `create-complete`:

     ```bash
     aws ec2 describe-vpc-block-public-access-exclusions \
       --profile YOUR_PROFILE --region us-east-1 --max-results 100 \
       --query 'VpcBlockPublicAccessExclusions[].[ExclusionId,ResourceArn,InternetGatewayExclusionMode,State]' \
       --output text
     ```

  4. Run the deploy command again, without `--network-only`.

  These steps are for `block-ingress`, the mode they were measured under
  (below). Under `block-bidirectional` they are not enough by AWS's
  statement: that mode also blocks the NAT gateways, which are in the public
  subnets, and the tasks pull the Open WebUI image through them.

- **An exclusion for the whole VPC**, the other way and the wider opening: in
  step 2, one command with `--vpc-id vpc-XXXXXXXXXXXXXXXXX` in place of
  `--subnet-id`. AWS states that an exclusion of a VPC applies to all its
  subnets
  ([Create and delete exclusions](https://docs.aws.amazon.com/vpc/latest/userguide/security-vpc-bpa-basics.html)),
  the public ones with the NAT gateways among them. That is AWS's statement:
  it is not measured with this sample, in either mode.

- **Another account or Region** where the mode is `off`.

An exclusion is in none of the sample's stacks, so removing the deployment
does not remove it: [Cleanup](#cleanup) says when to delete it.

`deploy.sh` makes the same read before it creates or writes anything
(`ec2:DescribeVpcBlockPublicAccessOptions`). With `off` it goes on. With a
block it looks for the VPC of `OpenWebUI-Network` (`ec2:DescribeVpcs`), for
that stack's private subnets (`ec2:DescribeSubnets`) and for finished
`allow-bidirectional` exclusions
(`ec2:DescribeVpcBlockPublicAccessExclusions`). It goes on when every
private subnet holds one, or the VPC does, and says which it found; with
the private subnets alone under `block-bidirectional` it goes on with a
warning that the NAT gateways are not covered. Otherwise
it says what will fail and what to do, and stops: the commands it prints
name the subnets that still have no exclusion (under `block-bidirectional`,
the VPC). Where an exclusion it would accept is still being made
(`create-in-progress`, `update-in-progress`), it names that exclusion and
its state, prints no command to make another, and stops: run it again once
the state is `create-complete`. `--network-only` is not stopped.
`--ignore-vpc-block-public-access` makes the script go on whatever it found:
use it when the reads of subnets or exclusions are refused to the deploying
role and you know the exclusions are there. When the first read is refused,
or the installed AWS CLI does not know the call, the script says that it
could not read the setting and goes on. A deployment role that lists its
actions needs the four named here for the check to decide anything.

What was measured, and what is AWS's statement:

- Measured (us-east-1, 2026-12-14, `block-ingress`, no exclusion): the VPC
  origin is refused, `OpenWebUI-Compute` ends in `ROLLBACK_COMPLETE` and the
  other stacks are created.
- Measured, in one run (us-east-1, 2026-12-14 to 15, `block-ingress`, the
  account allowed exclusions): two `allow-bidirectional` exclusions, one for
  each private subnet of `OpenWebUI-Network`, both `create-complete` after
  the network stack and before `OpenWebUI-Compute` began. The public subnets
  were not excluded, and neither was the VPC. The VPC origin was created,
  `OpenWebUI-Compute` reached `CREATE_COMPLETE`, a task ran healthy, and the
  application answered.
- What that run did not exercise: it deployed a commit of this sample from
  before `--network-only` and the script's check existed, and made the
  exclusions beside the deploy. So the script's own path under a block (stop,
  `--network-only`, go on once the subnets are excluded) is shown by its
  tests against a stand-in for the AWS CLI, not by a deployment.
- Not measured with this sample: an exclusion of the whole VPC. That it is
  enough is AWS's statement: AWS lists CloudFront VPC origins among what the
  block stops
  ([AWS service impact and support](https://docs.aws.amazon.com/vpc/latest/userguide/security-vpc-bpa-basics.html)),
  says that CloudFront sends no connection to a subnet under it
  ([CloudFront FAQ, "How does VPC origins work with AWS VPC Block Public Access?"](https://aws.amazon.com/cloudfront/faqs/)),
  and tells those who use the block to exclude the VPC or the origin's private
  subnets before they make a VPC origin
  ([Migrate Amazon CloudFront public origins to private VPC origins, Prerequisites](https://aws.amazon.com/blogs/networking-and-content-delivery/migrate-amazon-cloudfront-public-origins-to-private-vpc-origins/)).
- Not measured: `block-bidirectional`. AWS's documentation says that it also
  blocks traffic through NAT gateways, which is how the tasks pull the Open
  WebUI image and reach the services that have no VPC endpoint here
  ([Network](#network-nat-gateways-and-vpc-endpoints)). So the exclusions of
  the private subnets that were measured under `block-ingress` leave the NAT
  gateways blocked there, and more than the VPC origin would fail; whether
  `OpenWebUI-Network` itself deploys under it is not measured either.
- Not measured: an `allow-egress` exclusion. AWS describes it as leaving
  inbound traffic blocked, which is why the steps above ask for
  `allow-bidirectional`.
- AWS also states that turning the block on for the subnets of a VPC origin
  that already serves ends CloudFront's connections to it: a deployment that
  runs stops answering until those subnets are excluded.

### Region and model prerequisites

The script defaults to `us-east-1`, the documented region for the full
three-lane experience. Before choosing another region, verify current support
for AgentCore gateways/inference, the Mantle APIs, CloudFront VPC origins,
Aurora PostgreSQL Serverless v2, ElastiCache, and every other required service.
Model availability and account authorization are separate from service
availability.

The committed [`config/model-capabilities.json`](../config/model-capabilities.json)
is a dated us-east-1 probe snapshot. It is not regenerated during a normal
deploy. Probe the intended account/region before presenting the resulting model
menu as validated:

```bash
aws sts get-caller-identity --profile YOUR_PROFILE
python3 scripts/probe-model-capabilities.py \
  --profile YOUR_PROFILE \
  --region us-east-1 \
  --out config/model-capabilities.json \
  --yes

git diff -- config/model-capabilities.json
```

Review and commit intentional changes before deployment. See
[Operating the model catalog](GATEWAY_INTEGRATION_GUIDE.md#operating-the-model-catalog).

### Cost and data-retention review

Build a workload estimate with [`COSTS.md`](COSTS.md). Do not deploy from a
static monthly number. In particular, account for the NAT gateways (two by
default) and the four interface endpoints
([Network](#network-nat-gateways-and-vpc-endpoints)), Aurora writer/reader
capacity, Redis, ALB/CloudFront, logs, model usage, and optional metering
resources.

Aurora, the Cognito user pool, and the upload bucket use retention-oriented
behavior. Stack deletion does not necessarily remove data or stop every charge.
Decide backup, restore, retention, and cleanup ownership before creating data.

## Configure

### 1. Clone and create local state

```bash
git clone https://github.com/aws-samples/sample-open-webui-on-aws-with-bedrock.git
cd sample-open-webui-on-aws-with-bedrock
cp .env.example .env
```

`.env` is ignored local input. Never commit it. Secrets are stored in Secrets
Manager rather than in `.env`. The script reads the file and does not write to
it. Of the application settings in it, the task definition carries the names
listed under `operatorSettings` in
[`config/app-settings.json`](../config/app-settings.json); the stacks set the
application's address and the sign-in, database, cache and storage settings
themselves. The script stops, and names the line, when `.env` gives one of the
stacks' fixed settings (`setByStack` in that file) another value, has a line
with a credential's name (a provider API key belongs in the application's
connection settings: Admin Panel → Settings → Connections), or holds a URL
with credentials in it. Every other line it does not pass on is named in its
output and the deploy goes on: an address or id the stacks take from their own
resources (`derivedByStack`: `WEBUI_URL`, `OAUTH_CLIENT_ID`, …) or a name it
does not know. A `.env` written by an earlier version of the script holds such
derived lines; they can stay or be removed. `--env-file` naming a file that
does not exist stops the deploy.

Web search is two of the operator settings: `ENABLE_WEB_SEARCH=true` and
`WEB_SEARCH_ENGINE=<engine>`, the names Open WebUI reads (in its `config.py`
at v0.11.3, v0.13.5 and v0.14.0). An engine's key or address is not a line
of `.env`: set it in the application (Admin Panel → Settings → Web Search).
What you save there is the application's own, and it may keep it over the
task's value, as it does the default role
([Review registration and groups](#4-review-registration-and-groups)): on a
deployment that exists, read the setting in the application after the
deploy. `ENABLE_RAG_WEB_SEARCH` and `RAG_WEB_SEARCH_ENGINE` are not operator
settings, and those releases do not read them: in `.env` such a line is named
in the output and not passed on, and bare CDK refuses an `appEnv` that holds
one. Write the two names above instead.

`CORS_ALLOW_ORIGIN` lists the origins a browser page may call the
application from. Set it to the application's own address, the Compute
stack's `AppUrl` output (the value the stacks give `WEBUI_URL`), in lower
case and with no trailing slash:
`CORS_ALLOW_ORIGIN=https://<your application's address>`, for example
`https://chat.example.com` on a custom domain. Without a custom
domain that address is known only after the first deploy: leave the line out
until then. Open WebUI reads the name from the environment only (its
`config.py` at v0.14.1), not from the Admin Panel. Its default is `*`, any
origin, and the stacks set no value of their own. Several origins are
separated by `;`, with no spaces. Each must be `http` or `https` with a host,
or the application does not start and the deployment rolls back. The
application's live connection (Socket.IO) takes the same list and compares
the browser's `Origin` with each entry as written: where no entry matches
to the character (a trailing slash, a space, a capital letter), it refuses
the connection of a page of that origin, and the application still starts.

### 2. Select the upstream image behavior

There is no default image. The first deploy names one, the script keeps its
immutable multi-architecture digest in the ignored `infra/deploy.config.json`,
and every later deploy runs that digest until you name another. Name it in
`.env`, or with `--image`:

```bash
OPEN_WEBUI_IMAGE=ghcr.io/open-webui/open-webui:vX.Y.Z
# or
OPEN_WEBUI_IMAGE=ghcr.io/open-webui/open-webui@sha256:YOUR_RECORDED_DIGEST
```

or take the newest official release with `./deploy.sh --image-latest`. A tag
left in `.env` is resolved again at each deploy; remove the line or write the
digest to hold the version. `--image` or `--image-latest` beside an
`OPEN_WEBUI_IMAGE` line in `.env` is refused: the line would undo the flag on
the next deploy.

Do not use `:latest`; upstream uses it for its main-branch build rather than a
release. The deploy stops when a tag cannot be resolved to a digest (registry
access fails, or the reference is in another registry): give the digest
itself. A custom registry has different provenance. Read the
[upgrade runbook](UPGRADE_RUNBOOK.md) before pinning or changing a version.

Whichever release you name, the Compute stack sets `ENABLE_ORJSON=false` in
the task definition (`setByStack` in
[`config/app-settings.json`](../config/app-settings.json)): `appEnv` cannot
change it, and a `.env` line that gives it any value but `false` stops the
deploy. With that setting on, the `orjson` library parses every request body
and renders every JSON response. It is off by default at v0.11.3 and on by
default from v0.12.0, and the release of the library that Open WebUI pins
(3.11.9, read at v0.11.3, v0.12.0, v0.13.5 and v0.14.0) is in the range of
four advisories that had no fixed release on 2026-12-11: PYSEC-2026-4403,
PYSEC-2026-4404, PYSEC-2026-4405 and PYSEC-2026-4406. A deployment made from
an earlier commit of this sample with an image of v0.12.0 or later runs with
the setting on: deploy it again from this commit or a later one, with the same
image.

The setting covers Open WebUI's own JSON code and nothing else. The library is
still in the image, and other packages there call it by themselves (read in
the packages that `backend/requirements.txt` brings in at v0.11.3 and v0.14.0,
not run): `chromadb` and `pymilvus` as the vector store, which the stack fixes
to pgvector; `pymilvus` and, from 1.20.0 (at v0.14.0), `qdrant-client` behind
an external knowledge connection to Milvus or Qdrant, which only an
administrator can add; and `langsmith` before 0.16.11, when LangSmith tracing
is switched on, which no setting of this sample does. Until a fixed release is
in the image, add no Milvus or Qdrant knowledge connection.

Whichever release you name, a PDF that a person uploads is read inside the
application task, by the `pypdf` library, as long as no content extraction
engine is set. None is set when the sample deploys. This was read in Open
WebUI's source at v0.11.3 and v0.14.0 (`routers/files.py`,
`retrieval/loaders/main.py`), for the standard image, and nothing here was
run. (At v0.14.0 a `-slim` image with no engine set does not parse a PDF:
the upload is accepted, and the file is stored as failed, with a message
that the file type needs an external document extractor. v0.11.3 has no such
branch in `retrieval/loaders/main.py`.) The release of the library is the
one the image pins in `backend/requirements.txt`:

| Open WebUI | `pypdf` | Advisories api.osv.dev lists for that release on 2026-12-11 |
|---|---|---|
| v0.11.3 | 6.7.5 | 87. None of them was read against Open WebUI's code. |
| v0.14.0 | 6.21.2 | 7. An uploaded file reaches five: GHSA-42gh-23hr-vphw, GHSA-62m5-6wh8-28x7, GHSA-x3rh-gjgm-fmqc, GHSA-5849-834g-hvw5 and GHSA-cggf-277g-3q54. The other two need what Open WebUI's loader does not do: GHSA-4vqv-7265-gm2w the reader's strict mode, GHSA-mfr5-77xh-9j7h a copy of the file's objects. |

- **What one file costs.** By the text of those five advisories, a crafted
  PDF keeps the task's CPU busy or fills its memory. A task that runs out of
  memory is stopped and replaced, and every request it was serving ends with
  it, whoever sent it. None of the five claims a read or a write of data.
- **Who can upload.** An account whose role in the application is `user` or
  `admin`; a `pending` account is refused. As the sample deploys
  (self-registration off, `DEFAULT_USER_ROLE=pending`), those are the
  accounts an operator put in a permitted group or gave a role by hand, and
  the first account of a new deployment
  ([Review registration and groups](#4-review-registration-and-groups)). With
  registration open and a default role of `user`, anyone who can register can
  upload.
- **The version to look for.** The seven advisories are fixed in `pypdf`
  6.21.3 (four) and 6.21.4 (three), so look for 6.21.4 or later: the first
  release that none of them lists. v0.14.0, the newest Open WebUI release on
  2026-12-11, pins 6.21.2: before you name a later release, read the line in
  its `backend/requirements.txt`.
- **Closing it before that.** In Admin Panel → Settings → Documents, an
  administrator sets Content Extraction Engine and fills in every field that
  engine needs to reach its service. PDFs then go to that service and not to
  `pypdf`. Two things to know of the engines, read in
  `retrieval/loaders/main.py` and `config.py` at both tags:
  - **Four come with an address already set**, so they take PDFs as soon as
    they are chosen, and send them to that address until you replace it:
    Tika (`http://tika:9998`), Docling (`http://docling:5001`), MinerU
    (`http://localhost:8000`, while `pdf` is in its list of file extensions)
    and PaddleOCR-vl (`http://localhost:8080`, once its token is set). The
    sample deploys nothing under the first two names or on port 8000 of the
    task, and port 8080 there is Open WebUI itself. Nothing falls back to
    `pypdf`: while the service does not answer as the engine expects, each
    uploaded PDF is stored as failed.
  - **The others take a PDF only when their fields are filled in:** External
    its URL and its API key, Datalab Marker and Mistral OCR the API key,
    Document Intelligence the endpoint. With one of these missing, a PDF
    goes to `pypdf` as before and nothing says so.

  The sample deploys no such service: it is one you run or trust, it
  receives the content of the files, and the task needs a network path to
  it. The choice is stored in the application's database; the task's
  environment cannot make it (`CONTENT_EXTRACTION_ENGINE` is not a name
  `appEnv` takes).

### 3. Decide optional features

- **Consumption governance:** add `--metering` to every deploy that should
  wire the module. Its admin API takes 50 requests a second and a burst of
  100, more than a person at the console sends; the settings
  `adminApiRateLimit` and `adminApiBurstLimit` (keys of
  `infra/deploy.config.json`, or `-c` with bare CDK) change that, and the
  API writes a line for each request to a log group
  ([Console and API](METERING.md#console-and-api)). A deployment that has
  the module does not lose it by a deploy without the option:
  [De-wire the module](METERING.md#de-wire-the-module) has the three steps.
- **Scheduled model refresh:** set `ENABLE_MODEL_REFRESH=true` in `.env` and,
  optionally, `MODEL_REFRESH_RATE_HOURS=24`. With `--metering`, read
  [the model list with the scheduled refresher](METERING.md#the-model-list-with-the-scheduled-refresher)
  before the first deployment that has both, and after an upgrade.
- **Custom domain:** pass `--domain` and an ACM certificate ARN from
  `us-east-1` with `--cert-arn`. DNS remains your responsibility.
- **Task sizing:** use `--cpu` and `--memory` or their `.env` values.

For metering OBSERVE mode, add `--metering-mode observe`. Older metering
installations that need the first staged GSI pass use
`--metering-gsi-phase 1`; follow the metering guide and remove that flag on the
second pass.

### Web ACL (AWS WAF)

The application's distribution has no web ACL by default. To add one, pass
`--waf` on every full deploy (or set `WAF=on` in `.env`; bare CDK:
`-c waf=on`). A deploy without it takes the web ACL off again and deletes it.

The web ACL allows by default and has three rules:

| Rule | What it blocks |
|---|---|
| `AWSManagedRulesAmazonIpReputationList` | Addresses on Amazon's reputation lists |
| `AWSManagedRulesKnownBadInputsRuleSet` | Request patterns of known exploits (Log4j, Java deserialization and the like) |
| `RateLimitByAddress` | An address that makes more than 3,000 requests in five minutes, until its rate falls |

Know these before you turn it on:

- **Cost.** At AWS WAF's list price when this was written: USD 5 a month for
  the web ACL, USD 1 a month for each of the three rules, and USD 0.60 per
  million requests the distribution receives; USD 8 a month before requests.
  Check [AWS WAF pricing](https://aws.amazon.com/waf/pricing/).
- **Region.** A web ACL for CloudFront exists only in `us-east-1`, so `--waf`
  works where the deployment is in `us-east-1`; elsewhere synthesis refuses.
  There, or to use a web ACL your organization already runs, create it in
  `us-east-1` and give its ARN as `webAclArn` (CDK context, or
  `infra/deploy.config.json`) without `--waf`. In the file, a deployment
  made with `--environment` reads `devWebAclArn` or `prodWebAclArn`, not
  the plain key. The script's summary line shows `--waf` only, so it says
  `off` for such a deployment.
- **People behind one address.** The rate limit counts by source address. An
  office or VPN whose users share one address can reach 3,000 requests in
  five minutes; everyone behind it then gets HTTP 403 until the rate falls.
  The limit is `WAF_RATE_LIMIT` in `infra/lib/app-edge.ts`.
- **Prompts about exploits.** The known-bad-inputs group inspects the start
  of the request body. A chat message that quotes an exploit string can be
  blocked with HTTP 403.
- The common rule set (`AWSManagedRulesCommonRuleSet`) is left out on
  purpose: it blocks request bodies over 8 KB and bodies that look like
  script, which long prompts, uploads and pasted code are.

Blocked and allowed counts are CloudWatch metrics of the web ACL (`AWS/WAFV2`,
Region `Global`); sampled requests are in the AWS WAF console.

### A function of your own in front of the application (Lambda@Edge)

The application's distribution runs no function by default. If you already
have a Lambda@Edge function that must see every request before the
application does (an organization's own sign-in or address check, for
example), give the ARN of one of its numbered versions as
`edgeViewerRequestArn` (CDK context, or `infra/deploy.config.json`; a
deployment made with `--environment` reads `devEdgeViewerRequestArn` or
`prodEdgeViewerRequestArn`). The distribution then runs that version on every
viewer request of its default behavior, without the request body. The function,
its execution role and its published version are yours: create them in
`us-east-1` before the deploy, with a role that `edgelambda.amazonaws.com` and
`lambda.amazonaws.com` can assume. The sample creates no function, role or
permission for it, and synthesis refuses `$LATEST`, an alias, another Region
or an empty value, because CloudFront takes a numbered version in `us-east-1`
only. The identity that deploys needs, on that function, what CloudFront asks
for when it attaches one (`lambda:GetFunction` and `lambda:EnableReplication*`,
and `iam:CreateServiceLinkedRole` the first time an account uses Lambda@Edge).
With the setting, every request from outside goes to your function first,
and what it answers is what the caller gets: a health or smoke check from
outside (`/health` included) sees the function's answer unless the function
lets the request through, and the alarms in this guide keep watching the load
balancer's targets behind it. To run a new version of the function,
change the ARN and deploy again; removing the setting removes the function
from the distribution.

### Data layer: backups and failover

Six settings of the data layer. None has a `deploy.sh` flag: give each as
a key of `infra/deploy.config.json`, which `deploy.sh` and a bare
`cdk deploy` both read, or, with bare CDK, as context
(`-c auroraBackupRetentionDays=14`). In the file, a deployment made with `--environment` reads its own key
(`devAuroraBackupRetentionDays`, `prodRedisFailover`, …), not the plain one.
A value a setting does not take stops the synthesis.

| Setting | Default | Values | What it does |
|---|---|---|---|
| `auroraBackupRetentionDays` | `7` | `1` to `35` | Days Aurora keeps its automated backups: how far back a point-in-time restore can reach. |
| `redisSnapshotRetentionDays` | `0` | `0` to `35` | Days ElastiCache keeps each daily snapshot of the Redis node. `0`, the default, takes no snapshot. |
| `redisSnapshotNode` | unset | a node id | The Redis node the snapshot is taken from. Only for turning snapshots on in a deployment that exists (below); refused while `redisSnapshotRetentionDays` is `0`. |
| `redisFailover` | `off` | `on`, `off` | `on` adds a second Redis node in another Availability Zone and lets ElastiCache promote it when the first fails. |
| `redisAccessControl` | `off` | `off`, `attached`, `optional`, `required` | Whether Redis asks its clients for a user name and a password. Four values, taken in order in a deployment that serves: [Redis access control](#redis-access-control). |
| `redisPasswordSerial` | `1` | `1` to `9999` | Which generated password the application's Redis user has; raising it by one makes a new one ([Redis access control](#redis-access-control)). Refused while `redisAccessControl` is `off`. |

What keeps the data needs no setting. The stores a deployment cannot
rebuild stay in the account when their stack is deleted or an update would
replace them, and each has a second guard:

| Store | Stack | What keeps it |
|---|---|---|
| Aurora cluster | Data | Automated backups (the setting above), deletion protection (off with `--environment dev`), encrypted storage. |
| Upload bucket | Data | Versioning: an overwritten or deleted object's earlier versions stay 35 days, then expire. |
| Cognito user pool | Auth | Deletion protection. The feature plan is Essentials, written in the template. |
| Metering table (with `--metering`) | Metering | Point-in-time recovery over 35 days, deletion protection ([The table outlives the stack](METERING.md#the-table-outlives-the-stack)). |

A deployment made before these were set gets them on its next deploy, as
updates in place: no store is replaced. A pool that was on the Lite feature
plan moves to Essentials with that deploy, which is priced per active user
([Cognito pricing](https://aws.amazon.com/cognito/pricing/)); a pool this
sample created is on Essentials already. To delete a pool or a table you
first turn its deletion protection off yourself.

Know these before you change the settings:

- **Cost.** Aurora does not charge for backup storage up to the size of the
  cluster volume; what the retention period holds beyond that is billed per
  GB-month, so a longer period costs more on a database that changes a lot
  (CloudWatch metric `TotalBackupStorageBilled`; see
  [Aurora backup storage](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-storage-backup.html)).
  ElastiCache stores one snapshot for each cache without charge and bills
  the rest per GiB-month. `redisFailover=on` runs two nodes instead of one:
  it doubles what the cache costs.
- **Redis snapshots are off unless you turn them on.** In a new deployment,
  set `redisSnapshotRetentionDays` before the first deploy: the days alone
  are enough. In a deployment that exists and takes no snapshot, the days
  alone fail the Data stack's update, which rolls back: ElastiCache answers
  "Must specify both SnapshotRetentionLimit and SnapshottingClusterId to
  turn on snapshots". Give it the node as well, `redisSnapshotNode`. The
  node's id is the replication group's id and `-001`. The commands below
  print the group's nodes under `MemberClusters` (the stack is
  `OpenWebUI-Data`, or `OpenWebUI-Dev-Data` and `OpenWebUI-Prod-Data` for a
  named environment). A node belongs to one deployment: for a named
  environment use its own key, `devRedisSnapshotNode` or
  `prodRedisSnapshotNode`.

  ```bash
  GROUP=$(aws cloudformation describe-stack-resources --stack-name OpenWebUI-Data \
    --query "StackResources[?ResourceType=='AWS::ElastiCache::ReplicationGroup'].PhysicalResourceId" \
    --output text)
  aws elasticache describe-replication-groups --replication-group-id "$GROUP" \
    --query 'ReplicationGroups[0].[SnapshotRetentionLimit,SnapshottingClusterId,MemberClusters]'
  ```

  The stack cannot name the node for you: CloudFormation generates the
  group's id, and a resource cannot refer to itself. Once snapshots are on,
  the group keeps its node: you can change the days with or without
  `redisSnapshotNode`, and taking it out changes nothing. With
  `redisFailover=on` the group has a second node, `-002`; which of the two
  to name there, and whether these updates pass on two nodes, has not been
  tried.
- **A snapshot is taken on the node that serves the application.** With one
  node there is no replica to take it from, and the copy needs memory and
  CPU of a `cache.t3.micro` while it runs (see
  [Snapshot and restore](https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/backups.html)).
  ElastiCache chooses the daily window. If the cache slows down during it,
  set `redisSnapshotRetentionDays` back to `0` and take `redisSnapshotNode`
  out.
- **What a Redis snapshot is for.** Redis holds state the application's
  tasks share (WebSocket sessions among it), not chats or files. A snapshot is restored
  into a new cache, never into the running one; the stack does not do that
  for you.
- **Redis also holds the sign-outs.** Two things in it are not rebuilt when
  it is lost (read in Open WebUI's source at v0.11.3, v0.12.0 and v0.14.0:
  `utils/auth.py`, `routers/auths.py`, `routers/users.py`, `socket/main.py`;
  and `utils/auth.py` at every release between them):
  - *Sign-out markers.* When a person signs out in the browser, the
    application deletes the cookie and writes a marker for that token in
    Redis, which expires when the token does (a token with no expiry, "JWT
    Expiration" set to `-1`, gets no marker: its sign-out ends nothing). A
    token is refused while its marker is there, and the marker is nowhere
    else. At v0.11.3 and v0.11.4 a password change and an OIDC back-channel
    logout are kept the same way, as one marker for the account. From
    v0.12.0 those two are written to the database (the account's session
    stamp) and do not depend on what Redis holds; the browser's single
    sign-out still does, at v0.14.0 too. (From v0.13.1 a native client's
    session is a row in the database, and its sign-out is recorded there
    as well.)
  - *A shared note's edits while it is open.* They are kept in Redis for
    the people editing it, and the note is saved to the database half a
    second after an edit, from the editor's own copy. What an open note
    loses with the node has not been tried.

  So when Redis loses a marker, a token that was signed out is accepted
  again until it expires, for whoever still holds a copy of it. A token
  lasts `JWT_EXPIRES_IN`, four weeks by default
  ([Review registration and groups](#4-review-registration-and-groups)).
  What loses a marker, and what each setting does about it:
  - *One node, the default.* When the node fails, ElastiCache replaces it,
    and "if no replicas exist, the new primary starts empty"
    ([Resilience in Amazon ElastiCache](https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/disaster-recovery-resiliency.html)).
    For a replacement it plans, ElastiCache says it makes "a best effort to
    retain your existing data"
    ([Managed maintenance](https://aws.amazon.com/elasticache/elasticache-maintenance/)).
  - *`redisFailover=on`.* The second node has the markers, but not surely
    the newest: what is written to the primary "is also asynchronously
    updated" on the replica (Resilience in Amazon ElastiCache, above), so a
    sign-out made just before the primary failed can be missing on the node
    that takes over. How many
    are missing has not been measured on this sample.
  - *`redisSnapshotRetentionDays`.* It gives nothing back to a running
    deployment: a snapshot is restored into a new cache only (above).
  - *A full or unreachable node.* The sample names no parameter group, so
    the group has the default one, whose `maxmemory-policy` is
    `volatile-lru` (read from `default.redis7`, 2026-12-11): when memory is
    full, Redis removes keys that have an expiry
    ([Key eviction](https://redis.io/docs/latest/develop/reference/eviction/)),
    and a marker has one. The alarm `owui-open-webui-cache-memory`, or each
    node's own with `redisFailover=on`
    ([Alarms and notification](#alarms-and-notification)), watches memory.
    From v0.11.4, when Redis does not answer the check, the application
    accepts the token and logs "Revocation check failed; accepting token",
    at most once a minute in each process.

  What to do when a sign-out has to hold:
  - From v0.12.0, an administrator ends all of a person's tokens in the
    application (Admin Panel → Users → the account → "Sign out all
    devices"). It replaces the account's session stamp in the database, so
    no state of Redis undoes it. It is refused to another administrator
    for the application's first account.
  - At v0.11.3 and v0.11.4 nothing short of deleting the account ends such
    a token for good. Step 2 of "Taking access away"
    ([Review registration and groups](#4-review-registration-and-groups))
    refuses it only while the role stays `pending`: a request is checked
    against the marker and then against the role the account has now, so
    once the role is back (the next sign-in in a permitted group, or an
    administrator setting it) the token is accepted again until it
    expires. Deleting the account holds, because a later sign-in makes an
    account with a new id and the token names the old one; the account's
    chats are deleted with it. Otherwise, move to v0.12.0 or later.
  - A shorter token lifetime shortens the time a lost marker matters. It is
    a stored setting (the application's admin settings, "JWT
    Expiration"; `JWT_EXPIRES_IN` is not an operator setting of this sample,
    so `.env` does not pass it). It applies to tokens issued after the
    change: a token carries the expiry it was issued with.
  - Do not replace `WEBUI_SECRET_KEY` to end every token at once. It does
    end them, but the same key encrypts what the application stores, and
    what was stored under the old key no longer decrypts. At every release
    read: the values of tool and function valves (the Compute stack sets
    `ENABLE_VALVE_ENCRYPTION=true`), which then read as empty
    (`utils/valves.py`), and the OAuth tokens and client registrations it
    keeps (`OAUTH_SESSION_TOKEN_ENCRYPTION_KEY` and
    `OAUTH_CLIENT_INFO_ENCRYPTION_KEY` default to it, `env.py`). From
    v0.12.0 also each account's MFA secret, unless `MFA_ENCRYPTION_KEY` is
    set (`utils/mfa.py`): with the application's MFA on and a secret
    stored, it then refuses to start. Later releases key more with it:
    app keys from v0.12.1 (`utils/apps.py`), SSH machine secrets from
    v0.13.5 (`utils/machines/ssh.py`), calendar secrets from v0.14.0
    (`utils/calendar.py`). This list is what was read, not all there is.
- **In place.** None of the first four replaces the cluster or the replication
  group. For the cluster's retention period CloudFormation's reference says
  "some interruptions" and the Aurora guide says an outage doesn't occur
  during this change
  ([Modifying an Aurora DB cluster](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Modifying.html)).
  CloudFormation documents the Redis properties as updated without
  interruption, which says nothing of whether ElastiCache takes the update:
  see the snapshot's own point above. The snapshot updates were run on a
  scratch group as this sample makes it (one node, Redis 7.1.0, 2026-12-10):
  the days alone on a group with no snapshot (refused, and the stack rolled
  back clean), the days with the node, a change of the days with and without
  the node, and back to `0` each kept the same group. Every update of the
  group, even one that changes nothing on it, left it in `modifying` for
  half a minute to about three; nothing was connected to it, so whether
  Redis answers the application meanwhile has not been tried. Going from
  `redisFailover=on` back to `off` removes the second node; that update has
  not been tried on a running group.
- **What the next update does to a deployment that exists.** One made before
  these settings existed: Aurora moves from 1 day to 7, and Redis keeps no
  snapshot (the update still reaches the group, which is `modifying` for
  about three minutes: see "In place"). One made while `redisSnapshotRetentionDays`
  defaulted to `1`, and not set since, takes a daily Redis snapshot now, and
  the update turns it off. Check for yourself: if the
  `describe-replication-groups` command above prints a limit of `1` or more
  and a node, set `redisSnapshotRetentionDays` to that number of days to keep
  the snapshot. That deployment needs no `redisSnapshotNode`: its group has
  named its node since it was made.

### Redis access control

By default Redis does not authenticate its clients: its security group
admits only the application's tasks, and whatever runs in a task can read
and write every key. `redisAccessControl` gives the replication group a
user group (ElastiCache role-based access control), so that Redis asks for
a user name and a password, and the task gets the password as a secret.
The setting has four values, because the tasks and Redis cannot change in
the same moment: each value differs from its neighbour in one stack, and
on the way no task holds a password Redis does not take or lacks one it
asks for.

| Value | Data stack | Compute stack | Who Redis lets in |
|---|---|---|---|
| `off` | No user group. | The tasks send no password. | Any client the security group admits. |
| `attached` | A user group of two users: ElastiCache's own `default` (no password, every command) and the application's, `openwebui`, with a generated password. | As at `off`. | As at `off`: a client that sends no password is `default`. |
| `optional` | As at `attached`. | The tasks sign in as `openwebui`. | As at `off`. |
| `required` | A user named `default` that is switched off takes the place of ElastiCache's own. | As at `optional`. | Only a client that signs in as `openwebui`. |

`attached` and `optional` protect nothing. They are the steps on the way,
not places to stay.

**Why it is off by default.** Three reasons, none of them against turning
it on:

- A default has to pass on the update of a deployment that exists; the
  snapshot default is `0` for the same reason (the note in
  `infra/lib/data-settings.ts`). A
  deployment made before this setting existed is at `off`. Were the default
  `required`, its next deploy would go from `off` straight to `required`,
  and Redis would refuse the running tasks until the Compute stack had
  replaced them (the order, below).
- The role CloudFormation deploys the Data stack with must read the
  password's secret ("Where the password is", below). The default CDK
  bootstrap's role can; a narrowed one cannot until it is granted, and
  until then a default other than `off` would fail its Data stack.
- In a deployment as the sample makes it, Redis's security group admits
  the application's tasks and nothing else, and the tasks hold the
  password. So `required` keeps out no client that reaches Redis today:
  what it adds is against a client that the security group is later
  opened to.

**A new deployment that wants it** sets `required` in
`infra/deploy.config.json` before the first deploy, with a deploying role
that is allowed `secretsmanager:GetSecretValue` on the password's secret
(the default CDK bootstrap's is): the Data stack is created before the
Compute stack, so the first task starts with the password, and there is
no order to keep.

Give the setting like the ones above: a key of `infra/deploy.config.json`
(`devRedisAccessControl`, `prodRedisAccessControl` for a named environment)
or, with bare CDK, context. Any other value stops the synthesis.

**The order, in a deployment that serves.** One value at a time, one deploy
for each (one exception, below), and let each deploy finish:

- Up: `off` → `attached` → `optional` → `required`.
- Down: `required` → `optional` → `attached` → `off`.

One pair may be taken in one deploy: `off` straight to `optional`. The
Data stack is deployed before the Compute stack, and at `optional` the
Data stack is `attached`'s, which leaves the open `default` in the group.
So that deploy is `attached` and then `optional`, in the order above: the
running tasks, which send no password, are let in until the Compute stack
has replaced them with tasks that sign in. If the Compute stack's update
fails, the deployment is where `attached` leaves it. A deployment with one
task was taken this way with Open WebUI running (measured, below).

Apart from that pair, do not skip a value in a deployment that serves. The
Data stack is deployed before the Compute stack, so from `off` or `attached`
straight to `required` Redis refuses the running tasks before the new ones
exist; and
from `optional` or `required` straight to `off` the Data stack would
delete the secret the running tasks' definition still names, which
CloudFormation refuses (the export is in use), and the deploy stops.

**Before `required`: the tasks that run are the ones that sign in.** At
`required` a task without the password is refused. The service must have
finished moving to the task definition that names the secret: one
deployment, as many tasks running as desired, and `REDIS_PASSWORD` in that
definition.

```bash
CLUSTER=open-webui-cluster   # dev-open-webui-cluster, prod-open-webui-cluster
SERVICE=$(aws ecs list-services --cluster "$CLUSTER" \
  --query 'serviceArns[0]' --output text)
aws ecs describe-services --cluster "$CLUSTER" --services "$SERVICE" \
  --query 'services[0].deployments[].[status,rolloutState,runningCount,desiredCount,taskDefinition]' \
  --output text
TASK_DEFINITION=$(aws ecs describe-services --cluster "$CLUSTER" \
  --services "$SERVICE" --query 'services[0].taskDefinition' --output text)
aws ecs describe-task-definition --task-definition "$TASK_DEFINITION" \
  --query "taskDefinition.containerDefinitions[].secrets[?name=='REDIS_PASSWORD'].name" \
  --output text
```

Go on to `required` when the first command prints one line, `PRIMARY` and
`COMPLETED` with the two counts equal, and the last prints `REDIS_PASSWORD`.
Going down, go on from `attached` to `off` when the first command prints
that one line and the last prints nothing: no task signs in any more.

**Before you turn it on: the engine.** A user group for Redis OSS needs
engine version 6.0 or later and encryption in transit, and the
application's user is given every Pub/Sub channel (`&*`, for Socket.IO),
which ElastiCache takes from version 6.2
([Role-based access control](https://docs.aws.amazon.com/AmazonElastiCache/latest/dg/Clusters.RBAC.html)).
The sample has always turned encryption in transit on and has never named
an engine version, so a group it made has the version that was
ElastiCache's default on the day it was made (a scratch group made as the
sample makes it on 2026-12-10 got Redis 7.1.0). Read yours:

```bash
STACK=OpenWebUI-Data   # OpenWebUI-Dev-Data, OpenWebUI-Prod-Data
GROUP=$(aws cloudformation describe-stack-resources --stack-name "$STACK" \
  --query "StackResources[?ResourceType=='AWS::ElastiCache::ReplicationGroup'].PhysicalResourceId" \
  --output text)
NODE=$(aws elasticache describe-replication-groups --replication-group-id "$GROUP" \
  --query 'ReplicationGroups[0].MemberClusters[0]' --output text)
aws elasticache describe-cache-clusters --cache-cluster-id "$NODE" \
  --query 'CacheClusters[0].[Engine,EngineVersion,TransitEncryptionEnabled]' --output text
```

It must print `redis`, a version from `6.2` on, and `True`.

**Where the password is.**

- It is generated by Secrets Manager, 32 letters and digits, in the secret
  `open-webui/redis-password-1` (`open-webui/dev-redis-password-1`,
  `open-webui/prod-redis-password-1` for a named environment). No template,
  parameter or file of the sample holds its value.
- The Redis user gets it as a dynamic reference to that secret, which
  CloudFormation resolves when it creates or updates the user. **The role
  CloudFormation deploys the Data stack with must be allowed
  `secretsmanager:GetSecretValue` on that secret.** The execution role of
  the default CDK bootstrap is; a narrowed one needs the grant, on
  `arn:aws:secretsmanager:<region>:<account>:secret:open-webui/*redis-password-*`,
  or the Data stack's update fails at the user. It reads the secret
  whenever it creates, changes or deletes the user.
- The task gets it as the secret `REDIS_PASSWORD`, which the task execution
  role may read. The task definition holds neither Redis URL from
  `optional` on: the container's command composes `REDIS_URL` and
  `WEBSOCKET_REDIS_URL` from the password when it starts, as it does
  `DATABASE_URL`. Inside the container the URLs are environment of the
  application's process, as the database's is.
- Open WebUI does not write either URL to its log. Read at v0.14.0, in
  `env.py`, `utils/redis.py`, `socket/main.py` and `main.py`: the URLs are
  read and handed to the Redis client and to Socket.IO's Redis manager, and
  the log lines about Redis there name no URL. What the libraries under
  them log has not been read; the sample's log group holds the container's
  output and is yours to search.

**A new password: `redisPasswordSerial`.** `1` by default, a whole number;
refused while `redisAccessControl` is `off`. Raise it by one and deploy:
the Data stack makes a new secret (`…redis-password-2`) and gives the user
both passwords, the one before and the new one, which is as many as
ElastiCache keeps on a user; then the Compute stack moves the tasks to the
new one. The tasks that still run sign in with the earlier password until
they are replaced. The earlier password stays valid until you raise the
number again: raising it twice ends it for a new sign-in and deletes its
secret. So a password that may have leaked takes two raises, and two
deploys, to end; a connection already signed in with it stays open until
its task stops (below).
Raise by one only, and do not lower it: either way the Data stack would
delete a secret the running tasks' definition names, which CloudFormation
refuses. Nothing raises the number for you: the password is not rotated on
a schedule.

**What it costs and what it leaves.** A secret is billed per month
([Secrets Manager pricing](https://aws.amazon.com/secrets-manager/pricing/)):
one, and two from serial `2` on. Users and user groups are not billed. The
user and group ids start with the environment (`open-webui-app`,
`open-webui-default`, `open-webui-redis`; `dev-…`, `prod-…`): they are
names of the account and Region, so two deployments of the same
environment name in one account and Region cannot both turn this on.

**What was measured, and what was not.** The sample's tests hold the
templates: which stack each step changes, that the replication group keeps
its id and changes in one property, and that no template holds a password.
What ElastiCache and CloudFormation then do was run on a scratch
replication group made as this sample makes it (one node, Redis 7.1.0,
2026-12-11 and 12), by stack updates, with a client that held one
connection open that never signed in, one signed in as `openwebui`, and
opened new ones of both kinds every 10 seconds:

| Step | The update took | Connections that never signed in | Connections signed in as `openwebui` |
|---|---|---|---|
| `off` → `attached` | 3 min 20 s; the group was `modifying` for 1 min 36 s | Open ones stayed, new ones worked. | Signing in worked from the moment the group was `available` again, 23 s before the update ended. |
| `optional` → `required` | 2 min 17 s | The open one was closed by Redis 22 s before the update ended; new ones were refused (`NOAUTH`) from then. | Stayed open. |
| A new password (serial `1` → `2`) | 4 min 2 s | (closed) | Stayed open. Both passwords were taken from 1 min 36 s before the update ended. |
| The password before dropped (serial `2` → `3`) | 3 min 59 s | (closed) | The earlier password was refused for a new sign-in. **A connection that had signed in with it stayed open.** |
| `required` → `optional` | 3 min 41 s | New ones worked again. | Stayed open. |
| `attached` → `off` | 3 min 23 s | Open ones stayed, new ones worked. | **Closed by Redis** when the group was detached; a sign-in as `openwebui` was refused from then (`WRONGPASS`). |
| `off` → `attached` again, the same names | 4 min 55 s | Stayed. | Signing in worked again. |

In every step the replication group was changed in place and kept its
id. A new replication group created at `required` also passed, and took
the password from the start. What follows from the table:

- `attached` can be deployed at any time: it changed nothing for a client
  that sends no password.
- Before `required`, every task must sign in (the check above): a
  connection that had not was closed at once.
- A raised serial does not end the connections that signed in with the
  password it drops: they last until the task that holds them stops. To
  end a password for good, raise the serial twice and then replace the
  tasks (`aws ecs update-service --force-new-deployment`).
- Going down, `attached` → `off` closes connections signed in as
  `openwebui`. After the deploy to `attached` has finished no task signs in,
  so none of the application's are; do not skip `attached`.
- CloudFormation detached the user group itself at `off`: no CLI call was
  needed. The secret, the user and the group were made again under the same
  names in a later update (tried 8 minutes after the user and the group
  were deleted and 22 minutes after the secret was; not sooner).
- CloudFormation read the secret when it created, changed and deleted the
  user, and about every 5 seconds while a change of passwords was under
  way: the role it deploys with needs the read each time, not only at the
  first deploy. An update that changed nothing of the user read no secret.
- No password was found in the stack's events or in the template
  CloudFormation stores; both hold the reference as the text
  `{{resolve:secretsmanager:…}}`. The events written after a password's
  secret was deleted were not compared with it.

The steps in the table were run on the group alone, with the client above
in the place of the tasks.

**With Open WebUI running.** Two of the steps up were then taken in a
deployment of this sample that serves, by two deploys, with Open WebUI
v0.14.0. What bounds the result: one task, one node, Redis 7.1, and about
one request a minute at the load balancer throughout.

| | `off` → `optional`, one deploy (Data, then Compute) | `optional` → `required` (Data alone) |
|---|---|---|
| What was `modifying`, and how long | The replication group, 1 min 34 s. The Data stack's update took 2 min 52 s. | The user group, 2 min 18 s; the replication group stayed `available`. The Data stack's update took 2 min 35 s. |
| The tasks | Replaced by the Compute stack: the service was steady 10 min 9 s after that update began. | Not replaced: the Compute stack had no change. |
| 5xx, from the load balancer and from the task | 0 | 0 |
| Failed sign-ins to Redis (`AuthenticationFailures`), and commands refused (`CommandAuthorizationFailures`) | 0 | 0 |
| Redis errors in the task's log (`WRONGPASS`, `NOAUTH`, `NOPERM`, a connection error, a traceback) | 0 | 0 |
| The connections that were open | Not read: the tasks were replaced. The keys Redis held were kept. | 14 before, during and after (ElastiCache's own among them), none new, and the commands kept their rate. So the task's connections stayed open and went on working, which with `default` closed means they were signed in as `openwebui` (inferred, not read). |
| Log lines holding a Redis URL with the password | 0 | 0, over all the log group keeps |
| Replaced | The task definition's revision, nothing else. | Nothing. |

A task started after `default` was closed was read as well (the service's
tasks were replaced with `aws ecs update-service --force-new-deployment`):
it opened 4 connections, with no failed sign-in, no refused command and
no Redis error in its log, and the commands kept their rate, so its
connections signed in. The service was steady 10 min 1 s after the call,
with no 5xx.

So with one task and next to no traffic, neither deploy cost the
application anything that these measures show. The zeros of 5xx are from
about one request a minute and are weak evidence for a deployment under
load.

Not measured: a two-node group (`redisFailover=on`); a Redis version
other than 7.1; load during a step, and a signed-in person's chat during
one; whether Open WebUI's Redis client connects again after Redis closes
a connection (by the count above, Redis closed none at `required`);
more than one task; Open WebUI on the steps down and on a new password.

### Network: NAT gateways and VPC endpoints

One setting of the Network stack, given like the data layer's: a key of
`infra/deploy.config.json` (`devNatGateways`, `prodNatGateways` for a
deployment made with `--environment`), or `-c natGateways=1` with bare CDK.
There is no `deploy.sh` flag, and a value the setting does not take stops
the synthesis.

| Setting | Default | Values | What it does |
|---|---|---|---|
| `natGateways` | `2` | `1`, `2` | The number of NAT gateways. `2` is one in each of the two Availability Zones. With `1` the gateway is in the first zone and the private subnet of the second zone routes to it. |

Everything the tasks send outside the VPC, except to the services in the
endpoint table below, leaves through a NAT gateway: the pull of the Open WebUI
image from its registry, inference and model listing (the AgentCore gateway and
`bedrock-mantle`), the Cognito endpoints the sign-in uses, with metering the
filter's usage events and its read of the user's balance (EventBridge and
DynamoDB), and whatever the application downloads or an operator connects it
to. `0` is refused for that reason.

- **What one gateway saves.** A NAT gateway is billed for each hour it exists
  and for each GB it processes. In `us-east-1` the AWS Price List gave
  $0.045 an hour and $0.045 a GB on 2026-12-09: $32.85 for a 730-hour month
  for each gateway, so $65.70 with two and $32.85 with one, before data. The
  data charge follows the traffic, not the number of gateways. With one
  gateway, what the second zone's tasks send through it also crosses a zone
  boundary, billed as regional data transfer ($0.01 a GB in each direction).
- **What one gateway costs in availability.** With two, a zone that fails
  takes only its own gateway with it, and the tasks of the other zone keep
  their way out. With one, a failure of the first zone, or of the gateway
  itself, leaves the tasks of both zones without one: the application still
  answers and still reaches Aurora, Redis and the services in the table below,
  but no model answers, nobody new can sign in, no usage event of the
  metering filter is sent, and a task that starts cannot pull its image,
  until the zone is back. Suited to a deployment that can
  be down for that long.
- **Changing it on a running deployment.** The VPC, the subnets and the first
  gateway stay. Going from `2` to `1`, CloudFormation points the second private
  subnet's default route at the first gateway, then deletes the second gateway
  and releases its Elastic IP address; from `1` to `2` it creates them and
  moves the route back. In both directions the connections open from tasks in
  the second zone to anything reached through NAT are cut when the route moves
  (a model answer that is streaming among them), and those tasks then leave
  from another public address: an allow list elsewhere that names the old
  address needs the new one. Neither direction has been tried on a running
  deployment.

The VPC's endpoints, and what uses each:

| Endpoint | Type | Used by |
|---|---|---|
| `com.amazonaws.<region>.s3` | Gateway | The application's uploads, the pipe, the metering filter and their installers that the container downloads at start, and the layers of an image pulled from Amazon ECR. |
| `com.amazonaws.<region>.ecr.api` | Interface | The pull of the GuardDuty security agent, where the account has Runtime Monitoring on ([Amazon GuardDuty Runtime Monitoring](#amazon-guardduty-runtime-monitoring)). |
| `com.amazonaws.<region>.ecr.dkr` | Interface | The same pull: the first is the Amazon ECR API, this one the registry. |
| `com.amazonaws.<region>.logs` | Interface | The container's log stream. |
| `com.amazonaws.<region>.secretsmanager` | Interface | The secrets the task definition names, read at each task start. |

A gateway endpoint has no charge. An interface endpoint is billed for each
hour in each Availability Zone it is in and for each GB: $0.01 an hour and
$0.01 a GB in `us-east-1` on 2026-12-09, so $14.60 for a 730-hour month for
each of the four in two zones, $58.40 together, before data. The two Amazon
ECR endpoints carry nothing in an account without Runtime Monitoring, unless
`openWebuiImage` names an Amazon ECR repository of the deployment's Region
(the task execution role then also needs a pull on that repository, which
the sample does not grant).

Read the prices for your Region and date before you rely on these figures:

```bash
aws pricing get-products --region us-east-1 --service-code AmazonEC2 \
  --filters Type=TERM_MATCH,Field=regionCode,Value=us-east-1 \
            Type=TERM_MATCH,Field=productFamily,Value="NAT Gateway"
aws pricing get-products --region us-east-1 --service-code AmazonVPC \
  --filters Type=TERM_MATCH,Field=regionCode,Value=us-east-1 \
            Type=TERM_MATCH,Field=productFamily,Value=VpcEndpoint
```

**There is no Amazon Bedrock Runtime endpoint.** Earlier versions of the
sample created one (`com.amazonaws.<region>.bedrock-runtime`), and nothing
the sample configures calls that service: inference goes to the AgentCore
gateway, the pipe lists models on `bedrock-mantle`, neither host is served by
that endpoint, and the task role allows no `bedrock:` action. A redeploy of a
deployment that has the endpoint deletes it and its security group, which
ends its hourly charge. If you connected the application to Bedrock Runtime
yourself ([Additional providers](#additional-providers)), those calls are cut
once when the endpoint goes: connections open through it are closed, and a
name already resolved to the endpoint's addresses fails until the resolver's
answer expires. After that they go through a NAT gateway, at its rate for each
GB instead of the endpoint's.

### Stacks: termination protection

One setting for all the stacks of a deployment, given like the data layer's:
a key of `infra/deploy.config.json` (`devTerminationProtection`,
`prodTerminationProtection` for a deployment made with `--environment`), or
`-c terminationProtection=on` with bare CDK. There is no `deploy.sh` flag, and
a value the setting does not take stops the synthesis.

| Setting | Default | Values | What it does |
|---|---|---|---|
| `terminationProtection` | `off` | `on`, `off` | `on` turns on CloudFormation's termination protection for every stack of the deployment, the Metering stack included. CloudFormation then refuses to delete the stack until the protection is turned off. |

- **What it covers.** The deletion of a stack: `cdk destroy`, `aws
  cloudformation delete-stack`, the console. It does not stop an update, and
  an update can still replace or remove a resource. The stores a deployment
  cannot rebuild have protection of their own
  ([Data protection and retention](#data-protection-and-retention)).
- **It follows each deploy.** `cdk deploy` makes every stack it deploys match
  the setting, also when nothing else of the stack changed: a deploy with
  `on` protects the stacks of a deployment that exists, with no resource
  touched, and a deploy without the setting takes the protection off again.
  Keep it in `infra/deploy.config.json`, where every run reads it. The
  role that deploys needs `cloudformation:UpdateTerminationProtection`; the
  deploy role of the default CDK bootstrap has it, a customised one may not.
- **Off by default**, so that a deployment made to try the sample out is
  removed as [Cleanup](#cleanup) says. Before a protected deployment can be
  removed, turn the protection off, as Cleanup shows.
- **A first deploy that fails.** A stack whose creation fails stays in
  `ROLLBACK_COMPLETE` or `ROLLBACK_FAILED` with the protection on, and has to
  be deleted before the next attempt: turn the protection off for that stack
  (`aws cloudformation update-termination-protection
  --no-enable-termination-protection --stack-name <stack>`), then delete it.
  To avoid that, add the key only after the first `./deploy.sh` run has
  succeeded, and run it again.

### 4. Review registration and groups

Self-registration is a deployment setting and is off by default: the Cognito
pool accepts only accounts an administrator creates, and Managed Login shows no
sign-up link. The pool creates `admin`, `user`, `power-users`, and
`basic-users` groups, and the application permits the configured role groups.

The gateway checks the groups too. Its authorizer refuses a token whose
`cognito:groups` claim holds none of the application's role groups
(`OAUTH_ALLOWED_ROLES` in
[`config/app-settings.json`](../config/app-settings.json): the list the
application takes a role from), with HTTP 403 and `insufficient_scope`. The
application's role and the gateway's check are two things. The role is what
the application keeps in its database; the check reads the groups in the
token of each model request. So an account that has a role in the application
and is in no permitted group opens the application, with its chats, files and
knowledge, and gets no model. The first account of a new deployment is that
case: the application makes it an administrator whatever its groups, and the
gateway gives it no model until it is in `admin`. So is an account an
administrator gives a role inside the application without putting it in a
group.

To let people register their own account, add `--self-signup` to every full
deploy (or set `SELF_SIGNUP=on` in `.env`; bare CDK: `-c selfSignUp=on`). A
deploy without it closes registration again. An account with the role `user`
or `admin` can upload a PDF, which the task parses itself
([Select the upstream image behavior](#2-select-the-upstream-image-behavior)).
With the default role `pending` a registered account cannot; with a default
role of `user`, everyone who registers can.

The Compute stack sets `DEFAULT_USER_ROLE=pending` in the task definition
(`operatorDefaults` in [`config/app-settings.json`](../config/app-settings.json))
unless `.env` or `appEnv` gives that setting a value of its own (an empty one
does not count), and it reads roles
from the Cognito groups. The intent is that a registered account has no access
until an administrator adds it to a permitted group. What Open WebUI does with
these settings, read in its source at v0.11.3 and v0.13.5 (`config.py`,
`models/config.py`, `utils/oauth.py`, `utils/auth.py`):

- **The default role is a stored setting.** The application copies
  `DEFAULT_USER_ROLE` into its database the first time it starts on a database
  that holds no value for it. From then on it uses the stored value, which an
  administrator can change in the application's admin settings (the default
  user role); a later change of the task's value does not replace it. The
  stack's `pending` therefore decides a new deployment. On an existing one,
  read the setting in the application.
- **In no group:** an account's first sign-in creates it with the default
  role. With `pending` it reaches only the "pending" page. The exception is
  the first account of a new deployment, which the application makes an
  administrator whatever its groups (see below).
- **In a permitted group:** the role is set from the groups at every sign-in
  (`admin` for an administrator group, `user` for the others), over any role
  given inside the application.
- **In groups of which none is permitted:** sign-in is refused. That is the
  case of an account that signs in through an identity provider
  (`appClientIdentityProviders`, below): Cognito's documentation says it adds
  each such account to a group it creates for the provider, named
  `<user pool ID>_<provider name>`, so outside the permitted groups the
  account is refused at sign-in, not given the default role.
- **Taken out of every group:** an account that already exists keeps the role
  it has at its next sign-in. It keeps the application, not the models: the
  gateway refuses its token (above).

**Taking access away needs two steps**, because the application checks each
request against its own session token and the role in its database, and does
not ask Cognito again. The token is valid for `JWT_EXPIRES_IN`, four weeks by
default in Open WebUI (a stored setting like the default role); the sample
does not set it.

1. In Cognito, disable the user or remove it from the permitted groups. This
   stops a later sign-in from giving the role back, and by itself it ends the
   account's model access within 60 minutes: the life of the app client's
   access token, which is Cognito's default (the sample sets none). A token
   the session already holds passes the gateway until it expires. After a
   removal the refreshed token carries no permitted group and the gateway
   refuses it; a disabled user's refresh is refused by Cognito. Put back in a
   permitted group, the account gets its models back at the next refresh,
   with no new sign-in. Step 1 does not end the application session that is open:
   chats, files and knowledge stay reachable, with the role the account has,
   until the session's token expires.
2. In the application, set the account's role to `pending` or delete the
   account. This ends its access at once, open sessions included. Alone it
   does not last: while the account is in a permitted group, its next sign-in
   sets the role from the groups again.

Verify that behaviour on the Open WebUI version you run, the refresh of step
1 included (it was measured at Cognito's API, not where Open WebUI
refreshes), and decide whether open registration is acceptable before
exposing the URL.

The gateway's check is the deployment setting `gatewayGroupCheck`, on by
default. `./deploy.sh --no-gateway-group-check` (or `GATEWAY_GROUP_CHECK=off`
in `.env`; bare CDK: `-c gatewayGroupCheck=off`; in
`infra/deploy.config.json` the key `gatewayGroupCheck`, or
`devGatewayGroupCheck`/`prodGatewayGroupCheck` for a deployment made with
`--environment`) turns it off. Off gives up what this section says of the
gateway: every token of the application's app client then gets models
whatever its groups, step 1 ends no model access before step 2, and the
group line is held by the application's role alone. With the check on, a
`DEFAULT_USER_ROLE` of `user` or `admin` stops the deploy: new accounts would
open the application in no group and get no model. Drop the value, or turn
the check off. A group name the gateway cannot match (anything outside
letters, digits and `_ . : / -`) stops it too. The Claude pipe's
`SIGV4_FALLBACK` valve (off by default) calls Bedrock with the task's role
and not through the gateway, so it goes round this check as it goes round
the gateway's other controls.

The first administrator is made by the operator, not by registering first:
create the operator's account and add it to `admin` before its first
application session ([Establish an administrator](#2-establish-an-administrator)).
Do not rely on upstream first-user promotion as the role-management plan, and
with `--self-signup` do not expose the URL before that administrator exists.

Two settings of the pool's own directory, given like the data layer's: a key
of `infra/deploy.config.json` (`devPasswordMinLength`, `prodMfa`, … for a
deployment made with `--environment`), or `-c passwordMinLength=12 -c
mfa=required` with bare CDK. There is no `deploy.sh` flag, and a value the
setting does not take stops the synthesis. Neither given, the pool is as it
was.

| Setting | Default | Values | What it does |
|---|---|---|---|
| `passwordMinLength` | `8` | `8` to `99`; with metering on or `servedCheck=on`, to `24` | The least number of characters of a password. The other rules stay: a lower-case letter, an upper-case letter and a digit. |
| `mfa` | `optional` | `optional`, `required`; with metering on or `servedCheck=on`, `optional` only | `optional`: a person may add an authenticator app (TOTP) as a second factor. `required`: every person signs in with one. |

Know what each does to a pool that has people in it before you change it:

- **`mfa=required`** asks every person of the pool's own directory who has no
  authenticator app registered to set one up at their next sign-in through
  Managed Login, before they get in (Amazon Cognito Developer Guide, "Adding
  MFA to a user pool"). Tell them first. A person who signs in through an
  identity provider is not asked by the pool: their second factor is the
  provider's. An account that signs in with a password alone and no person
  (a script of yours that calls the pool) is refused from then on.
- **`passwordMinLength`** is the rule for a password as it is set: at
  registration, when an administrator creates the account, and at a change
  or reset. Cognito's documentation states it so ("All users must sign up or
  be created with a password whose length is greater than or equal to this
  value") and does not say what happens at the sign-in of an account whose
  password is shorter than a new minimum. So the default stays `8`; if you
  raise it on a pool with people in it, try the sign-in of an existing
  account in a test deployment first.
- **With metering on**, the module's canaries sign in to the pool with a
  password of 24 characters and nothing else, so `mfa=required` and a
  minimum above `24` are refused at synthesis. The same holds with
  `servedCheck=on`, for the user of [the served check](#the-served-check).

People sign in to the application through one app client of the pool,
`open-webui-app`, and by default that client offers the pool's own directory
alone: an e-mail address and a password. Where the pool has an identity
provider of your organization (OIDC, SAML or social), the setting
`appClientIdentityProviders` names the providers that client offers: a JSON
list of names, in which `COGNITO` is the pool's own directory and any other
name is the provider's name in the pool, for example
`["COGNITO","MyProvider"]`. The sample creates no provider: make it in the
pool first (Cognito console, or your own template), because a name that is
not in the pool fails the Auth stack's update. A new deployment has no pool
yet, so its first deploy goes without the setting. Name every provider the
client should keep: CloudFormation writes the whole list whenever a deploy
changes the client, so one that was enabled on the client by hand and is not
in the list is removed, and sign-in through it stops. The setting has no
`deploy.sh` flag: give it as a key of `infra/deploy.config.json`
(`devAppClientIdentityProviders`, `prodAppClientIdentityProviders` for a
deployment made with `--environment`) or, with bare CDK, as context
(`-c appClientIdentityProviders='["COGNITO","MyProvider"]'`). A value that is
not a list of distinct names stops the synthesis. Know these before you set
it:

- **Accounts.** Whoever the provider authenticates gets an account in the
  pool at their first sign-in, with self-registration off too: "an
  administrator creates each account" then holds for the pool's own directory
  only. Such an account is in none of the role groups, so it has no access to
  the application until an administrator adds it to one.
- **E-mail.** The pool requires an e-mail address and the application names
  people by it, so the provider must map one (the provider's attribute
  mapping, in the pool). The application joins accounts that have the same
  address: use a provider whose addresses you trust.
- **Without `COGNITO` in the list**, Managed Login for the application offers
  the provider only, and an account of the pool's own directory, the first
  administrator's included, no longer signs in to the application: put an
  account that comes through the provider into `admin` first. The metering
  console has an app client of its own, which this setting does not change
  and which offers the pool's own directory alone.

A tool that runs in a terminal on a person's own machine cannot sign in
through `open-webui-app`: that client has a secret, which the application
keeps, and its one callback is the application's address. Where such a tool
needs a token of the pool (for a service of yours that trusts the pool, the
sample itself has none), the setting `commandLineClientPort` makes a second
app client, `open-webui-cli`. Its value is the port the tool listens on, from
`1024` to `65535`; the client's one callback is
`http://localhost:<port>/callback`. The setting has no `deploy.sh` flag: give
it as a key of `infra/deploy.config.json` (`devCommandLineClientPort`,
`prodCommandLineClientPort` for a deployment made with `--environment`) or as
context (`-c commandLineClientPort=8976`). The Auth stack's outputs
`CommandLineClientId` and `CommandLineClientCallbackUrl` give the tool what
it needs. Unset, there is no such client. It needs
`appClientIdentityProviders`, so like that setting it comes after the first
deploy, once the provider is in the pool. What the client is, and is not:

- **No secret, and the authorization code grant alone.** The tool opens the
  browser at the pool's `/oauth2/authorize` with a PKCE challenge and
  exchanges the code at `/oauth2/token` with the verifier. An app client has
  no property that requires PKCE, so a tool that leaves it out is not
  refused: use one that sends it.
- **`localhost`, by name.** Cognito takes a callback without TLS for
  `localhost` only, so the callback names the host and not `127.0.0.1`. A
  browser may resolve the name to `::1`: a tool that listens on `127.0.0.1`
  alone can miss the answer.
- **Your identity provider only.** The client offers the providers of
  `appClientIdentityProviders` and never the pool's own directory: the
  setting is refused when that list is not given or names `COGNITO`. A client
  without a secret can be used by anyone who knows its id, and the sample
  puts no password form behind one. It also has no sign-in through the API:
  no SRP, no password and no administrator flow, only the refresh of a token
  it issued.
- **Accounts.** As with the application's client, whoever the provider
  authenticates gets an account in the pool at their first sign-in, here
  without ever opening the application. Such an account is in none of the
  role groups.
- **What its tokens carry.** The one scope is `openid`. Without
  `aws.cognito.signin.user.admin` the access token cannot read or change the
  person's account in the pool. It lasts 60 minutes, and so does the ID token
  issued with it, which carries the person's attributes as the pool has
  them (the address among them). The refresh token lasts one day and can be
  revoked (`/oauth2/revoke`); the person then signs in again. A service that
  checks only a token's signature still takes an access token issued before
  the revocation until it expires.
- **No way into the sample's own gateway.** The inference gateway's
  authorizer lists the application's client and the clients of the
  deployment's own checks, not this one, so a token of `open-webui-cli` gets
  no model there. Which service accepts it is yours to set, on that service.
- **Its pages are Cognito's own.** The stack gives the client a Managed
  Login style of Cognito's values, as the application's client has, so the
  pool has a page to show for it (an error, for one). Have the tool name
  the provider on the authorize request (`identity_provider=<name>`), which
  asks the pool to send the browser straight to the provider. Neither that
  request nor one that names no provider was tried on this client for this
  sample: try the sign-in once before people depend on it.

Another port is an update of the same client: its id and the tokens it
issued stay. To take the client away, remove the setting and deploy:
CloudFormation deletes it, and its refresh tokens stop working. An access
token it issued before stays valid until it expires, 60 minutes at most, for
a service that checks the token's signature and not the client.

A deployment made before this setting existed has registration open. Its next
deploy closes it unless `--self-signup` is passed; the pool is updated in
place and confirmed accounts keep working. With metering on, the same deploy
changes the canary's app client in place (same client id, same canary users) to
the single sign-in flow the canary functions use; nothing else may sign in
through that client afterwards. The Gateway stack updates before the Metering
stack, so a canary run in between can fail once. Sessions issued earlier
through a client last until their tokens expire. An operator can run
`aws cognito-idp admin-user-global-sign-out` for the user: it ends the refresh
of that user's sessions. An access token already issued is still accepted
until it expires (the canary client's lasts 60 minutes).

## Deploy

### Interactive

```bash
./deploy.sh --image-latest   # the first deploy names the image (step 2)
./deploy.sh                  # later deploys keep the pinned image
```

### Non-interactive

```bash
./deploy.sh \
  --profile YOUR_PROFILE \
  --region us-east-1 \
  --yes
```

Add `--image-latest` or `--image` on the first deploy, as above.

For the opt-in module:

```bash
./deploy.sh --metering \
  --profile YOUR_PROFILE \
  --region us-east-1 \
  --yes
```

The script runs `cdk bootstrap` only when the account and region need it. It
reads one value, the SSM parameter `/cdk-bootstrap/hnb659fds/version` (the
bootstrap version every stack checks at deploy; `hnb659fds` is CDK's default
qualifier), and compares it with the version in the bootstrap template of the
CDK CLI pinned in `infra/package-lock.json`. At that version or above nothing
is run. The script bootstraps when the value is below it, absent or cannot be
read (`ssm:GetParameter`), and when the CLI names no version. `--bootstrap`
runs `cdk bootstrap` whatever the read says, for instance to restore the
default bootstrap resources. `--skip-bootstrap` neither reads nor runs it: use
it when the bootstrap is managed elsewhere (a customised template, another
team's pipeline). With a qualifier of your own, set
`@aws-cdk/core:bootstrapQualifier` in the `context` of `infra/cdk.json`: the
stacks, `cdk bootstrap` and the script's read then all use that qualifier.
The script gives `cdk bootstrap` an empty `--app`, so that the CDK CLI does
not build the stacks for it: a first deployment is bootstrapped before it has
an address or an image. To bootstrap by hand in `infra/`, do the same
(`npx cdk bootstrap aws://ACCOUNT/REGION --app ""`): without it the CLI builds
the application first and, on a first deployment, stops at
`No application address`.
Before any of this the script reads the Region's VPC Block Public Access and
stops when it is on and neither the deployment's private subnets nor its VPC
are excluded;
`--network-only` and `--ignore-vpc-block-public-access` belong to that case:
[VPC Block Public Access](#vpc-block-public-access).
`--environment dev` (or `prod`) deploys the `OpenWebUI-Dev-*`
(`OpenWebUI-Prod-*`) stacks, whose resources carry the environment's name, so
that two deployments can share an account and region.

### What the script does

The supported script:

1. validates local tools, AWS credentials, account, and configuration, and
   reads the Region's [VPC Block Public Access](#vpc-block-public-access):
   where it is on and neither the deployment's private subnets nor its VPC
   are excluded, the script stops here, before it has written or created
   anything;
2. checks the application settings in `.env` and keeps them in
   `infra/deploy.config.json`;
3. installs the CDK dependencies as `infra/package-lock.json` names them
   (`npm ci`);
4. bootstraps the target account/region when its bootstrap version is
   absent, unreadable or below the pinned CDK CLI's, or always with
   `--bootstrap`, or never with `--skip-bootstrap`, and optionally builds the
   metering console;
5. when the model refresher is on, vendors the SDK packages its asset needs,
   by running `scripts/vendor-gateway-packages.sh --refresher`: from the
   directory's `requirements.txt` (exact versions with hashes), and again
   whenever that file has changed since the last run;
6. pins the Open WebUI image to a digest and keeps it in
   `infra/deploy.config.json`;
7. finds the application's address (below); and
8. runs `cdk deploy --all` with the selected feature/sizing contexts and
   prints the stacks' outputs from the file `cdk deploy` wrote. With
   `--network-only` it deploys `OpenWebUI-Network` in place of `--all`, prints
   the VPC's id and its private subnets' ids, and ends: no second run follows.

The script ends there. It makes no call to AWS after `cdk deploy`: the task
definition, the app client and the service are what CloudFormation deployed.

**The application's address.** The app client's callback must name the
address people use, and the Auth stack deploys before the distribution exists,
so the address is an input to the deploy:

- With a custom domain (`--domain`), the domain is the address: one
  `cdk deploy`.
- Without one, the address is the distribution's own name. The script reads
  it once from the Compute stack of an existing deployment and keeps it in
  `infra/deploy.config.json` (`appHost`): one `cdk deploy`.
- A new deployment without a domain has no address yet. Its first
  `cdk deploy` creates the distribution, with a placeholder callback on the
  app client; the script then runs `cdk deploy` a second time with the
  distribution's name. Sign-in works after the second run. The Auth stack's
  `AppCallbackUrl` output shows which callback is deployed.

If the saved address is not the distribution's name, the script says so at the
end and prints the command that corrects it (`--app-host`).

With `--environment dev` or `prod` the script keeps that deployment's values
under keys of their own in `infra/deploy.config.json` (`devAppHost`,
`devOpenWebuiImage`, `devAppEnv`, `devDomainName`, `devCertificateArn`, and the
same with `prod`). A named environment does not take the default deployment's
image, address or domain from the file: each deployment is given its own.

The Cognito app-client secret needs no step: a function of the Auth stack
makes it and stores it in Secrets Manager as `open-webui/app-client-secret`
(`open-webui/<environment>-app-client-secret` when an environment is set) and
the task definition reads it from there
([The app client's secret](#the-app-clients-secret)). The Compute stack holds
no copy of it: the earlier `open-webui/cognito-client-secret` and the execution role's
read of it are gone. A deployment whose service still runs a task definition
that names that secret takes one step first:
[From a deployment that an earlier `deploy.sh` made](#from-a-deployment-that-an-earlier-deploysh-made).

A bare `npx cdk deploy --all` deploys the same stacks when it is given the
same input: `-c openWebuiImage=<digest>` and, without a custom domain,
`-c appHost=<the distribution's name>` (or `-c appHostPending=true` for the
first run of a new deployment), after the preparation steps 4 and 5. Step 5
applies only with `-c enableModelRefresh=true`. It is one command, from the
repository root; it needs Python 3 with pip and the package index, no AWS
credentials, and makes no AWS call:

```bash
scripts/vendor-gateway-packages.sh --refresher   # with -c enableModelRefresh=true
```

Synthesis refuses to run without an image digest or without an address, and
refuses a custom domain that has no certificate. With the model refresher
on, it also refuses to package `gateway/refresher` when that command has not
installed the directory's current `requirements.txt`: the packages are not in
git, and a function deployed without them fails only when it runs. The
message names the command.

### Stack graph

The base application has five stacks; metering adds a sixth:

| Stack | Depends on | Purpose |
|---|---|---|
| `OpenWebUI-Network` | — | VPC, subnets, NAT, endpoints, security groups |
| `OpenWebUI-Data` | Network | Aurora, Redis, upload bucket |
| `OpenWebUI-Auth` | — | Cognito user pool/client/domain/groups, app-client secret and the function that sets it |
| `OpenWebUI-Gateway` | Auth | AgentCore gateway, interceptor, target, optional model refresh |
| `OpenWebUI-Metering` | Gateway | Optional table, settlement/recovery/pricing/assurance, API, console |
| `OpenWebUI-Compute` | Data, Auth, Gateway, and Metering when enabled; also consumes Network resources | Fargate, internal ALB, CloudFront, application secrets/runtime wiring |

CDK can deploy independent branches concurrently. Do not describe this graph as
one fixed linear stack order.

## Validate

### 1. Confirm stack state and outputs

```bash
aws cloudformation describe-stacks \
  --stack-name OpenWebUI-Compute \
  --profile YOUR_PROFILE --region us-east-1 \
  --query "Stacks[0].{Status:StackStatus,AppUrl:Outputs[?OutputKey=='AppUrl']|[0].OutputValue,Image:Outputs[?OutputKey=='AppImageUri']|[0].OutputValue}"
```

Expect a complete status, an HTTPS application URL, and the selected image
reference. With metering enabled, also inspect:

```bash
aws cloudformation describe-stacks \
  --stack-name OpenWebUI-Metering \
  --profile YOUR_PROFILE --region us-east-1 \
  --query "Stacks[0].{Status:StackStatus,Console:Outputs[?OutputKey=='ConsoleUrl']|[0].OutputValue,Api:Outputs[?OutputKey=='AdminApiUrl']|[0].OutputValue}"
```

Do not publish these deployment-specific URLs or identifiers in screenshots.

### 2. Establish an administrator

With self-registration off (the default), create the operator's account in the
Cognito console or with the CLI. Cognito emails a temporary password that is
replaced at the first sign-in:

```bash
aws cognito-idp admin-create-user \
  --user-pool-id YOUR_USER_POOL_ID \
  --username operator@example.com \
  --user-attributes Name=email,Value=operator@example.com Name=email_verified,Value=true \
  --desired-delivery-mediums EMAIL \
  --profile YOUR_PROFILE --region us-east-1
```

Create every other account the same way, or deploy with `--self-signup` and
let people register. Then add the operator to the `admin` Cognito group:

```bash
aws cognito-idp admin-add-user-to-group \
  --user-pool-id YOUR_USER_POOL_ID \
  --username operator@example.com \
  --group-name admin \
  --profile YOUR_PROFILE --region us-east-1
```

Sign out and back in after changing groups so the new access token carries the
claim. Until the operator is in `admin`, the account can be an administrator
in the application (the first account is) and still get no model: the gateway
answers a token in no permitted group with 403 `insufficient_scope`
([Review registration and groups](#4-review-registration-and-groups)).

### 3. Confirm runtime seeding

The seeder waits for Open WebUI's schema and runs in the background during task
startup. It does not wait for an admin login. Check recent application logs:

```bash
aws logs tail /ecs/open-webui \
  --since 15m \
  --profile YOUR_PROFILE --region us-east-1
```

Confirm it installed/refreshed the Claude pipe and native `gw`/`gwr`
connections, and that a line of it names `store`
([Data protection and retention](#gwr-store)). An application health check
alone does not prove the integrations seeded.

### 4. Walk all three lanes

In the browser:

1. complete Cognito sign-in;
2. confirm Chat Completions, Responses, and Claude entries appear as expected
   for the current region/account;
3. send one non-sensitive test prompt through a model in each non-empty lane;
4. verify streaming and final usage presentation where available; and
5. inspect gateway/interceptor and ECS logs for errors.

A populated model dropdown is not sufficient proof of invocation. Conversely,
a legitimately empty regional Claude catalog is not necessarily a pipe defect.

### 5. Validate metering separately

If enabled, follow [`METERING.md#enable-and-validate`](METERING.md#enable-and-validate).
In particular, run the first pricing refresh before relying on USD limits and
understand that the capture canary begins at EventBridge rather than at the Open
WebUI filter. The served canary sends one small request an hour to a model on
each of its lanes (`servedCanaryLanes`; two open-weight models by default) and
reports Failure for a lane whose model the account cannot call:
[`METERING.md#the-served-canary`](METERING.md#the-served-canary). A deployment
without metering gets the same question asked by the opt-in
[served check](#the-served-check).

## Post-deployment configuration

### Model access control

Cognito groups synchronize to Open WebUI groups on login. Use stock Open WebUI
model visibility under **Workspace → Models** to decide which groups can see
which models. Group membership is managed in Cognito; model visibility is
managed in Open WebUI.

The gateway capability filter answers “which API lane can advertise this model
according to the snapshot.” It is not authorization policy and does not replace
Open WebUI visibility controls.

### Custom domain and DNS

The stack can attach a custom domain/certificate to CloudFront, but it does not
create Route 53 records. Create the appropriate DNS record after deployment.
The app client's callback and sign-out addresses name the domain from the same
deploy; there is nothing to reconcile afterwards.

### Additional providers

Open WebUI can be configured for other OpenAI-compatible endpoints through
`.env`, but those providers are outside this sample's AgentCore identity,
capability, metering, and pricing contract. Do not imply the Bedrock governance
module automatically covers them.

## Security boundaries

### Network

- CloudFront is the public entry point and redirects viewers to HTTPS.
- The ALB is internal and ingress is limited to the CloudFront origin-facing
  managed prefix list: that is the only inbound rule on its security group.
- The application's distribution adds the AWS managed security response
  headers: `Strict-Transport-Security` (one year), `X-Content-Type-Options:
  nosniff`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy:
  strict-origin-when-cross-origin` and `X-XSS-Protection: 1; mode=block`.
  Except for `nosniff`, a header the
  application sends itself is kept. It adds no `Content-Security-Policy`; set
  one in the application if you need it.
- With a custom domain the distribution's security policy is `TLSv1.2_2021`
  (TLS 1.2 and 1.3). On its own `cloudfront.net` name CloudFront sets the
  policy, which admits older TLS versions, and it cannot be changed: use a
  custom domain where a TLS floor is a requirement.
- AWS WAF is not on the distribution unless the deployment asks for it
  ([Web ACL](#web-acl-aws-waf)).
- CloudFront's VPC-origin policy is HTTP-only; the ALB listener is HTTP/80 and
  targets the task on HTTP/8080.
- Fargate, Aurora, and Redis use private-with-egress subnets.
- The tasks reach Amazon S3, Amazon ECR, CloudWatch Logs and Secrets Manager
  through VPC endpoints and everything else through a NAT gateway
  ([Network](#network-nat-gateways-and-vpc-endpoints)): the AgentCore gateway,
  `bedrock-mantle`, Cognito and the image registry are reached over the
  internet.
- CloudFront caching is disabled for the application behavior.

If end-to-end TLS or no-internet-egress is a requirement, change and review the
architecture rather than describing the default as compliant.

### Identity and permissions

- Cognito Managed Login and authorization code flow provide user sessions.
- AgentCore validates the user's access token; the gateway IAM role invokes
  Mantle. The token must come from this deployment's pool through one of the
  gateway's app clients and, with the group check on (the default), hold one
  of the application's role groups in `cognito:groups` (or the group of the
  metering canaries or of the served check, where the deployment has them):
  an account in no permitted group is answered 403 `insufficient_scope`
  ([Review registration and groups](#4-review-registration-and-groups)). With
  `gatewayGroupCheck=off` the app client alone decides.
- These five roles are each allowed the `bedrock-mantle` actions they
  call, on the account's Mantle projects in the Region they call
  (`arn:<partition>:bedrock-mantle:<region>:<account>:project/*`), and none
  holds a `bedrock-mantle` action through a wildcard:

  | Role | Actions |
  |---|---|
  | Gateway execution role | `ListModels`, `CreateInference` |
  | Model refresher (`enableModelRefresh=true`) | `ListModels`, `CreateInference` |
  | Pricing refresher (metering module) | `ListModels` |
  | Projects provisioner (metering module) | `ListProjects`, `ListTagsForResource`, `CreateProject`, `TagResource`, `ArchiveProject` |
  | Fargate task role | `ListModels` |

  The two tag actions belong to the provisioner's own calls: Mantle evaluates
  `ListTagsForResource` when projects are listed and `TagResource` when one
  is created with tags. The task role's one Mantle call is the Claude
  pipe's model list (`GET /v1/models`, signed with the task role, because
  Open WebUI asks a pipe for its models with no user in the request). An
  earlier deployment held `bedrock-mantle:*` on `*` in the first four roles
  and `bedrock-mantle:Get*`, `bedrock-mantle:List*` and
  `bedrock-mantle:CallWithBearerToken` on `*` in the task role; an update
  narrows them in place. If you have added a Mantle call to one of these
  functions or to the container, add its action to the role's statement in
  `infra/lib/gateway-stack.ts`, `infra/lib/metering-stack.ts` or
  `infra/lib/compute-stack.ts`: a call the role is not allowed is refused
  at run time (403 `access_denied`, naming the action), not at deployment.
  That holds for the Claude pipe's `SIGV4_FALLBACK` valve: it sends
  inference with the task role, which is `bedrock-mantle:CreateInference`,
  and the task role is not given it (nor was it before this change), so a
  chat on that path is refused until you add the action to the task role's
  statement. The allow names the deployment's Region, which is the pipe's
  `MANTLE_REGION` valve as deployed: a valve changed to another Region (or
  emptied outside `us-east-1`, the pipe's own default) lists models there,
  which this role is refused, and the Claude lane shows a discovery error.
- With the metering module on, the gateway role also denies inference that
  names a service tier other than standard
  ([METERING.md](METERING.md#the-service-tier-a-request-is-forwarded-at)).
- The Fargate task role has scoped bucket/secret access plus the one Mantle
  action in the table above. It holds no CloudWatch Logs action: the
  container's output is written to the application's log group by the
  execution role (next item), and nothing in the container calls CloudWatch
  Logs. A deployment made
  before this gets the smaller policy on its next deploy. If you have added
  something to the container that writes to CloudWatch Logs with the task
  role, grant that role the actions it needs, on its log group, before you
  deploy.
- The Fargate task execution role reads the three secrets the task
  definition names (the app client's, the signing key and the database's;
  with `redisAccessControl` at `optional` or `required` also the Redis
  password) and no other, writes the container's log stream, and can pull the GuardDuty security agent from
  Amazon ECR
  ([Amazon GuardDuty Runtime Monitoring](#amazon-guardduty-runtime-monitoring)).
  It can pull from no repository of another name.
- AgentCore Policy and Bedrock Guardrails are not deployed by default.
- Cognito self-sign-up is off unless the deployment passes `--self-signup`.
- With metering, the admin API's access log holds, for each request, the
  subject of the caller's token and the address the request came from, for
  30 days ([Console and API](METERING.md#console-and-api)).
- With metering, the canary app client that the gateway also trusts offers only
  the administrative password flow: signing in through it takes
  `cognito-idp:AdminInitiateAuth` on the pool, which the canary functions hold.
  The canaries' users pass the group check through a group of their own,
  `metering-canary`, which is no role in the application and no cost-center
  group. Each canary puts its own user in it, so the canary functions also
  hold `cognito-idp:AdminAddUserToGroup` on the pool. Cognito authorizes that
  action on the pool and not on a group: those three roles could put any user
  of the pool in any of its groups, `admin` included, as they can already set
  any user's password.
- With `servedCheck=on`, the same holds for [the served check](#the-served-check)
  on a deployment with or without metering: its app client, which the gateway
  also trusts, offers only the administrative password flow; its user passes
  the group check through a group of its own, `served-check`; and its
  function's role holds `AdminGetUser`, `AdminCreateUser`,
  `AdminSetUserPassword`, `AdminAddUserToGroup` and `AdminInitiateAuth` on the
  pool, so that one role could set any user's password and put any user in
  any group. Leave the check off where no function should hold that.
- With metering, the console's app client, which the gateway does not trust,
  has no secret and names one flow, the refresh of a token it issued: a
  person signs in through it by Managed Login (authorization code with PKCE)
  and no other way ([Console and API](METERING.md#console-and-api)).

### Data protection and retention

Aurora, Redis, and S3 use encryption-at-rest settings in the stacks; Redis uses
TLS. Do not claim all connections are TLS: the documented CloudFront/ALB/task
hops are HTTP, and this stack does not explicitly add an Aurora SSL mode to the
application database URL.

The upload bucket has one bucket policy, which the Data stack owns: it
refuses every request that is not made over TLS and allows nothing. A
deployment made before this gets the policy on its next deploy, as a new
resource on the same bucket; the bucket and its objects are untouched. If
you have put a bucket policy on that bucket yourself, CloudFormation refuses
to create the stack's (`The bucket policy already exists on bucket ...`), the
Data stack's update rolls back and your policy stays: before you deploy, move
its statements into `infra/lib/data-stack.ts`
(`uploadBucket.addToResourcePolicy`) and delete the policy from the bucket.
The bucket stays when the Data stack is deleted; its policy does not, so the
bucket you keep then has none.

The application's distribution writes a CloudFront standard access log to a
private S3 bucket in the Compute stack (output `EdgeAccessLogBucket`, prefix
`cloudfront/`). Each record holds the viewer's address (and any
`X-Forwarded-For` it sent), the request path with its query string, the
referrer, the status and the user agent; no cookies and no request bodies.
The query string of the sign-in callback carries the one-time authorization
code. Objects expire after 90 days. Treat the bucket as personal data, and
decide who may read it.

<a id="gwr-store"></a>**Amazon Bedrock keeps a chat on the Responses lane
for 30 days unless the request says not to.** The connection `gwr` sends a
chat to the gateway's `/inference/v1/responses`, and the gateway's target
calls the Responses API on `bedrock-mantle`. AWS's pages
([How the Responses API stores conversation state](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-responses-api.html),
[Data retention](https://docs.aws.amazon.com/bedrock/latest/userguide/data-retention.html))
say what that API keeps, and the sample's maintainers measured it through a
gateway made as this sample makes it (below).

- **What is kept, where, how long.** `store` is `true` by default. Amazon
  Bedrock then keeps the response, its input and its output, for 30 days,
  in the deployment's own account, in the gateway's Region, in the Project
  the request ran in: `default`, or with the metering module the Project
  of the person's group. For a chat the input is the whole conversation so
  far.
- **Who can read one back.** A principal of the account that is allowed
  `bedrock-mantle:GetInference` on that Project, with
  `GET /v1/responses/{id}` on `bedrock-mantle`. Not a person who signs in
  here: the gateway answers a `GET` or a `DELETE` of
  `/inference/v1/responses/{id}` with 400 before the interceptor or a model
  is called, and its role is allowed `ListModels` and `CreateInference`
  only. Decide who in the account holds `bedrock-mantle:GetInference`.
- **What the sample does.** The seeder (`pipe/seed.py`) writes
  `store: false` as a custom parameter into Open WebUI's two sets of
  default request parameters: the one for chats (the configuration key
  `models.default_params`) and the one for the requests Open WebUI makes
  itself, such as titles, tags and follow-ups (`system_model.params`). A
  connection has no setting for a field of the request body (Open WebUI
  v0.14.0), so the defaults are the one place the sample can say it, and
  **every model of every connection of the deployment gets
  `store: false`**, `gw` too. The gateway and both interceptors pass the
  field on as it is given. The seeder adds `store` only where a set of
  defaults does not name it, and puts it back at the next start where it
  was taken out: to keep the stored responses, give `store` the value
  `true` there; to send none, the value `null`.
- **What the defaults do not reach** (read in Open WebUI's code at
  v0.14.0): the requests Open WebUI makes with neither set of defaults
  (among them memory, tool search, the emoji for a call, and the
  tool-choosing prompt of `legacy` function calling), and a call to Open
  WebUI's own OpenAI-compatible API by an API key. The Claude pipe sends
  named fields only, so `store` does not reach Anthropic Messages, which
  has no such field and keeps nothing this way. One side effect: with any
  parameter in `system_model.params`, Open WebUI no longer adds its own
  limit of 1,000 tokens to a title request.
- **The two ways it is stopped, and what each costs.**
  1. `store: false` on each request, which is what the sample's default
     does. It costs the sample nothing: Open WebUI sends the whole
     conversation at each turn and names no earlier response (the sample
     does not set `ENABLE_RESPONSES_API_STATEFUL`; do not set it with
     `store: false`, because a request that names a response sent with
     `store: false` is answered 404). It is a default, so a model's own
     parameters or a person's chat controls can say otherwise, and it does
     not promise that nothing is retained: the Data retention page says
     some models keep data for abuse detection, not readable by id.
  2. The account's data retention mode set to `none`
     (`PUT /v1/data_retention` on `bedrock-mantle`, the action
     `bedrock-mantle:PutAccountDataRetention`), or the same for one
     Project. It holds whatever a request says. It costs more: it is for
     every caller of `bedrock-mantle` in the account and Region (or the
     Project), a request with `store: true` is refused, and a model that
     requires retention is no longer available. `bedrock-runtime` has a
     setting of its own, which the sample's gateway does not use.
- **A deployment from before this default.** Its next start writes the
  default. Responses already sent stay for their 30 days, or until someone
  allowed `bedrock-mantle:DeleteInference` deletes them by id.
- **How it was measured** (2026-12-15, `us-east-1`, one model, a gateway
  made as this sample makes it without the metering module, with requests
  of the maintainers' own). A Responses request with no `store`: read back
  from `bedrock-mantle` by its id, 200. The same with `store: false`: 404,
  and a follow-up naming it as `previous_response_id`: 404. With
  `store: true`: 200. A `GET` and a `DELETE` of the response through the
  gateway: 400 each time, and the interceptor was not called. Chat
  Completions on `bedrock-mantle` took `store: false` from one model of
  each of nine providers. Not measured: other Regions.

  Two more measurements the same day, for the sample's own senders
  (below), neither with the one model or the gateway of the first.
  Straight at `bedrock-mantle`, with the refresher's request, each of the
  64 models the catalog listed: on both Chat Completions paths every one
  was answered with the same status with `store: false` as without it
  (46 models with 200 on a path); on the Responses paths 20 answered 200
  with `store: false`, and none of the others answered 200 without it
  (one was refused for its rate limit both ways and is not decided). And
  through a gateway with the metering module's interceptor, which writes
  the request body again: the served canary's two requests were answered
  200 with `store: false`, and the Responses one was then not there to
  read back (404). Not measured: a metering deployment with a project
  map.
- **Not covered by the default:** the requests Open WebUI makes with
  neither set of defaults (**What the defaults do not reach**, above). The two
  parts of the sample whose own requests a model answers are not reached
  by the default either, since they do not go through Open WebUI; each
  says `store: false` itself, on Chat Completions and on Responses, so
  nothing they send is kept this way. Neither sends a person's text.
  1. The metering module's served canary, once an hour on each lane it is
     given; its input is the one word `canary`.
  2. The scheduled model refresher, where it is turned on
     (`ENABLE_MODEL_REFRESH=true`, off by default), at each run (every 24
     hours unless `MODEL_REFRESH_RATE_HOURS` says otherwise): one request
     with the input `hi` to each model of the catalog on each path of the
     two lanes, straight to `bedrock-mantle` as the refresher's own role
     and not through the gateway. `scripts/probe-model-capabilities.py`
     sends the same requests, as whoever runs it, each time it is run.

  Their requests to Anthropic Messages have no `store` and keep nothing
  this way. A deployment from before they said `store: false` sent the
  Responses ones without it: each that a model answered is kept for its
  30 days in the account that sent it (the deployment's, or for the
  script the account of whoever ran it), in the Project the request ran
  in. No more are added once the deployment is updated to this version:
  the canary is the metering stack's and the refresher the gateway
  stack's, so both stacks; and for the script, once it is run from this
  version. Those already there go when their 30 days end. Deleting one
  sooner takes its id, and the refresher and the script keep none; the
  canary's is the `response_id` of its usage event.

Aurora keeps automated backups for 7 days, and the Redis node is not
snapshotted, unless the deployment sets otherwise
([Data layer: backups and failover](#data-layer-backups-and-failover)).
Nothing in the sample tests a restore.

What the sample does not do in the data layer, and you decide:

- **The application connects as the cluster's master user.** It has every
  right in the database; there is no separate role with only the rights the
  application needs.
- **No secret is rotated.** The database password and the other generated
  secrets keep the value they were created with until you change them. The
  Redis password, where there is one, changes when you raise
  `redisPasswordSerial`.
- **No customer managed key.** Aurora, Redis, the upload bucket and the
  secrets are encrypted with keys AWS manages for the service: you do not
  control their key policy and cannot disable them.
- **Redis asks for a password only when you set it to.** By default it
  does not authenticate its clients; its security group admits only the
  application's tasks. `redisAccessControl=required` makes it ask
  ([Redis access control](#redis-access-control)); the values before
  `required` protect nothing.
- **No access log on the upload bucket.** There is no record of who read or
  wrote which uploaded object, unless you turn on S3 server access logging or
  CloudTrail data events.

Application secrets are generated/stored in Secrets Manager and injected into
the task. `.env` is local deploy input and must remain local; so must
`infra/deploy.config.json`, where the script keeps the image, address and
settings between runs.

### Production considerations

Before any use outside a disposable evaluation environment:

- run a security review and threat model covering upstream Open WebUI, Cognito,
  gateway JWT handling, IAM, network transport, admin API/console, data stores,
  logs, and deployment-script mutations;
- pin and test an Open WebUI digest you own operationally;
- keep self-registration off, or govern it;
- narrow permissions where the current service authorization surface permits;
- define backups, restore tests, retention, deletion, and privacy handling;
- turn on [termination protection](#stacks-termination-protection) for the
  stacks;
- test Bedrock throttling, gateway/interceptor failure, database failover,
  Redis loss/eviction, task scale-out, WebSocket behavior, and metering gaps;
- configure model safety controls appropriate to the use case;
- add dependency/container scanning and patch ownership; and
- establish alerts, runbooks, incident response, and cost ownership.

The sample's alarms and defaults are starting evidence, not certification.

### Amazon GuardDuty Runtime Monitoring

The sample does not turn GuardDuty on and adds no agent. Where the account or
its organization has Runtime Monitoring on and GuardDuty manages the security
agent for Fargate (automated agent configuration, or a cluster tagged
`GuardDutyManaged`:`true`), GuardDuty adds the agent as a sidecar container to
the tasks of each new service deployment, and the image is pulled with the
task execution role. The Open WebUI image is not in Amazon ECR, so this pull is the role's
only Amazon ECR permission:

| Action | Resource | Why |
|---|---|---|
| `ecr:GetAuthorizationToken` | `*` | The action takes no resource. |
| `ecr:BatchCheckLayerAvailability`, `ecr:GetDownloadUrlForLayer`, `ecr:BatchGetImage` | `arn:<partition>:ecr:<region>:*:repository/aws-guardduty-agent-fargate` | See below. |

The agent's repository has this name in every Region and is in an AWS account
that differs by Region. The account is a wildcard so that a Region AWS adds
later needs no change here. It also matches a repository of this name in any
other account, which the role can pull only if that account's repository
policy allows it and a task definition names the image.

Without the pull the task still runs, but without the agent: the sidecar
stops with `CannotPullContainerError`, and the cluster's Runtime Monitoring
coverage reads Unhealthy.

- **No new task is forced.** A deployment that takes this grant as an update
  keeps its running tasks, which have no agent until they are next replaced.
  To replace them now:

  ```bash
  aws ecs update-service --cluster open-webui-cluster \
    --service "$(aws cloudformation describe-stacks --stack-name OpenWebUI-Compute \
      --query "Stacks[0].Outputs[?OutputKey=='ServiceName'].OutputValue" --output text \
      --profile YOUR_PROFILE --region us-east-1)" \
    --force-new-deployment --profile YOUR_PROFILE --region us-east-1
  ```

  For a named environment the stack is `OpenWebUI-Dev-Compute` or
  `OpenWebUI-Prod-Compute` and the cluster is `dev-open-webui-cluster` or
  `prod-open-webui-cluster`.
- **Telemetry needs no grant, and must not be denied.** The agent sends what
  it collects with `guardduty:SendSecurityTelemetry` as the task execution
  role. No policy of the sample allows or denies that action. A service
  control policy, or a permissions boundary on the role, that denies it or
  does not allow it stops the telemetry, and the coverage reads Unhealthy
  although the agent runs.
- **Network.** The sample changes nothing for the agent. The tasks reach
  Amazon ECR through the VPC's two Amazon ECR interface endpoints and the
  image layers through its Amazon S3 gateway endpoint, and the task security
  group allows all outbound traffic. GuardDuty sets up the agent's connection
  for the telemetry itself. In the measured run below it made a
  `guardduty-data` interface endpoint in the VPC's two private subnets, with
  a security group of its own named `GuardDutyManagedSecurityGroup-<vpc id>`
  (inbound 443 from the VPC's range); both carry the tag
  `GuardDutyManaged`:`true` and are in none of the sample's stacks, which
  matters when the deployment is removed ([Cleanup](#cleanup)).
- **Measured**, in one run (us-east-1, 2026-12-15, Runtime Monitoring on with
  `ECS_FARGATE_AGENT_MANAGEMENT` `ENABLED`): the task's two containers,
  `OpenWebUI` and `aws-guardduty-agent-…`, both read `RUNNING` 5 and 54
  minutes after the task started, and GuardDuty's coverage of
  `open-webui-cluster` read `HEALTHY` with no issue 31 and 54 minutes after
  it. Nothing else was set for the agent. It is one account and one task.

GuardDuty's requirements are in
[Prerequisites for AWS Fargate (Amazon ECS only) support](https://docs.aws.amazon.com/guardduty/latest/ug/prereq-runtime-monitoring-ecs-support.html).

## Operations

### Application and Lambda logs

```bash
aws logs tail /ecs/open-webui --follow \
  --profile YOUR_PROFILE --region us-east-1
```

Use the Lambda log groups for gateway listing/admission, target provisioning,
pricing, settlement, canaries, and admin API failures. Avoid copying access
tokens or sensitive chat content into tickets or public issues.

Each function writes to the log group `/aws/lambda/<function name>`, and the
stacks set 30 days of retention on every one of them. With metering on,
that includes the functions the AWS CDK adds for the stacks' custom
resources: the provider framework function in the Gateway stack, the
function that copies the console's files and the one that empties the
console's buckets when they are deleted. One function in each stack that has functions
is outside that: the one that sets the retention sets 1 day on its own group.
A deployment creates a group that does not exist yet, and sets the retention
on one that Lambda created earlier without changing its events. The
functions' log groups are not stack resources, so they stay, with their
retention, when a stack is removed (see [Cleanup](#cleanup)). Two groups are
stack resources, keep 30 days and are deleted with their stack: the
application's, `/ecs/open-webui`, of the Compute stack, and the group of the
function that sets [the app client's secret](#the-app-clients-secret), of the
Auth stack.

### Service health

Check:

- ECS service deployments, task health, and desired/running counts;
- ALB target health and the no-healthy-host alarm;
- Aurora and Redis state, and the alarms below;
- CloudFront distribution status;
- AgentCore gateway and target state; and
- metering DLQ, canaries, pricing freshness, and alarms when enabled.

### Alarms and notification

Every deployment has these CloudWatch alarms. The names of a deployment made
with `--environment` start with `dev-` or `prod-` instead of `owui-`. None is
in `ALARM` while its metric has no data, so an idle or paused deployment is
quiet. The opt-in [served check](#the-served-check) adds two of its own.

| Alarm | In `ALARM` when | What to do |
|---|---|---|
| `owui-open-webui-5xx` | The internal load balancer counted 10 or more HTTP 5xx answers in each of two consecutive 5-minute periods: errors from the tasks, plus the 502, 503 and 504 the load balancer returns itself when a task fails to answer or none is healthy. | Read the task log and the target group's health. |
| `owui-open-webui-database-capacity` | The Aurora cluster ran at 90 % or more of its maximum capacity (`ACUUtilization`) for 15 minutes. | Raise the maximum capacity, or reduce the load. |
| `owui-open-webui-database-connections` | The Aurora writer held 80 % or more of an estimate of its connection limit for 15 minutes: 200 connections for each ACU of the maximum capacity (1,280 at 8 ACU, 640 at 4). | Look for tasks that hold connections. A higher maximum capacity raises the limit once the writer has restarted. |
| `owui-open-webui-cache-memory` | The Redis node used 80 % or more of its memory for 15 minutes. | Move to a larger node type. |
| `owui-open-webui-cache-cpu` | The Redis node used 45 % or more of its CPU for 15 minutes: 90 % of the one core Redis runs commands on, of the two a `cache.t3.micro` has. | Move to a larger node type. |
| `owui-open-webui-no-healthy-hosts` | No healthy task behind the load balancer for 15 minutes (longer where `healthCheckGraceSeconds` is over 600: the grace in minutes plus 5). | It rolls an ECS deployment back and never notifies ([below](#compute-stack-fails-with-ecs-deployment-alarm-detected)). |

With `redisFailover=on` each Redis node has its own pair, named
`…-cache-memory-node-1`, `…-cache-cpu-node-2` and so on. The thresholds are
defaults; the reasoning for each is beside it in `infra/lib/data-stack.ts`
and `infra/lib/compute-stack.ts`. The metering module adds alarms of its own
([METERING.md](METERING.md#assurance-and-failure-posture)).

Without the setting `alarmNotification` these alarms notify nobody: their
state is in CloudWatch, and only the metering module's alarms go to its own
topic. Set it to an e-mail address, or to the ARN of an Amazon SNS topic you
already have, and every alarm of the deployment notifies it when it goes to
`ALARM`: the ones above, the metering module's (beside their own topic) and
the gateway's (errors of the metering interceptor, which exists with
metering on, also watches the interceptor's canary deployment and notified
nobody before). The one exception is `…-no-healthy-hosts`, which
only gates deployments.

Like the data layer's settings it has no `deploy.sh` flag: give it as a key
of `infra/deploy.config.json` (`devAlarmNotification`, `prodAlarmNotification`
for a deployment made with `--environment`) or, with bare CDK, as context
(`-c alarmNotification=…`). A value that is neither stops the synthesis.
After setting, changing or removing it, deploy every stack, as `deploy.sh`
does: the action is written on the alarms of each stack, and a stack left
out keeps the old target.

- **An e-mail address.** The Data stack makes one topic, `owui-open-webui-alarms`
  (`dev-…` or `prod-…` with `--environment`; output `AlarmTopicArn`), with the
  address subscribed. Amazon SNS sends the
  address a confirmation message; nothing is delivered until the link in it
  is opened. A changed address gets a new confirmation.
- **A topic's ARN.** A standard topic (not FIFO) in the deployment's Region.
  Its access policy must let CloudWatch alarms of the deployment's account
  publish to it; the policy a new topic gets by default does, for the
  account that owns it. A topic encrypted with a KMS key needs a key policy
  that lets `cloudwatch.amazonaws.com` use the key. The stacks neither read
  nor change your topic.
- What the functions publish themselves stays where it was: the model
  refresher's report on its own topic (`ModelRefreshTopicArn`) and the
  metering module's quota warnings on the metering alerts topic.

### The served check

A deployment without the metering module has nothing that asks, on a
schedule, whether a model answers: the alarms above read the application,
the database and the cache. The served check does. It is off unless asked
for, because each run calls a model.

**What it is.** With `servedCheck=on` the Gateway stack makes a function,
`open-webui-served-check` (`dev-…` or `prod-…` with `--environment`), that
runs once an hour. A run signs in as a user of the check's own and sends one
request to the gateway's inference address on each lane it is given, asking
for the fewest output tokens the lane takes (`max_tokens` 1 on
`chat/completions` and `messages`; `max_output_tokens` 16 on `responses`,
with `store: false` so the response is not kept). It holds every answer to
200 with a model's reply. It does not go through the application, and no
person's sign-in is involved. The gateway admits it with metering off, on,
and during `--metering-detach`.

**What it costs.** One request an hour on each lane: 2 an hour with the
default lanes, 3 with all three, each a few input tokens and at most 16
output tokens, billed by Amazon Bedrock at the model's price. Beside that:
24 invocations a day of a 256 MB function, one secret, two alarms and two
custom metrics. With metering on, the module admits the check's user like
any other in no cost-center group, but nothing settles its requests: the
check sends no usage event, so each request leaves an estimate that the
sweeper refunds (one more on `SweptEstimates` for each lane of each run).
The check's calls are then billed by Amazon Bedrock and are in no ledger
row: they add a few tokens an hour to the billed side of the nightly
reconciliation, which the module's own served canary does not
([what each canary leaves in the books](METERING.md#what-each-canary-leaves-in-the-books)).
With metering on, the served canary already asks the same question; the
check is for a deployment without the module, and for the steps of taking
it out.

**Turn it on.** Like `alarmNotification` it has no `deploy.sh` flag: give
`"servedCheck": "on"` in `infra/deploy.config.json` (`devServedCheck`,
`prodServedCheck` for a deployment made with `--environment`) or, with bare
CDK, `-c servedCheck=on`, and deploy. Any value but `on` or `off` stops the
synthesis. The lanes and their models are `servedCanaryLanes`, the setting
the metering module's served canary reads
([`METERING.md`](METERING.md#the-served-canary) says how to choose them):
unset, `chat/completions` and `responses` on two open-weight models. A lane
whose model the account cannot call fails every run. With the check on,
`mfa=required` and a `passwordMinLength` above 24 stop the synthesis: the
check's user signs in with a password alone, of 24 characters.
With the check on and the gateway's group check on, an
`OAUTH_ALLOWED_ROLES` that names `served-check` stops the synthesis too: the
name is the check's.
`servedCheck=off`, or the key taken out, and a deploy remove what the check
made except two things: its user, which stays in the pool, in no group, with
a password nothing holds any more (delete `served-check@example.invalid`
there if you want it gone), and the function's log group, which keeps its
30 days. Turned on again, the check sets the user's password to the new
secret's at its first run and goes on.

**Who the check is.** The Gateway stack makes an app client `served-check`,
a group `served-check` and a generated password
(`open-webui/served-check-password` in AWS Secrets Manager); with
`--environment` the client and the secret carry the prefix
(`dev-served-check`, `open-webui/dev-served-check-password`) and the group
and the user do not. The function makes the user
`served-check@example.invalid` in the pool's own directory at its first run
and, at every run, sets its password to the secret's and puts it in that
group. The gateway admits the client, and,
where the gateway's group check is on, the group. The client offers one
sign-in flow, `ADMIN_USER_PASSWORD_AUTH`, which Cognito serves only to a
caller with `cognito-idp:AdminInitiateAuth` on the pool: nobody signs in
through it with a password alone. The group is no role of the application
(`OAUTH_ALLOWED_ROLES`), so the user cannot open Open WebUI, and no
cost-center group. The function's role may find or make users of the pool,
set a password, add to a group and sign in (Cognito authorizes these on the
pool, not on one user), read the one secret and write the check's metrics.
It holds no Amazon Bedrock permission.

**What a run reports.** One of two metrics in the namespace
`OpenWebUI/ServedCheck`: `ServedCheckOK`, or `ServedCheckFailure` when a
lane was refused, gave no answer (a wait of 30 seconds, a refused
connection, an answer cut short), or answered with something that is not a
model's reply, and also when the run did not get as far as a lane (its
password, its user, its group or its sign-in failed). A failed run also
ends in an error, so the function's own `Errors` metric counts it, and it
is not retried: the next hour's run is the next reading. A run that the
function's two-minute time-out ends writes neither metric; `Errors` counts
it, and the second alarm below sees two such hours.

| Alarm | In `ALARM` when | What to do |
|---|---|---|
| `owui-open-webui-served-check` | A run reported `ServedCheckFailure` in the last hour. | Read the function's log (`/aws/lambda/open-webui-served-check`): each failed lane has one line, `SERVED CHECK FAILED: lane=… status=… code=… body=…`. 401 or 403 `insufficient_scope` is the gateway's authorizer; 403 or 404 with a model-side code is a model the account or the gateway's role cannot call; `status=none` is no answer (a time-out, a refused connection, an answer cut short). People's requests on that lane probably fail the same way. A run with no such line and `served check could not complete its run` with a traceback failed before any lane: the secret, the pool (the user, the group `served-check`, the sign-in) or the lanes' setting. |
| `owui-open-webui-served-check-silent` | No run reported either metric in two consecutive hours. It is in `ALARM` on a new deployment until the first runs have reported. | The check is not running, or fails before it can write its metric: read the function's log and its schedule. |

Both notify `alarmNotification` like the alarms above, and nobody where it
is not set.

### The app client's secret

The application signs people in as the pool's app client `open-webui-app`,
with the client's secret. The task reads it when it starts, from the Secrets
Manager secret `open-webui/app-client-secret` of the Auth stack. No template
holds the value and no step after the deploy copies it:

1. The Auth stack creates the secret with no value, and a function
   (`auth/app-client-secret/`, called by the stack's resource
   `AppClientSecretValue`) makes a value in its own memory, adds it to the
   app client as a second secret, asks the pool's token address whether it
   knows the value (with a made-up code and the client's first callback; no
   person signs in), and writes it to the secret. The secret the client was
   created with stays for now. The token address can take a minute or two to
   know a new secret; the function asks for up to four minutes, so this
   resource can take that long.
2. The Compute stack's service starts tasks, which read the new value.
3. When the service is steady, the Compute stack's resource
   `AppClientEarlierSecretRetired` has the same function delete the client's
   other secret. The client is left with one secret, the one the tasks use.

This is the same with `deploy.sh`, with `npx cdk deploy --all` and with the
templates deployed by CloudFormation alone. The value is in no resource
property, no stack output, no stack event and no log line. The function's
role may add, list and delete a secret of the pool's app clients, write this
one secret and read which of its versions is current; it cannot read a
secret's value. Its log group is a resource of the Auth stack, named
`OpenWebUI-Auth-AppClientSecretFunctionLogs…` (30 days, deleted with the
stack): each run names the ids of the client's secrets it added or deleted,
never a value.

**A deployment made before this version.** Until then the Auth stack's secret
took the value from the app client resource itself, and CloudFormation keeps
what it hands to a resource in the stack's events: anyone who may read the
events of `OpenWebUI-Auth` can read that value there, and an event cannot be
deleted. Deploying this version is what makes it worthless. One deploy does
the three steps above. CloudFormation updates the secret where it is, with
its name and ARN, and leaves its value alone until the function writes the
new one. The service replaces its tasks once, as for any new task
definition, people stay signed in, and at the end the value in the events is
no longer a secret of the client. Check it afterwards; the command prints
ids and dates, not values (it needs an AWS CLI recent enough to have the
command):

```bash
aws cognito-idp list-user-pool-client-secrets \
  --user-pool-id YOUR_USER_POOL_ID --client-id YOUR_CLIENT_ID \
  --query 'ClientSecrets[].[ClientSecretId,ClientSecretCreateDate]' --output text \
  --profile YOUR_PROFILE --region us-east-1
```

One line, dated at the deploy, is the result. (`UserPoolId` and
`UserPoolClientId` are outputs of the Auth stack.) Two lines mean the Compute
stack has not finished: both secrets work, the tasks use either, and the next
deploy that completes the Compute stack deletes the older one.

**A new value.** The setting `appClientSecretSerial` is a number that says
which value the deployment is on; it is not the value. It is `1` unless set,
as a key of `infra/deploy.config.json` (`devAppClientSecretSerial` or
`prodAppClientSecretSerial` for a deployment made with `--environment`) or as
`-c appClientSecretSerial=2` with bare CDK. A deploy with the number the last
one had changes nothing. A deploy with another number makes a new value in
the three steps above. Keep the number where every later deploy reads it: a
deploy that leaves it out is a deploy with `1`, which is another number
again.

**When a deploy fails here.** The stack's event of `AppClientSecretValue` or
`AppClientEarlierSecretRetired` carries the function's reason, which names
the call that was refused or what the token address answered, and the log
group has the run. A failed `AppClientSecretValue` leaves the client and the
secret as they were: the function deletes the secret it added when it cannot
verify or write it. After a failed Compute stack the client may have two
secrets, as above; the next deploy adds nothing and deletes the older one.

One case on the deploy that first brings this change to a deployment made
before it: when `AppClientSecretValue` has succeeded and the Auth stack then
rolls back for another cause, the rollback puts the earlier template's value
back into the secret and removes the function, and the secret the function
added stays on the client, read by no task. The next deploy then stops on
two secrets, neither written by the function (below). The tasks use the
older one, so the one to delete is the newer.

A change of `appClientSecretSerial` that fails for a cause that is still
there can fail a second time when CloudFormation rolls the Auth stack back,
because the rollback asks the function for a value under the earlier number.
The stack is then `UPDATE_ROLLBACK_FAILED`, with the client and the secret
as they were before the deploy. End the rollback without that resource, and
deploy again when the cause is gone:

```bash
aws cloudformation continue-update-rollback --stack-name OpenWebUI-Auth \
  --resources-to-skip AppClientSecretValue \
  --profile YOUR_PROFILE --region us-east-1
```

A client can have two secrets at most. When it has two and the secret's
current version was not written by the function (a value put there by hand,
or a secret added to the client by hand), the function cannot tell which one
the tasks use: both resources fail and delete nothing. Delete the one that is
not in use, by its id from the command above, and deploy again:

```bash
aws cognito-idp delete-user-pool-client-secret \
  --user-pool-id YOUR_USER_POOL_ID --client-id YOUR_CLIENT_ID \
  --client-secret-id THE_ID_NOT_IN_USE \
  --profile YOUR_PROFILE --region us-east-1
```

With one secret on the client and a value put into the secret by hand,
`AppClientEarlierSecretRetired` has nothing to delete, and a deploy with
another `appClientSecretSerial` has the function write a value of its own.

### Update

A changed setting in `.env`, a changed flag and a new image are all deployed
the same way:

```bash
./deploy.sh --profile YOUR_PROFILE --region us-east-1
# retain --metering, --self-signup, --waf, --no-gateway-group-check and --environment when the deployment uses them
```

`cdk deploy` registers the new task definition and rolls the service. There is
no separate configuration-only path: `--env-only` and `--skip-cdk` were
removed, because what they changed was undone by the next `cdk deploy`.

The image stays at the pinned digest. To change it, follow the
[upgrade runbook](UPGRADE_RUNBOOK.md) and record the resulting digest.

### From a deployment that an earlier `deploy.sh` made

Earlier versions of `deploy.sh` copied the Cognito app client's secret into
the Compute stack's `open-webui/cognito-client-secret` after `cdk deploy` and
registered a task definition of their own that reads it. This version's
Compute stack deletes that secret and the execution role's read of it. A task
definition that still names the secret then cannot start a task: ECS reads the
secret when it provisions one.

Before you deploy this version, read what the service runs:

```bash
CLUSTER=open-webui-cluster   # dev-open-webui-cluster, prod-open-webui-cluster
SERVICE=$(aws ecs list-services --cluster "$CLUSTER" \
  --query 'serviceArns[0]' --output text)
TASK_DEFINITION=$(aws ecs describe-services --cluster "$CLUSTER" \
  --services "$SERVICE" --query 'services[0].taskDefinition' --output text)
aws ecs describe-task-definition --task-definition "$TASK_DEFINITION" \
  --query "taskDefinition.containerDefinitions[].secrets[?name=='OAUTH_CLIENT_SECRET'].valueFrom" \
  --output text
```

- The answer names `app-client-secret`: deploy this version.
- The answer names `cognito-client-secret`: deploy the commit before this
  change first (the last one whose `infra/lib/compute-stack.ts` declares
  `CognitoClientSecret`). Its Compute stack registers a task definition that
  reads the Auth stack's secret and moves the service to it, and it keeps the
  old secret meanwhile. When the service is steady and the command above names
  `app-client-secret`, deploy this version.

After this version an ECS rollback to a task definition revision that names
`cognito-client-secret` no longer starts. Roll back to a revision that names
`app-client-secret`, or deploy an earlier commit whose task definition reads
`app-client-secret`; the deploy registers a revision of its own. The secret is
deleted with the stack update; nothing of the deployment reads it by then, and
the app client's secret itself stays in the Auth stack's secret and in
Cognito.

## Troubleshooting

The commands below name the default deployment (`OpenWebUI-*` stacks, cluster
`open-webui-cluster`). For a named environment the stacks are
`OpenWebUI-Dev-*` or `OpenWebUI-Prod-*` and resource names carry `dev-` or
`prod-` in front.

### Compute stack fails with `ECS Deployment Alarm Detected`

The ECS service is alarm-gated: `owui-open-webui-no-healthy-hosts` is wired to
the service's deployment configuration with rollback on alarm, so the deployment
fails whenever that alarm enters `ALARM` while the deployment is in flight. An
environment-scoped deploy names it `<environment>-open-webui-no-healthy-hosts`.

Read the alarm's own state reason first. It distinguishes the two cases:

```bash
aws cloudwatch describe-alarms \
  --profile "$PROFILE" --region "$REGION" \
  --alarm-names owui-open-webui-no-healthy-hosts \
  --query 'MetricAlarms[0].{State:StateValue,Reason:StateReason}'
```

If the reason cites *missing* datapoints, the target group never registered a
target. `HealthyHostCount` is only reported when a target group has registered
targets, so the alarm must keep `treatMissingData: NOT_BREACHING` and an
evaluation window longer than a worst-case cold start — image pull, Open WebUI
first boot, and the ALB healthy-threshold ramp. Tightening either one makes the
alarm self-trip on every create-from-nothing deploy, before the first task can
finish starting.

If the reason cites real zero datapoints, the deployment genuinely produced no
healthy target. Treat it as an application failure: inspect the stopped tasks'
`stoppedReason` and the container logs.

```bash
aws ecs describe-tasks \
  --profile "$PROFILE" --region "$REGION" --cluster open-webui-cluster \
  --tasks $(aws ecs list-tasks --profile "$PROFILE" --region "$REGION" \
    --cluster open-webui-cluster --desired-status STOPPED \
    --query 'taskArns' --output text) \
  --query 'tasks[].{Stopped:stoppedReason,Containers:containers[].reason}'
```

Do this before the stack rolls back. The log group is created with a destroy
removal policy, so a rollback deletes it and any evidence it held. A task
stopped by "Scaling activity initiated by (deployment …)" with no logs at all
was killed by the rollback and did not fail on its own.

### A failed create leaves the stack in `ROLLBACK_FAILED`

A CloudFront VPC origin takes several minutes to reach `Deployed` and cannot be
deleted while it is still transitioning. When an unrelated resource fails the
create, CloudFormation cancels the in-flight VPC origin, the distribution's
create fails with "a crud operation is in progress or failed for the specified
vpcorigin resource", and the rollback's delete of the origin is refused. The
stack ends in `ROLLBACK_FAILED`. (With
[`terminationProtection`](#stacks-termination-protection) on, turn the
protection off for the stack before the `delete-stack` below.)

A stack whose *initial* create rolled back cannot be updated or continued, and
`./deploy.sh` has no recovery for this state — it will fail again. Confirm the
origin has settled, then delete the stack so the next deploy starts clean:

```bash
aws cloudfront list-vpc-origins --profile "$PROFILE" \
  --query 'VpcOriginList.Items[].{Id:Id,Status:Status}'
```

Wait for `Deployed`, then:

```bash
aws cloudformation delete-stack \
  --profile "$PROFILE" --region "$REGION" --stack-name OpenWebUI-Compute
aws cloudformation wait stack-delete-complete \
  --profile "$PROFILE" --region "$REGION" --stack-name OpenWebUI-Compute
```

Deleting `OpenWebUI-Compute` is not a data operation — Aurora, Cognito, the
upload bucket, and the metering table belong to the other stacks. Confirm those
stacks are still `CREATE_COMPLETE`, then re-run the same deploy command.

### Compute stack fails with `Block Public Access enabled`

The create of `OpenWebUI-Compute` fails at the resource `VpcOrigin`
(`AWS::CloudFront::VpcOrigin`), and CloudFormation's events give its reason
as:

```text
You can't update an endpoint group that has endpoints in a subnet with Block Public Access enabled
```

The distribution fails with it, no ECS service or task is made, and the stack
rolls back to `ROLLBACK_COMPLETE`. The other stacks are complete and billed.
[VPC Block Public Access](#vpc-block-public-access) is on in the Region and
the load balancer's subnets are not excluded from it; `deploy.sh` stops
before this unless it could not read the setting, read a mode it does not know, or was
run with `--ignore-vpc-block-public-access`. Confirm it:

```bash
aws ec2 describe-vpc-block-public-access-options \
  --profile "$PROFILE" --region "$REGION" \
  --query 'VpcBlockPublicAccessOptions.[InternetGatewayBlockMode,ExclusionsAllowed]' \
  --output text
```

Then one of two:

- **Go on in this account and Region.** The VPC and its subnets exist now:
  read the private subnets with the `describe-subnets` command of
  [VPC Block Public Access](#vpc-block-public-access), step 1, and have them
  excluded as in its steps 2 and 3. A stack
  whose first create rolled back cannot be updated, so delete
  `OpenWebUI-Compute` with the `delete-stack` and `wait` commands of the
  section above, "A failed create leaves the stack in `ROLLBACK_FAILED`" (it
  holds no data), and run the same deploy command again.
- **Leave.** Where the account allows no exclusion (`not-allowed`), or nobody
  will make one, remove the stacks that are left with [Cleanup](#cleanup) and
  deploy in an account or Region where the mode is `off`.

### Sign-in redirects or reports `redirect_mismatch`

Compare the address people use with the Auth stack's `AppCallbackUrl` output
(the deploy prints it as "Sign-in callback"). The callback comes from the
deploy's input: the custom domain, or the saved distribution name. When it
names another host, deploy again with the right one
(`./deploy.sh --app-host <the distribution's name>`, or `--domain` and
`--cert-arn`). A callback on `localhost` is the first run of a new deployment
that was not followed by its second: run `./deploy.sh` again. A custom-domain
change also needs the DNS record.

### User signs in but is not an administrator

Add the user to `admin`, sign out, and sign in again so the group claim is
refreshed. Do not depend on account creation order.

### No models appear

1. For one account and not the others: check its Cognito groups. The gateway
   answers a token in no permitted group with HTTP 403, `insufficient_scope`
   in the body and in `WWW-Authenticate`
   (`Bearer error="insufficient_scope", error_description="Authorization denied"`),
   so the two gateway connections list nothing. The Claude models can still
   be listed, because the pipe reads the catalog with the task role, and each
   request to one fails with the same 403. The account can be an
   administrator in the application and still be that case
   ([Review registration and groups](#4-review-registration-and-groups)). Add
   it to a permitted group; its models come back when its access token is
   refreshed, 60 minutes at most, or at a new sign-in (verify the refresh on
   the Open WebUI version you run, as that section says).
2. Check the seeder output in `/ecs/open-webui` logs.
3. Confirm `gw`, `gwr`, and the global Claude pipe are present.
4. Confirm the capability snapshot matches the target region/account.
5. Check gateway interceptor logs for model-list flavor/path handling.
6. For Claude, check direct catalog discovery, task-role permissions, and
   regional `anthropic.*` availability.

### A listed model fails

A snapshot can be stale or a model can be unavailable/account-gated despite
listing. Run the probe with deployment credentials, capture the exact service
response, and update/redeploy the snapshot or refresh the target. Do not solve
it by advertising every catalog model in every lane.

A 403 with `insufficient_scope` is not the model: the gateway refused the
caller, whose token holds none of the permitted groups. An account taken out
of its groups while a session is open is that case from its next token
refresh on (see "No models appear", point 1).

### Claude asks for SSO

The pipe did not find a usable OAuth session and `SIGV4_FALLBACK` is off. Use
Cognito sign-in. Enabling fallback switches to a shared Fargate task-role call
and loses per-user gateway attribution; the task role as deployed is refused
that call until you add `bedrock-mantle:CreateInference` to it
([Identity and permissions](#identity-and-permissions)).

### A Claude chat reads `Claude gateway error` or `The reply was cut off`

These are sentences of the Claude pipe itself (the first two from its
version 1.2.0, the three for a request that gets no answer from 1.2.1), and
the rest is in the application's log group, `/ecs/open-webui`.

- `Claude gateway error 200: the answer was not a reply of the Messages API.`
  The gateway, or something in front of it, answered 200 with what is not a
  reply: a page of HTML, JSON that ends early, JSON with no `content` list of
  blocks, or a stream with no event of the Messages API in it (an object with
  a `type`). The chat shows nothing of the answer and nothing of the address
  the request went to. The answer's first 4,000 characters are in a log line
  that starts `gateway_anthropic: the gateway answered 200 with no reply of
  the Messages API` (`with no event of the Messages API` for a stream).
- `The reply was cut off: the gateway reported an error while it was being
  written (overloaded_error).` The stream held an `error` event after the
  reply began. The chat keeps the text that came before it. The kind of error
  is shown where it is one plain word; the event's message is not shown. The
  event is in a log line that starts `gateway_anthropic: the reply was cut off
  by an error event`. Nothing after the event is read, and the reply has no
  token counts.
- When the request gets no answer at all, the chat reads one of three
  sentences and nothing of the HTTP client's own error, whose text names
  the host and port and, for a connection that is not made in time, the
  whole address the request went to:
  - `Claude gateway error: the gateway could not be reached.` No connection
    was made: nothing listens, the name does not resolve, TLS fails, or the
    connection is not made within 15 seconds.
  - `Claude gateway error: the gateway did not answer in time.` A connection
    was made and no answer began within the pipe's limit of 600 seconds.
    Before 1.2.1 this error had no text, for which Open WebUI shows its own
    `Error submitting message` (read in its source at v0.14.0, not run).
  - `Claude gateway error: the request to the gateway failed.` Anything else
    of the client's, for example a connection the other side closes at once.

  The error's class and text are in a log line that starts
  `gateway_anthropic: the request got no answer:`. A stream that is cut after
  it began, and a body that does not come whole, are the client's errors as
  before; their texts name no address.

A chat that is stopped or cancelled, before the gateway's first byte or
inside a stream, leaves no session of the pipe open: the pipe closes its
session and lets go of the answer on every way out of its own code. A stream
that Open WebUI was handed and never began to read is not the pipe's to
close: it stays open until the gateway ends the answer, and aiohttp then
writes lines that start `Unclosed` to the log.

### Application returns 5xx/504

Check ECS deployment stability, running tasks, ALB target health, and the
application logs before invalidating or changing CloudFront. The application
cache policy is already disabled; a stale-cache explanation is usually wrong.

### Database connection fails at startup

Confirm the ECS task definition has the database host/port/name/user values and
Secrets Manager database-password reference. The task definition is the one
CloudFormation deployed: run the deploy again rather than hand-editing a
running task definition.

### Metering denies or records unexpected values

Read the [enforcement contract](METERING.md#enforcement-contract), then inspect
policy precedence, current counter/reservations, pricing coverage, degraded
signals, and the ledger. Group policies are advisory and unpriced calls settle
at $0.

In ENFORCE mode an inference request that could not be metered is refused with
401, 503, 400, or 500 rather than 429, and a request on a path that is not one
of the three inference paths or the model list with 404. The `Reason`
dimension of the `Metering/DenyDecisions` metric and the interceptor's log name the cause; see
[A request that cannot be metered](METERING.md#a-request-that-cannot-be-metered);
the `…-fault-refusals` alarm notifies when the cause is metering's own (503 or
500).

## Cleanup

> [!WARNING]
> Cleanup is destructive and can still leave retained, billable resources. Run
> it only in the intended account/region after reviewing the stack list,
> backups, and retained data. Never use placeholders without confirming
> `aws sts get-caller-identity`.

Set and verify the exact profile/region, then inventory the named stacks:

```bash
PROFILE=YOUR_PROFILE
REGION=YOUR_DEPLOYMENT_REGION
ACCOUNT=$(aws sts get-caller-identity \
  --profile "$PROFILE" --query Account --output text)

printf 'Account: %s\nRegion:  %s\n' "$ACCOUNT" "$REGION"
aws cloudformation describe-stacks \
  --profile "$PROFILE" --region "$REGION" \
  --query 'Stacks[?starts_with(StackName, `OpenWebUI-`)].[StackName,StackStatus]' \
  --output table
```

Stop unless the account, region, and stack list exactly match the deployment you
intend to remove.

The stacks are deleted by CloudFormation itself, one at a time, each after the
stacks that read from it. The commands need the AWS CLI and the stack names
above, and nothing from a clone of this repository: no
`infra/deploy.config.json`, no `npm ci`, no build, no address and no image. Run
them from any directory, with a new clone or with none. They remove a
deployment whose first deploy never completed (no address was ever written,
`OpenWebUI-Compute` in `ROLLBACK_COMPLETE` or absent) the same way as a
complete one, with or without the Metering stack.

`cdk destroy` is not the way out: the CDK CLI builds the application before it
deletes anything, and the application refuses to build without the
deployment's address and image. A new clone has neither, and a deployment
that never completed has no address.

Where exclusions from
[VPC Block Public Access](#vpc-block-public-access) were made for the
deployment, read "Exclusions from VPC Block Public Access" below the loop
before you answer its last question: they are deleted between
`OpenWebUI-Compute` and `OpenWebUI-Network`.

For a named environment, set `STACK_PREFIX` to `OpenWebUI-Dev-` or
`OpenWebUI-Prod-` in the first line:

```bash
STACK_PREFIX=OpenWebUI-
for name in Compute Metering Gateway Auth Data Network; do
  stack="$STACK_PREFIX$name"
  if ! found=$(aws cloudformation describe-stacks \
      --profile "$PROFILE" --region "$REGION" --stack-name "$stack" \
      --query 'Stacks[0].[StackName,StackStatus,StackStatusReason]' \
      --output text 2>&1); then
    printf '%s\n' "$found"
    case "$found" in *"does not exist"*) continue ;; *) break ;; esac
  fi
  printf '%s\n' "$found"
  printf 'Type %s to delete it from account %s in %s: ' "$stack" "$ACCOUNT" "$REGION"
  read -r answer
  [ "$answer" = "$stack" ] || break
  aws cloudformation delete-stack \
    --profile "$PROFILE" --region "$REGION" --stack-name "$stack" || break
  aws cloudformation wait stack-delete-complete \
    --profile "$PROFILE" --region "$REGION" --stack-name "$stack" || break
done
```

For each stack the loop prints its name, its status and the reason
CloudFormation gave for it (`None` where it gave none), and deletes it only
when you type its name. A stack that is not there is passed, with
CloudFormation's "does not exist". The loop stops at the first answer that is
not the stack's name, at a stack it cannot read (credentials, permissions) and
at the first stack that does not delete, so that no stack is deleted before
one that reads from it. It can be run again at any time: it passes what is
gone and waits for a deletion that is still in progress, also one that took
longer than the hour `wait` allows ("Max attempts exceeded"). Do not replace
the question with a fixed answer in an environment you have not independently
verified.

**Exclusions from VPC Block Public Access.** Where
[VPC Block Public Access](#vpc-block-public-access) is on and exclusions
were made for the deployment, they are in none of these stacks and stay
until someone deletes them. In the measured run (us-east-1, 2026-12-15) they
were deleted after `OpenWebUI-Compute` was gone and before
`OpenWebUI-Network` was asked, both read `delete-complete`, and the network
stack's subnets were then deleted. Whether `OpenWebUI-Network` deletes while
an exclusion of its subnets or VPC still stands is not measured. To keep
that order, answer the loop's question for `OpenWebUI-Network` with anything
but its name: the loop stops, and the subnets are still there to be read.
List the deployment's subnets with their VPC, and the Region's exclusions:

```bash
aws ec2 describe-subnets \
  --profile "$PROFILE" --region "$REGION" \
  --filters "Name=tag:aws:cloudformation:stack-name,Values=${STACK_PREFIX}Network" \
  --query 'Subnets[].[SubnetId,VpcId]' --output text
aws ec2 describe-vpc-block-public-access-exclusions \
  --profile "$PROFILE" --region "$REGION" --max-results 100 \
  --query 'VpcBlockPublicAccessExclusions[].[ExclusionId,ResourceArn,State]' \
  --output text
```

An exclusion is this deployment's when its `ResourceArn` ends in one of
those subnet ids or in the VPC's id. Delete each of them, with its id in the
first line:

```bash
EXCLUSION=vpcbpa-exclude-XXXXXXXXXXXXXXXXX
aws ec2 delete-vpc-block-public-access-exclusion \
  --profile "$PROFILE" --region "$REGION" --exclusion-id "$EXCLUSION"
```

List them again until each reads `delete-complete`, then run the loop again
and type the network stack's name. Do not delete them while
`OpenWebUI-Compute` stands: by AWS's statement CloudFront's connections to
the load balancer end when its subnets come under the block.

When it stops on a stack, read what CloudFormation could not delete:

```bash
aws cloudformation describe-stack-events \
  --profile "$PROFILE" --region "$REGION" --stack-name "$stack" \
  --query 'StackEvents[?ResourceStatus==`DELETE_FAILED`].[LogicalResourceId,ResourceStatusReason]' \
  --output text
```

- **`OpenWebUI-Data` on the database's security group** ("has a dependent
  object"). The database is retained when its stack is deleted and still
  uses the group, so on a deployment that has its database the stack ends in
  `DELETE_FAILED`, with `OpenWebUI-Network` still standing. Decide what
  happens to the data first (the list below), then run the loop again.
- **`OpenWebUI-Network` on its two private subnets** ("The subnet
  'subnet-…' has dependencies and cannot be deleted"), where Amazon GuardDuty
  manages the Runtime Monitoring agent for Fargate
  ([Amazon GuardDuty Runtime Monitoring](#amazon-guardduty-runtime-monitoring)).
  GuardDuty made an interface endpoint and a security group in the VPC for
  the agent; they are in no stack, and AWS states that GuardDuty deletes
  them only after Runtime Monitoring is disabled, and gives this error as
  what a CDK stack then shows
  ([Using Infrastructure as Code (IaC) with GuardDuty automated security agents](https://docs.aws.amazon.com/guardduty/latest/ug/using-iac-with-gdu-automated-agents-runtime-monitoring.html)).
  Measured in one run (us-east-1, 2026-12-15): the stack ended in
  `DELETE_FAILED` on both private subnets, and was deleted at the next ask
  once the endpoint and then the group had been deleted by hand. By then
  `OpenWebUI-Compute` is gone, so no task of the deployment uses the
  endpoint. Read the two, by the tag GuardDuty gives them:

  ```bash
  VPC=$(aws ec2 describe-vpcs \
    --profile "$PROFILE" --region "$REGION" \
    --filters "Name=tag:aws:cloudformation:stack-name,Values=${STACK_PREFIX}Network" \
    --query 'Vpcs[0].VpcId' --output text)
  aws ec2 describe-vpc-endpoints \
    --profile "$PROFILE" --region "$REGION" \
    --filters "Name=vpc-id,Values=$VPC" "Name=tag:GuardDutyManaged,Values=true" \
    --query 'VpcEndpoints[].[VpcEndpointId,ServiceName,State]' --output text
  aws ec2 describe-security-groups \
    --profile "$PROFILE" --region "$REGION" \
    --filters "Name=vpc-id,Values=$VPC" "Name=tag:GuardDutyManaged,Values=true" \
    --query 'SecurityGroups[].[GroupId,GroupName]' --output text
  ```

  The endpoint's service ends in `guardduty-data` and the group is named
  `GuardDutyManagedSecurityGroup-<vpc id>`. Delete the endpoint, with its id
  in the first line:

  ```bash
  ENDPOINT=vpce-XXXXXXXXXXXXXXXXX
  aws ec2 delete-vpc-endpoints \
    --profile "$PROFILE" --region "$REGION" --vpc-endpoint-ids "$ENDPOINT"
  ```

  Run the reads again until the endpoint is no longer listed (it read
  `deleting` for about two minutes in that run); the group cannot be deleted
  before. Then delete the group, and run the loop again:

  ```bash
  GROUP=sg-XXXXXXXXXXXXXXXXX
  aws ec2 delete-security-group \
    --profile "$PROFILE" --region "$REGION" --group-id "$GROUP"
  ```

- **`OpenWebUI-Metering` on one `AWS::Lambda::Permission`** ("The function
  could not be updated due to a concurrent update operation", status code
  409). Nothing has to be changed: run the loop again. Measured in the same
  run: the stack read `DELETE_FAILED` at the first ask and was deleted at
  the second, about a minute after it was asked. In a later run, of the
  module's removal alone, all 16 permissions of the admin API were refused
  at once; what took the stack out there, and what to do where the loop
  stops on it a second time, is in
  [De-wire the module](METERING.md#de-wire-the-module).
- **A stack of your own reads from one of these.** Where a stack outside this
  list imports an export of the stack, CloudFormation cancels the deletion
  and the stack keeps the status it had, so nothing is listed above. The
  `wait` then ends with an error at once for a stack in `UPDATE_COMPLETE`;
  for one in `CREATE_COMPLETE` it does not return (it gives up after an
  hour): interrupt it. Run the loop again: the stack's line then reads
  "Delete canceled. Cannot delete export … as it is in use by …", with the
  name of the stack to remove or change first.
- **A stack with [`terminationProtection`](#stacks-termination-protection)
  on** refuses the deletion. Turn the protection off first, for every stack
  of the deployment (a stack that is not there answers "does not exist"),
  which changes nothing else:

  ```bash
  for name in Compute Metering Gateway Auth Data Network; do
    aws cloudformation update-termination-protection \
        --no-enable-termination-protection \
        --stack-name "$STACK_PREFIX$name" \
        --profile "$PROFILE" --region "$REGION"
  done
  ```

  A deploy with the setting `off` does the same, and also rolls out whatever
  else differs between the checkout and the deployment.

The profile needs these permissions, one for each kind of call the section
makes, and nothing else. The Amazon EC2 ones are needed only for the two
cases their rows name:

| Permission | Which command |
|---|---|
| `cloudformation:DescribeStacks` | The inventory; the loop's read of each stack; `wait stack-delete-complete`, which polls the same call. |
| `cloudformation:ListStacks` | The inventory only: it names no stack, so it reads every stack of the Region, and CloudFormation asks for this permission as well ([DescribeStacks, `StackName`](https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_DescribeStacks.html)). |
| `cloudformation:DeleteStack` | The loop. |
| `cloudformation:DescribeStackEvents` | The read of what CloudFormation could not delete. |
| `cloudformation:UpdateTerminationProtection` | The protection step, only for a deployment that has it on. |
| `ec2:DescribeSubnets` | The deployment's subnets and VPC, only where exclusions from VPC Block Public Access were made for it. |
| `ec2:DescribeVpcBlockPublicAccessExclusions` | The list of exclusions, in the same case. |
| `ec2:DeleteVpcBlockPublicAccessExclusion` | The delete of each of them. |
| `ec2:DescribeVpcs` | The VPC's id, only where the network stack stops on GuardDuty's endpoint and group. |
| `ec2:DescribeVpcEndpoints` | The read of the endpoint, in the same case. |
| `ec2:DescribeSecurityGroups` | The read of the group. |
| `ec2:DeleteVpcEndpoints` | The delete of the endpoint. |
| `ec2:DeleteSecurityGroup` | The delete of the group. |

`aws sts get-caller-identity` needs no permission.

CloudFormation deletes each stack under the role that deployed it: `cdk
deploy` hands every stack the CloudFormation execution role of the CDK
bootstrap stack (`CDKToolkit`), and CloudFormation keeps using the role a
stack was given for every later operation on it, for anyone who is allowed
that operation, whether or not they may pass the role
([CloudFormation service role](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/using-iam-servicerole.html)).
So the profile needs neither `iam:PassRole` nor any permission on the
resources in the stacks, and the commands name no role. The exclusions and
GuardDuty's endpoint and group are in no stack, which is why their rows are
in the table. Leave the bootstrap
stack in place until these are gone. A stack that was created with no role
(`aws cloudformation describe-stacks --profile "$PROFILE" --region "$REGION"
--stack-name <stack> --query 'Stacks[0].RoleARN' --output text` answers
`None`) is deleted with the profile's own permissions instead
([DeleteStack, `RoleARN`](https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_DeleteStack.html)),
and the profile then needs the delete permission of every resource in it.

After stack removal, inventory and deliberately handle:

- retained Aurora clusters/snapshots and deletion protection;
- retained Cognito user pools/users (the pool has deletion protection on);
- retained or non-empty S3 buckets and object versions, the uploads bucket
  and the distribution's access-log bucket among them (both are retained;
  the uploads bucket keeps earlier versions of an object for 35 days);
- Secrets Manager secrets and recovery windows;
- CloudWatch log groups, alarms, dashboards, and SNS subscriptions;
- any Mantle Projects: archived ones, and active ones the provisioner did not
  archive (see [Team attribution](METERING.md#team-attribution));
- the metering table, which is retained when its stack is deleted and has
  deletion protection on, and its backups (see [The table outlives the stack](METERING.md#the-table-outlives-the-stack));
  and
- NAT, endpoints, ENIs, or network resources blocked by retained dependencies.

Do not disable deletion protection or remove retained data merely to make a
cleanup command green. Decide and document the data outcome first.

## Related guidance

- [Gateway architecture and model lanes](GATEWAY_INTEGRATION_GUIDE.md)
- [Metering contract and operations](METERING.md)
- [Open WebUI upgrades and rollback](UPGRADE_RUNBOOK.md)
- [Cost planning](COSTS.md)
- [Infrastructure maintainer notes](../infra/README.md)
