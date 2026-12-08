# Third-Party Licenses

## Open WebUI

This sample deploys [Open WebUI](https://github.com/open-webui/open-webui),
copyright (c) 2023- Open WebUI Inc. [Created by Timothy Jaeryang Baek].
Open WebUI is obtained at deploy time from its official distribution
channels and is not redistributed in this repository. Its license lineage is
MIT → BSD-3-Clause → the current "Open WebUI License" (per upstream's
`LICENSE_NOTICE`). The full license text, as published upstream at the time
of this writing, follows verbatim (note: its "Contributor License Agreement" sentence governs
contributions to the upstream Open WebUI project, not to this repository —
this sample has no CLA; see CONTRIBUTING.md):

```
Open WebUI License

Copyright (c) 2023- Open WebUI Inc. [Created by Timothy Jaeryang Baek]
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

4. Notwithstanding any other provision of this License, and as a material
   condition of the rights granted herein, licensees are strictly prohibited
   from altering, removing, obscuring, or replacing any "Open WebUI"
   branding, including but not limited to the name, logo, or any visual,
   textual, or symbolic identifiers that distinguish the software and its
   interfaces, in any deployment or distribution, except in the following
   circumstances: (i) deployments or distributions where the total number
   of end users (defined as individual natural persons with direct access
   to the application) does not exceed fifty (50) within any rolling
   thirty (30) day period; (ii) the licensee has obtained specific prior
   written permission from the copyright holder; or (iii) where the
   licensee has obtained a duly executed enterprise license expressly
   permitting such modification. For all other cases, any removal or
   alteration of the "Open WebUI" branding shall constitute a material
   breach of license.

Materials governed by prior licenses retain those original license
terms, as specified in LICENSE_HISTORY.

By contributing to this project, you agree to the project's Contributor
License Agreement (CONTRIBUTOR_LICENSE_AGREEMENT).

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

## Dependency trees

This sample does not redistribute Open WebUI's Python or npm dependency trees;
they are pulled by the official container image / upstream build process per
upstream's own manifests.

## AWS-side third-party dependencies (infra/)

| Package | License | Source |
|---|---|---|
| aws-cdk-lib | Apache-2.0 | npmjs.org |
| constructs | Apache-2.0 | npmjs.org |
| aws-cdk (CLI) | Apache-2.0 | npmjs.org |
| typescript | Apache-2.0 | npmjs.org |
| ts-node | MIT | npmjs.org |
| @types/node | MIT | npmjs.org |
| jest, ts-jest, @types/jest (tests) | MIT | npmjs.org |

## Metering admin console dependencies (console/ — only built when `--metering`)

The opt-in metering module's admin console is a static React SPA
(docs/plans/metering-admin-console/). Its dependencies are built into static
assets at deploy time and served from S3/CloudFront; none run server-side.

| Package | License | Source |
|---|---|---|
| react, react-dom | MIT | npmjs.org |
| @cloudscape-design/components | Apache-2.0 | npmjs.org |
| @cloudscape-design/global-styles | Apache-2.0 | npmjs.org |
| react-router-dom | MIT | npmjs.org |
| oidc-client-ts | MIT | npmjs.org |
| react-oidc-context | MIT | npmjs.org |
| vite, @vitejs/plugin-react | MIT | npmjs.org |

The sample adds no Python dependencies to the container: the Claude pipe and
seeder use the boto3 version already shipped in the official Open WebUI image.
(At deploy time, `deploy.sh` vendors, with
`scripts/vendor-gateway-packages.sh`, boto3/botocore — and requests, for the
opt-in refresher — into the gateway Lambda assets per their `requirements.txt`
files; Apache-2.0, not redistributed in this repository.)

## Metering pricing data (opt-in module, runtime fetch)

The metering pricing refresher fetches one public, no-auth price source at
runtime (not vendored/redistributed):

| Source | License | Use |
|---|---|---|
| AWS Price List Bulk API (`pricing.us-east-1.amazonaws.com` offer files) | AWS Site Terms | authoritative AWS-published Bedrock rates |

Models without an AWS-published rate are honestly unpriced until an operator
enters a rate — no third-party price feed is consulted. See
`.kiro/specs/metering-pricing-single-source/design.md`.
