#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
set -euo pipefail

# Load nvm if available (needed for correct Node version in non-login shells)
export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
if [[ -s "$NVM_DIR/nvm.sh" ]]; then
  source "$NVM_DIR/nvm.sh"
  nvm use 22 --silent 2>/dev/null || nvm use 20 --silent 2>/dev/null || true
fi

# ============================================================
# Open WebUI — AWS End-to-End Deployment Script
# ============================================================
# A wrapper that ends at `cdk deploy`: the stacks carry the whole deployment
# (the application's address, its settings, the app client's callback and
# secret), so this script changes nothing in AWS by itself. What it adds is
# the input the stacks need: it reads .env, pins the image to a digest, keeps
# both in infra/deploy.config.json, and runs `cdk deploy`.
#
# This sample runs the UNMODIFIED official Open WebUI image. There is no image
# build. The version is the digest pinned in infra/deploy.config.json; it
# changes only when you say so (OPEN_WEBUI_IMAGE in .env, --image, or
# --image-latest), resolved by scripts/resolve-owui-image.py. The Amazon
# Bedrock integration is the AgentCore inference gateway (GatewayStack) plus a
# pipe function + two OpenAI connections seeded into the app database at
# container start.
#
# Usage:
#   ./deploy.sh --image-latest               # First deploy: pin the newest release
#   ./deploy.sh                              # Redeploy with the pinned image and .env settings
#   ./deploy.sh --environment dev            # The OpenWebUI-Dev-* stacks
#   ./deploy.sh --profile prod --region us-west-2
#   ./deploy.sh --help
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$SCRIPT_DIR/infra"
ENV_FILE="$SCRIPT_DIR/.env"
ENV_FILE_GIVEN=false
SKIP_CONFIRM=false

# Defaults (overridden by .env, then CLI args)
AWS_PROFILE=""
AWS_REGION="us-east-1"
APP_DOMAIN=""
CERTIFICATE_ARN=""
FARGATE_CPU=1024
FARGATE_MEMORY=2048
METERING=off
METERING_MODE=enforce
METERING_GSI_PHASE=""
SELF_SIGNUP=off
WAF=off
SERVICE_STOPPED=off
GATEWAY_GROUP_CHECK=""
SKIP_CDK_BOOTSTRAP=false
FORCE_CDK_BOOTSTRAP=false
ENVIRONMENT=""
APP_HOST=""
IMAGE_LATEST=false
NETWORK_ONLY=false
IGNORE_VPC_BPA=false

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

log()   { echo -e "${GREEN}[✓]${NC} $*"; }
warn()  { echo -e "${YELLOW}[!]${NC} $*"; }
err()   { echo -e "${RED}[✗]${NC} $*" >&2; }
info()  { echo -e "${CYAN}[→]${NC} $*"; }
header(){ echo -e "\n${BOLD}═══ $* ═══${NC}\n"; }

usage() {
  local exit_code="${1:-0}"
  cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  --profile NAME       AWS CLI profile name
  --region REGION      AWS region (default: us-east-1)
  --domain DOMAIN      Custom domain (e.g., oui.example.com)
  --cert-arn ARN       ACM certificate ARN for custom domain (us-east-1)
  --cpu CPU            Fargate CPU units (default: 1024)
  --memory MEM         Fargate memory MiB (default: 2048)
  --env-file FILE      Path to .env file (default: .env)
  --environment ENV    dev or prod: the OpenWebUI-Dev-* / OpenWebUI-Prod-* stacks
                        and their prefixed resource names (default: OpenWebUI-*)
  --image REF          Open WebUI image to pin, as OPEN_WEBUI_IMAGE in .env:
                        ghcr.io/open-webui/open-webui:vX.Y.Z or …@sha256:<digest>
  --image-latest       Pin the newest official Open WebUI release
  --app-host HOST      The application's host when there is no custom domain
                        (the distribution's name). Kept after the first deploy;
                        needed only to correct it.
  --bootstrap          Run "cdk bootstrap" even when the account and region are
                        already at the version the pinned CDK CLI brings
  --skip-bootstrap     Never run "cdk bootstrap", and do not read the version
                        (default: one read, and bootstrap only when it is needed)
  --network-only       Deploy the network stack alone and stop: the VPC and its
                        private subnets, which an exclusion from VPC Block
                        Public Access has to name before the other stacks are
                        made (see the guide, "VPC Block Public Access")
  --ignore-vpc-block-public-access
                        Deploy although VPC Block Public Access is on in the
                        Region and the script found neither the deployment's
                        private subnets nor its VPC excluded (default: stop
                        before anything is made)
  --metering           Enable the opt-in metering/quota module (docs/METERING.md)
  --metering-detach    The first of the three steps that take the metering module
                        out of a deployment made with --metering: everything is
                        deployed as without metering, and the Auth and Gateway
                        stacks keep what the Metering stack still reads. Then
                        delete the Metering stack, then deploy without either
                        option (docs/METERING.md, "De-wire the module")
  --metering-mode MODE  Metering decision mode: enforce (default) or observe
  --metering-gsi-phase N
                        Metering upgrade phase: 1 adds only the first console GSI
  --self-signup        Let people register their own Cognito account (default: off,
                        an administrator creates each account)
  --waf                Put an AWS WAF web ACL on the application's distribution
                        (default: off; a monthly charge, see README.md)
  --stopped            Deploy the service with no task running (this run only;
                        the next deploy without it starts the service again).
                        The first step of a release that forbids mixed
                        versions: docs/UPGRADE_RUNBOOK.md. While the service
                        runs it keeps the pinned image; once the service is
                        stopped, --stopped with the new image registers it
                        with no task, and the next deploy without --stopped
                        starts it and may not change the image.
  --no-gateway-group-check
                        Take the group check off the gateway (default: on, the
                        gateway refuses a token in none of the application's
                        groups; docs/AWS_DEPLOYMENT_GUIDE.md)
  --yes                Skip confirmation prompts
  --help               Show this help

No Docker or image build is involved — CDK deploys the unmodified official
Open WebUI image and provisions the AgentCore inference gateway. The image is
pinned by digest in infra/deploy.config.json and never changes by itself: the
first deploy needs --image-latest, --image or OPEN_WEBUI_IMAGE in .env (a
release reference with its vX.Y.Z tag, or an @sha256 digest), and so does
every upgrade — see
docs/UPGRADE_RUNBOOK.md.

The script ends at "cdk deploy". Application settings in .env (the names in
config/app-settings.json) are carried by the task definition; a changed
setting is deployed by running this script again. A new deployment without a
custom domain takes two "cdk deploy" runs: the second gives the app client the
distribution's address, which exists only after the first.
EOF
  exit "$exit_code"
}

# ── Parse CLI args ──────────────────────────────────────────
# CLI_SET records which variables the CLI set, so load_env_file won't let
# .env values silently clobber explicit flags (CLI > .env > defaults).
CLI_SET=""
while [[ $# -gt 0 ]]; do
  case $1 in
    --profile)       AWS_PROFILE="$2"; CLI_SET+=" AWS_PROFILE"; shift 2;;
    --region)        AWS_REGION="$2"; CLI_SET+=" AWS_REGION"; shift 2;;
    --domain)        APP_DOMAIN="$2"; CLI_SET+=" APP_DOMAIN"; shift 2;;
    --cert-arn)      CERTIFICATE_ARN="$2"; CLI_SET+=" CERTIFICATE_ARN"; shift 2;;
    --cpu)           FARGATE_CPU="$2"; CLI_SET+=" FARGATE_CPU"; shift 2;;
    --memory)        FARGATE_MEMORY="$2"; CLI_SET+=" FARGATE_MEMORY"; shift 2;;
    --env-file)      ENV_FILE="$2"; ENV_FILE_GIVEN=true; shift 2;;
    --environment)   ENVIRONMENT="$2"; shift 2;;
    --image)         OPEN_WEBUI_IMAGE="$2"; CLI_SET+=" OPEN_WEBUI_IMAGE"; shift 2;;
    --image-latest)  IMAGE_LATEST=true; shift;;
    --app-host)      APP_HOST="$2"; shift 2;;
    --bootstrap)     FORCE_CDK_BOOTSTRAP=true; shift;;
    --skip-bootstrap) SKIP_CDK_BOOTSTRAP=true; shift;;
    --network-only)  NETWORK_ONLY=true; shift;;
    --ignore-vpc-block-public-access) IGNORE_VPC_BPA=true; shift;;
    --env-only|--skip-cdk)
      err "$1 was removed: this script no longer changes the service outside CloudFormation."
      err "Edit .env and run ./deploy.sh; cdk deploy rolls the service to the new settings."
      exit 1;;
    --metering)      METERING=on; CLI_SET+=" METERING"; shift;;
    --metering-detach) METERING=detach; CLI_SET+=" METERING"; shift;;
    --metering-mode) METERING_MODE="$2"; CLI_SET+=" METERING_MODE"; shift 2;;
    --metering-gsi-phase) METERING_GSI_PHASE="$2"; CLI_SET+=" METERING_GSI_PHASE"; shift 2;;
    --self-signup)   SELF_SIGNUP=on; CLI_SET+=" SELF_SIGNUP"; shift;;
    --waf)           WAF=on; CLI_SET+=" WAF"; shift;;
    --stopped)       SERVICE_STOPPED=on; CLI_SET+=" SERVICE_STOPPED"; shift;;
    --no-gateway-group-check) GATEWAY_GROUP_CHECK=off; CLI_SET+=" GATEWAY_GROUP_CHECK"; shift;;
    --yes)           SKIP_CONFIRM=true; shift;;
    --help)          usage 0;;
    *) err "Unknown option: $1"; usage 1;;
  esac
done

# ── Load .env file ──────────────────────────────────────────
# These are set by flags only: a line of the same name in .env is not read
# (ENVIRONMENT=dev there would otherwise choose the stacks).
FLAGS_ONLY=" ENVIRONMENT APP_HOST IMAGE_LATEST ENV_FILE ENV_FILE_GIVEN ENV_FILE_IMAGE FORCE_CDK_BOOTSTRAP NETWORK_ONLY IGNORE_VPC_BPA "
ENV_FILE_IMAGE=""
ENV_FILE_METERING=""
load_env_file() {
  if [[ -f "$ENV_FILE" ]]; then
    info "Loading configuration from $ENV_FILE"
    # Read .env, skip comments and blank lines, export all vars
    while IFS='=' read -r key value; do
      # Skip comments and empty lines
      [[ -z "$key" || "$key" =~ ^[[:space:]]*# ]] && continue
      # Strip leading/trailing whitespace from key
      key=$(echo "$key" | xargs)
      # Strip surrounding quotes from value
      value=$(echo "$value" | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//")
      [[ "$FLAGS_ONLY" == *" $key "* ]] && continue
      [[ "$key" == "OPEN_WEBUI_IMAGE" ]] && ENV_FILE_IMAGE="$value"
      [[ "$key" == "METERING" ]] && ENV_FILE_METERING="$value"
      # CLI flags win over .env for the variables they set
      [[ " $CLI_SET " == *" $key "* ]] && continue
      export "$key=$value" 2>/dev/null || true
    done < "$ENV_FILE"
    log "Loaded .env configuration"
  elif [[ "$ENV_FILE_GIVEN" == "true" ]]; then
    # Deploying without it would remove every application setting it holds.
    err "--env-file $ENV_FILE: no such file."
    exit 1
  else
    warn "No .env file found at $ENV_FILE"
    if [[ -f "$SCRIPT_DIR/.env.example" ]]; then
      info "Copy .env.example to .env and configure it:"
      info "  cp .env.example .env && \$EDITOR .env"
    fi
  fi
}

load_env_file

# Override from .env if CLI didn't set them
AWS_PROFILE="${AWS_PROFILE:-${AWS_DEPLOY_PROFILE:-}}"
AWS_REGION="${AWS_REGION:-${BEDROCK_REGION:-us-east-1}}"
METERING="${METERING:-off}"
# The deploy after --metering-detach names no metering option: with METERING=on
# still in the file it would wire the module again, onto a deployment whose
# Metering stack has just been deleted.
if [[ "$METERING" == "detach" && "$ENV_FILE_METERING" == "on" ]]; then
  err "$ENV_FILE sets METERING=on, and this run takes the module out (--metering-detach)."
  err "Take that line out of the file first: the deploy that ends the three steps reads it."
  exit 1
fi
METERING_MODE="${METERING_MODE:-enforce}"
METERING_GSI_PHASE="${METERING_GSI_PHASE:-}"
SELF_SIGNUP="${SELF_SIGNUP:-off}"
WAF="${WAF:-off}"
SERVICE_STOPPED="${SERVICE_STOPPED:-off}"
GATEWAY_GROUP_CHECK="${GATEWAY_GROUP_CHECK:-}"

case "$ENVIRONMENT" in
  "")   STACK_PREFIX="OpenWebUI-";;
  dev)  STACK_PREFIX="OpenWebUI-Dev-";;
  prod) STACK_PREFIX="OpenWebUI-Prod-";;
  *) err "--environment must be 'dev' or 'prod' (got '$ENVIRONMENT')."; exit 1;;
esac
# The key of this deployment's value in infra/deploy.config.json: the plain
# name for the default deployment, devAppHost, prodOpenWebuiImage, … for a
# named environment (bin/app.ts reads them the same way). One deployment's
# address, domain, image and settings are never another's.
config_key() {
  if [[ -z "$ENVIRONMENT" ]]; then
    echo "$1"
  else
    echo "${ENVIRONMENT}$(echo "${1:0:1}" | tr '[:lower:]' '[:upper:]')${1:1}"
  fi
}
APP_HOST_KEY="$(config_key appHost)"
if [[ "$IMAGE_LATEST" == "true" && " $CLI_SET " == *" OPEN_WEBUI_IMAGE "* ]]; then
  err "--image and --image-latest exclude each other."
  exit 1
fi
if [[ -n "$ENV_FILE_IMAGE" ]] && [[ "$IMAGE_LATEST" == "true" || " $CLI_SET " == *" OPEN_WEBUI_IMAGE "* ]]; then
  # The .env line is read on every deploy: the next one without the flag
  # would go back to it, on a database the newer image has migrated.
  err "$ENV_FILE sets OPEN_WEBUI_IMAGE, and this run names another image with a flag."
  err "Remove that line (the flag's image is then kept in infra/deploy.config.json), or change the line and drop the flag."
  exit 1
fi
if [[ "$FORCE_CDK_BOOTSTRAP" == "true" && "$SKIP_CDK_BOOTSTRAP" == "true" ]]; then
  err "--bootstrap and --skip-bootstrap exclude each other."
  exit 1
fi
if [[ "$SELF_SIGNUP" != "on" && "$SELF_SIGNUP" != "off" ]]; then
  err "SELF_SIGNUP must be 'on' or 'off' (got '$SELF_SIGNUP')."
  exit 1
fi
if [[ "$WAF" != "on" && "$WAF" != "off" ]]; then
  err "WAF must be 'on' or 'off' (got '$WAF')."
  exit 1
fi
if [[ "$SERVICE_STOPPED" != "on" && "$SERVICE_STOPPED" != "off" ]]; then
  err "SERVICE_STOPPED must be 'on' or 'off' (got '$SERVICE_STOPPED')."
  exit 1
fi
if [[ -n "$GATEWAY_GROUP_CHECK" && "$GATEWAY_GROUP_CHECK" != "on" && "$GATEWAY_GROUP_CHECK" != "off" ]]; then
  err "GATEWAY_GROUP_CHECK must be 'on' or 'off' (got '$GATEWAY_GROUP_CHECK')."
  exit 1
fi
if [[ "$METERING" != "on" && "$METERING" != "off" && "$METERING" != "detach" ]]; then
  err "METERING must be 'on', 'off' or 'detach' (got '$METERING')."
  exit 1
fi
if [[ "$METERING_MODE" != "enforce" && "$METERING_MODE" != "observe" ]]; then
  err "METERING_MODE/--metering-mode must be 'enforce' or 'observe' (got '$METERING_MODE')."
  exit 1
fi
if [[ -n "$METERING_GSI_PHASE" && "$METERING_GSI_PHASE" != "1" ]]; then
  err "METERING_GSI_PHASE/--metering-gsi-phase currently accepts only '1'."
  exit 1
fi

# Sandbox override: when USE_AMBIENT_CREDS=1, ignore any profile and use the
# ambient default credentials (AWS_SHARED_CREDENTIALS_FILE) for both the CLI and
# the CDK Node SDK. The sandbox vends creds to the default profile and blocks
# `aws configure export-credentials`, so a profile-based export yields nothing
# and CDK fails with NoCredentials.
if [[ "${USE_AMBIENT_CREDS:-0}" == "1" ]]; then
  AWS_PROFILE=""
fi

# ── Helpers ─────────────────────────────────────────────────
aws_cmd() {
  if [[ -n "$AWS_PROFILE" ]]; then
    aws --profile "$AWS_PROFILE" --region "$AWS_REGION" "$@"
  else
    aws --region "$AWS_REGION" "$@"
  fi
}

export_aws_credentials() {
  if [[ -n "$AWS_PROFILE" ]]; then
    local creds
    if ! creds=$(aws --profile "$AWS_PROFILE" configure export-credentials --format env 2>/dev/null); then
      err "Could not export credentials for profile '$AWS_PROFILE'; refusing to let CDK use a different chain."
      exit 1
    fi
    # $creds is the AWS CLI's text, not this script's: lines of the form
    # `export AWS_ACCESS_KEY_ID=value`. A profile can take its values from
    # another program (credential_process), so the text is read, never run:
    # the names below are exported with the value as it is written.
    unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_CREDENTIAL_EXPIRATION
    local line name value
    while IFS= read -r line; do
      line="${line%$'\r'}"
      [[ "$line" == "export "*=* ]] || continue
      line="${line#export }"
      name="${line%%=*}"
      value="${line#*=}"
      case "$name" in
        AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|AWS_CREDENTIAL_EXPIRATION)
          export "$name=$value";;
      esac
    done <<< "$creds"
    if [[ -z "${AWS_ACCESS_KEY_ID:-}" || -z "${AWS_SECRET_ACCESS_KEY:-}" ]]; then
      err "The credentials exported for profile '$AWS_PROFILE' hold no access key; refusing to let CDK use a different chain."
      exit 1
    fi
    export AWS_PROFILE
  fi
}

# The prompt helpers store what was typed as it was typed. `printf -v` assigns
# without evaluating the value (bash 3.1 and later; macOS ships 3.2), so a
# `$(...)`, a backtick or a quote in an answer, or in a value .env gave, is
# text and runs nothing. $1 is always a name this script wrote.
prompt() {
  local var_name="$1" prompt_text="$2" default="$3"
  local current_val="${!var_name:-$default}"
  local input=""
  # Non-interactive (--yes): keep the current/default value without reading stdin.
  if [[ "$SKIP_CONFIRM" == "true" ]]; then
    printf -v "$var_name" '%s' "$current_val"
    return 0
  fi
  if [[ -n "$current_val" ]]; then
    read -rp "$(echo -e "${CYAN}?${NC}") $prompt_text [${current_val}]: " input
    printf -v "$var_name" '%s' "${input:-$current_val}"
  else
    read -rp "$(echo -e "${CYAN}?${NC}") $prompt_text: " input
    printf -v "$var_name" '%s' "$input"
  fi
}

prompt_select() {
  local var_name="$1" prompt_text="$2"
  shift 2
  local options=("$@")
  # Non-interactive (--yes): keep the current value (or first option) without stdin.
  if [[ "$SKIP_CONFIRM" == "true" ]]; then
    local current_val="${!var_name:-${options[0]}}"
    printf -v "$var_name" '%s' "$current_val"
    return 0
  fi
  echo -e "${CYAN}?${NC} $prompt_text"
  for i in "${!options[@]}"; do
    echo "  $((i+1))) ${options[$i]}"
  done
  local choice
  read -rp "  Select [1]: " choice
  choice="${choice:-1}"
  # The answer is used as a number, and bash evaluates what stands in an
  # arithmetic expression: only digits naming one of the options get there.
  if [[ ! "$choice" =~ ^[0-9]{1,4}$ ]] || (( 10#$choice < 1 || 10#$choice > ${#options[@]} )); then
    err "Not one of the choices 1 to ${#options[@]}."
    exit 1
  fi
  printf -v "$var_name" '%s' "${options[$((10#$choice-1))]}"
}

confirm() {
  if [[ "$SKIP_CONFIRM" == "true" ]]; then return 0; fi
  local msg="${1:-Continue?}"
  read -rp "$(echo -e "${YELLOW}?${NC}") $msg [Y/n]: " yn
  [[ -z "$yn" || "$yn" =~ ^[Yy] ]]
}

# infra/deploy.config.json: what this script keeps between runs and bin/app.ts
# reads (CLI context overrides it). Values travel in the environment, never
# inside the Python source.
DEPLOY_CONFIG="$INFRA_DIR/deploy.config.json"
config_get() {
  CONFIG_PATH="$DEPLOY_CONFIG" CONFIG_KEY="$1" python3 - <<'PYEOF'
import json, os
try:
    with open(os.environ['CONFIG_PATH']) as f:
        value = json.load(f).get(os.environ['CONFIG_KEY'], '')
except OSError:
    value = ''
print(value if isinstance(value, str) else '')
PYEOF
}
# A file that is there but is not a JSON object stops the deploy: reading it
# as empty would deploy without the saved image, address and domain.
check_deploy_config() {
  CONFIG_PATH="$DEPLOY_CONFIG" python3 - <<'PYEOF' || { err "$DEPLOY_CONFIG is not a JSON object: correct it or remove it."; exit 1; }
import json, os, sys
path = os.environ['CONFIG_PATH']
if os.path.exists(path):
    try:
        with open(path) as f:
            ok = isinstance(json.load(f), dict)
    except ValueError:
        ok = False
    sys.exit(0 if ok else 1)
PYEOF
}
check_deploy_config
# config_set KEY VALUE [json]: VALUE is a string, or JSON when "json" is given.
# An empty string leaves the key as it is.
config_set() {
  CONFIG_PATH="$DEPLOY_CONFIG" CONFIG_KEY="$1" CONFIG_VALUE="$2" CONFIG_JSON="${3:-}" python3 - <<'PYEOF'
import json, os
path = os.environ['CONFIG_PATH']
config = {}
try:
    with open(path) as f:
        config = json.load(f)
except OSError:
    pass
value = os.environ['CONFIG_VALUE']
if os.environ['CONFIG_JSON']:
    config[os.environ['CONFIG_KEY']] = json.loads(value)
elif value:
    config[os.environ['CONFIG_KEY']] = value
with open(path, 'w') as f:
    json.dump(config, f, indent=2)
    f.write('\n')
PYEOF
}

# One output of one stack, from the file `cdk deploy --outputs-file` wrote.
deployed_output() {
  OUTPUTS_PATH="$1" OUTPUT_STACK="$2" OUTPUT_KEY="$3" python3 - <<'PYEOF'
import json, os
try:
    with open(os.environ['OUTPUTS_PATH']) as f:
        outputs = json.load(f)
except (OSError, ValueError):
    outputs = {}
print(outputs.get(os.environ['OUTPUT_STACK'], {}).get(os.environ['OUTPUT_KEY'], ''))
PYEOF
}

check_command() {
  if ! command -v "$1" &>/dev/null; then
    err "$1 is required but not installed."
    exit 1
  fi
}

# ── Preflight checks ───────────────────────────────────────
header "Preflight Checks"

# No Docker required: this sample runs the unmodified official Open WebUI
# image (pinned by digest in infra/deploy.config.json). The Bedrock integration is the AgentCore inference gateway +
# a pipe function seeded at container start. python3 is used for the image
# resolution, the .env settings check and the deploy.config.json writes.
for cmd in aws node npm python3; do
  check_command "$cmd"
  log "$cmd found: $(command -v "$cmd")"
done
NODE_MAJOR=$(node -p 'Number(process.versions.node.split(".")[0])')
if [[ "$NODE_MAJOR" -lt 20 ]]; then
  err "Node.js 20 or newer is required (found $(node --version))."
  exit 1
fi
if ! python3 -m pip --version >/dev/null 2>&1; then
  err "python3 pip is required before bootstrap (install it for $(python3 --version 2>&1))."
  exit 1
fi
log "python3 pip found"

# Prefer the CDK CLI pinned in infra/devDependencies over any global install.
# aws-cdk-lib emits a cloud-assembly schema version that only a recent-enough
# CLI can read, so a stale global `cdk` aborts the deploy with a schema-version
# mismatch ("Maximum schema version supported is …"). `npm ci` runs in
# $INFRA_DIR before the first CDK call below, so the pinned CLI is present by
# the time it is actually invoked.
CDK="npx cdk"
PINNED_CDK_VERSION="$( (cd "$INFRA_DIR" && npx --no-install cdk --version) 2>/dev/null || true )"
if [[ -n "$PINNED_CDK_VERSION" ]]; then
  log "cdk (repo-pinned): $PINNED_CDK_VERSION"
else
  info "Repo-pinned CDK CLI not installed yet; it installs with the infra deps."
fi
if command -v cdk &>/dev/null; then
  GLOBAL_CDK_VERSION="$(cdk --version 2>&1 | head -1 || true)"
  if [[ -n "$PINNED_CDK_VERSION" && "$GLOBAL_CDK_VERSION" != "$PINNED_CDK_VERSION" ]]; then
    info "Ignoring global cdk ($GLOBAL_CDK_VERSION) in favor of the repo pin."
  fi
fi

# ── Interactive configuration ───────────────────────────────
header "Configuration"

# Profile selection
if [[ -z "$AWS_PROFILE" ]]; then
  available_profiles=$(aws configure list-profiles 2>/dev/null || echo "default")
  # portable line-splitting (readarray needs bash>=4; macOS ships 3.2)
  profiles=()
  while IFS= read -r line; do [[ -n "$line" ]] && profiles+=("$line"); done <<< "$available_profiles"
  if [[ ${#profiles[@]} -gt 1 ]]; then
    prompt_select AWS_PROFILE "Select AWS profile:" "${profiles[@]}"
  elif [[ ${#profiles[@]} -eq 1 ]]; then
    AWS_PROFILE="${profiles[0]}"
    log "Using AWS profile: $AWS_PROFILE"
  else
    AWS_PROFILE=""
    log "No named AWS profiles found; using the ambient credential chain"
  fi
fi

# Region selection. The list below is examples, not exhaustive — check
# https://docs.aws.amazon.com/general/latest/gr/bedrock.html for current
# Bedrock regions, or pass --region explicitly.
BEDROCK_REGIONS=("$AWS_REGION" "us-east-1" "us-east-2" "us-west-2" "eu-west-1" "ap-southeast-1" "ap-northeast-1")
prompt_select AWS_REGION "Select AWS region (must support Bedrock; current: $AWS_REGION):" "${BEDROCK_REGIONS[@]}"

# Domain
prompt APP_DOMAIN "Custom domain name (leave blank to use CloudFront default domain)" ""
if [[ -n "$APP_DOMAIN" && -z "$CERTIFICATE_ARN" ]]; then
  prompt CERTIFICATE_ARN "ACM certificate ARN for $APP_DOMAIN (must be in us-east-1)" ""
  if [[ -z "$CERTIFICATE_ARN" ]]; then
    warn "No certificate ARN provided — falling back to CloudFront default domain"
    APP_DOMAIN=""
  fi
fi

# Fargate sizing
prompt FARGATE_CPU "Fargate CPU units (256/512/1024/2048/4096)" "$FARGATE_CPU"
prompt FARGATE_MEMORY "Fargate memory MiB (512–30720)" "$FARGATE_MEMORY"

# Validate credentials
info "Validating AWS credentials..."
ACCOUNT_ID="${DEPLOY_ACCOUNT_ID:-}"
if [[ -z "$ACCOUNT_ID" ]]; then
  ACCOUNT_ID=$(aws_cmd sts get-caller-identity --query Account --output text 2>/dev/null) || {
    err "Failed to validate AWS credentials for profile '$AWS_PROFILE' in region '$AWS_REGION'"
    exit 1
  }
fi
log "Authenticated as account $ACCOUNT_ID"

# Export credentials for CDK (SSO profiles need this), then verify that the
# exact exported/default chain CDK will use resolves to the account above.
export_aws_credentials
CDK_PROFILE_ARGS=()
if [[ -n "$AWS_PROFILE" ]]; then
  CDK_PROFILE_ARGS+=(--profile "$AWS_PROFILE")
fi
CDK_ACCOUNT_ID=$(aws --region "$AWS_REGION" sts get-caller-identity --query Account --output text 2>/dev/null) || {
  err "The credential chain exported for CDK cannot call STS."
  exit 1
}
if [[ "$CDK_ACCOUNT_ID" != "$ACCOUNT_ID" ]]; then
  err "Credential mismatch: validated account $ACCOUNT_ID but CDK chain resolves to $CDK_ACCOUNT_ID."
  exit 1
fi

# ── VPC Block Public Access ─────────────────────────────────
# A Region-wide setting of the account, often set for it by its organization
# (a declarative policy). While it is on, CloudFront refuses the VPC origin
# that ${STACK_PREFIX}Compute puts on the internal load balancer ("You can't
# update an endpoint group that has endpoints in a subnet with Block Public
# Access enabled"), and Compute is the last stack: it fails after the others
# are up and billed. So the mode is read here, before anything is made.
#   off                 the deploy goes on.
#   not off             the deploy stops, unless the load balancer's subnets
#                       are excluded from the block (allow-bidirectional,
#                       finished): every private subnet of the VPC that
#                       ${STACK_PREFIX}Network made, or that VPC itself. It
#                       also goes on when the run is --network-only (which
#                       makes that VPC and nothing else), or the operator said
#                       --ignore-vpc-block-public-access.
#   no answer           (the read is refused, or this AWS CLI does not know
#                       the call) the script says so and goes on.
# The script never makes an exclusion: the block is someone's decision, and
# opening it is theirs too.
VPC_BPA_GUIDE='docs/AWS_DEPLOYMENT_GUIDE.md, "VPC Block Public Access"'
# The mode the check read, for what --network-only says at its end.
VPC_BPA_MODE=""
vpc_bpa_options() {
  aws_cmd ec2 describe-vpc-block-public-access-options \
    --query 'VpcBlockPublicAccessOptions.[InternetGatewayBlockMode,ExclusionsAllowed]' \
    --output text 2>/dev/null
}
# The VPC of this deployment's network stack; nothing when there is none yet.
deployment_vpc() {
  local vpc
  vpc=$(aws_cmd ec2 describe-vpcs \
    --filters "Name=tag:aws:cloudformation:stack-name,Values=${STACK_PREFIX}Network" \
    --query 'Vpcs[0].VpcId' --output text 2>/dev/null) || return 1
  vpc="${vpc%$'\r'}"
  [[ "$vpc" =~ ^vpc-[0-9a-f]+$ ]] && echo "$vpc"
  return 0
}
# The private subnets of that VPC, on one line: the subnets the internal load
# balancer is placed in, which are the ones CloudFront's VPC origin reaches.
# The network stack's subnets carry the tag aws-cdk:subnet-type, "Private" on
# these (infra/test/network.test.ts holds that they are the load balancer's).
# Nothing when none is found.
deployment_private_subnets() {
  local found id subnets=""
  found=$(aws_cmd ec2 describe-subnets \
    --filters "Name=vpc-id,Values=$1" "Name=tag:aws:cloudformation:stack-name,Values=${STACK_PREFIX}Network" \
              "Name=tag:aws-cdk:subnet-type,Values=Private" \
    --query 'Subnets[].SubnetId' --output text 2>/dev/null) || return 1
  for id in ${found//$'\r'/}; do
    [[ "$id" =~ ^subnet-[0-9a-f]+$ ]] && subnets="${subnets:+$subnets }$id"
  done
  echo "$subnets"
  return 0
}
# The Region's allow-bidirectional exclusions, a line each: id, ARN of the VPC
# or subnet, State.
vpc_bpa_exclusions() {
  aws_cmd ec2 describe-vpc-block-public-access-exclusions --max-results 1000 \
    --query "VpcBlockPublicAccessExclusions[?InternetGatewayExclusionMode=='allow-bidirectional'].[ExclusionId,ResourceArn,State]" \
    --output text 2>/dev/null
}
# vpc_bpa_exclusion_of <VPC or subnet id> <those lines>: "done <id>" for a
# finished exclusion of it, else "pending <id> <State>" for one that is still
# being made or changed, else nothing. The states are those of the Amazon EC2
# API Reference, VpcBlockPublicAccessExclusion, "state": create-in-progress |
# create-complete | create-failed | update-in-progress | update-complete |
# update-failed | delete-in-progress | delete-complete | disable-in-progress |
# disable-complete. A failed, deleted or disabled one counts as none.
vpc_bpa_exclusion_of() {
  local id arn state pending=""
  while read -r id arn state; do
    state="${state%$'\r'}"
    [[ "$id" =~ ^[A-Za-z0-9-]+$ && "${arn##*/}" == "$1" ]] || continue
    case "$state" in
      create-complete|update-complete) echo "done $id"; return 0;;
      create-in-progress|update-in-progress) [[ -z "$pending" ]] && pending="pending $id $state";;
    esac
  done <<< "$2"
  [[ -n "$pending" ]] && echo "$pending"
  return 0
}
check_vpc_block_public_access() {
  local answer mode exclusions_allowed vpc="" unread=""
  if ! answer="$(vpc_bpa_options)"; then
    warn "Could not read VPC Block Public Access in $ACCOUNT_ID/$AWS_REGION (most often ec2:DescribeVpcBlockPublicAccessOptions"
    warn "is refused, or this AWS CLI does not know the call): going on without the check."
    warn "If it is on, ${STACK_PREFIX}Compute fails at its CloudFront VPC origin: $VPC_BPA_GUIDE."
    return 0
  fi
  read -r mode exclusions_allowed <<< "${answer%$'\r'}" || true
  VPC_BPA_MODE="$mode"
  case "$mode" in
    off) log "VPC Block Public Access is off in $ACCOUNT_ID/$AWS_REGION"; return 0;;
    block-ingress|block-bidirectional) ;;
    *)
      warn "VPC Block Public Access in $ACCOUNT_ID/$AWS_REGION: the read gave no mode this script knows ('$mode'): going on without the check."
      warn "If it is on, ${STACK_PREFIX}Compute fails at its CloudFront VPC origin: $VPC_BPA_GUIDE."
      return 0;;
  esac

  warn "VPC Block Public Access is on in $ACCOUNT_ID/$AWS_REGION (InternetGatewayBlockMode: $mode)."
  if [[ "$NETWORK_ONLY" == "true" ]]; then
    info "--network-only: this run makes ${STACK_PREFIX}Network alone, which has no CloudFront VPC origin."
    if [[ "$mode" == "block-bidirectional" ]]; then
      info "Whether ${STACK_PREFIX}Network deploys under block-bidirectional this sample has not measured."
    fi
    if [[ "$exclusions_allowed" == "not-allowed" ]]; then
      warn "This account may not make exclusions (ExclusionsAllowed: not-allowed), so the VPC this run makes"
      warn "(with its NAT gateways, billed) cannot be excluded until whoever set that allows it."
    fi
    return 0
  fi

  # What is excluded: the VPC, or each private subnet. `missing` are the
  # private subnets with no exclusion the check would accept, `waiting` the
  # exclusions it would accept once they are finished ("id (State) of what").
  local listing="" found="" state="" subnets="" subnet missing="" vpc_waiting="" subnet_waiting="" waiting_ids="" vpc_done=""
  if ! vpc="$(deployment_vpc)"; then
    unread="ec2:DescribeVpcs"
  elif [[ -n "$vpc" ]]; then
    if ! listing="$(vpc_bpa_exclusions)"; then
      unread="ec2:DescribeVpcBlockPublicAccessExclusions"
    else
      found="$(vpc_bpa_exclusion_of "$vpc" "$listing")"
      case "$found" in
        done\ *) vpc_done="${found#done }";;
        pending\ *)
          read -r _ found state <<< "$found"
          vpc_waiting="$found ($state) of the VPC $vpc"; waiting_ids="$found";;
      esac
    fi
    if [[ -z "$unread" && -z "$vpc_done" ]]; then
      # With an exclusion of the VPC on its way, the subnets are not needed to
      # say what to wait for: their read being refused is then no stop of its own.
      if ! subnets="$(deployment_private_subnets "$vpc")"; then
        if [[ -z "$vpc_waiting" ]]; then unread="ec2:DescribeSubnets"; fi
      fi
      for subnet in $subnets; do
        found="$(vpc_bpa_exclusion_of "$subnet" "$listing")"
        case "$found" in
          done\ *) ;;
          pending\ *)
            read -r _ found state <<< "$found"
            subnet_waiting="${subnet_waiting:+$subnet_waiting, }$found ($state) of the subnet $subnet"
            waiting_ids="${waiting_ids:+$waiting_ids }$found";;
          *) missing="${missing:+$missing }$subnet";;
        esac
      done
    fi
  fi
  if [[ -n "$vpc_done" ]]; then
    log "The deployment's VPC $vpc is excluded from it ($vpc_done, allow-bidirectional): going on."
    info "That a VPC origin is accepted under an exclusion of the whole VPC is AWS's statement; this sample has not measured it."
    return 0
  fi
  if [[ -z "$unread" && -n "$subnets" && -z "$missing" && -z "$subnet_waiting" ]]; then
    log "Each private subnet of the deployment's VPC $vpc is excluded from it (allow-bidirectional: $subnets): going on."
    if [[ "$mode" == "block-ingress" ]]; then
      info "Measured in one run of this sample (us-east-1, 2026-12-14 to 15, block-ingress): Compute completed with"
      info "each private subnet excluded and the VPC not. That run made its exclusions beside the deploy, not after this check."
    else
      warn "Not measured under block-bidirectional. By AWS's statement that mode also blocks the NAT gateways, which are in"
      warn "the public subnets and not excluded: the tasks then cannot pull the image. An exclusion of the VPC covers them."
    fi
    return 0
  fi
  # Every private subnet has an exclusion, finished or coming (or the VPC has
  # one coming): nothing is left to make, only to wait for.
  local only_waiting=false waiting="$vpc_waiting"
  if [[ -z "$unread" && ( -n "$vpc_waiting" || ( -n "$subnet_waiting" && -z "$missing" ) ) ]]; then
    only_waiting=true
  fi
  [[ -n "$subnet_waiting" ]] && waiting="${waiting:+$waiting, }$subnet_waiting"

  local go_on=false
  [[ "$IGNORE_VPC_BPA" == "true" ]] && go_on=true
  bpa_say() { if [[ "$go_on" == "true" ]]; then warn "$*"; else err "$*"; fi; }
  bpa_say "${STACK_PREFIX}Compute, the last stack, puts a CloudFront VPC origin on the internal load balancer,"
  bpa_say "and CloudFront refuses one in a subnet under the block. CloudFormation then shows:"
  bpa_say "  You can't update an endpoint group that has endpoints in a subnet with Block Public Access enabled"
  bpa_say "Compute rolls back, and the stacks made before it stay up and billed."
  if [[ -n "$unread" ]]; then
    bpa_say "Whether the load balancer's subnets are excluded could not be read ($unread refused; the check reads with"
    bpa_say "ec2:DescribeVpcs, ec2:DescribeSubnets and ec2:DescribeVpcBlockPublicAccessExclusions)."
  elif [[ -z "$vpc" ]]; then
    bpa_say "There is no ${STACK_PREFIX}Network yet, so no VPC or subnet an exclusion could name."
  elif [[ "$only_waiting" == "true" ]]; then
    bpa_say "An exclusion this check accepts is still being made: $waiting."
  elif [[ -z "$subnets" ]]; then
    bpa_say "The deployment's VPC $vpc holds no finished allow-bidirectional exclusion, and no private subnet of"
    bpa_say "${STACK_PREFIX}Network was found in it (tag aws-cdk:subnet-type = Private)."
  else
    bpa_say "The deployment's VPC $vpc holds no finished allow-bidirectional exclusion, and of its private subnets"
    bpa_say "($subnets) these hold none either: $missing."
    if [[ -n "$waiting" ]]; then bpa_say "Still being made: $waiting."; fi
  fi
  if [[ "$go_on" == "true" ]]; then
    warn "--ignore-vpc-block-public-access: going on."
    return 0
  fi
  local as="--region $AWS_REGION"
  [[ -n "${AWS_PROFILE:-}" ]] && as="--profile $AWS_PROFILE $as"
  # The exclusion to ask for. Under block-ingress, one for each private
  # subnet: the smaller opening, and what a run of this sample showed. Under
  # block-bidirectional the NAT gateways in the public subnets are blocked as
  # well (AWS's statement), so the command is the VPC's; neither is measured.
  local form=subnets
  [[ "$mode" == "block-bidirectional" || ( -z "$unread" && -n "$vpc" && -z "$subnets" ) ]] && form=vpc
  bpa_create() {
    err "       aws ec2 create-vpc-block-public-access-exclusion $as \\"
    err "         $1 --internet-gateway-exclusion-mode allow-bidirectional"
  }
  bpa_why_vpc() {
    if [[ "$mode" == "block-bidirectional" ]]; then
      err "     (The VPC and not its private subnets alone: by AWS's statement block-bidirectional also blocks the NAT"
      err "     gateways, which are in the public subnets. This sample has measured neither under block-bidirectional.)"
    fi
  }
  err "What you can do:"
  if [[ -n "$unread" ]]; then
    err "  Run this command as an identity that may read them (the three actions above), or, if each private subnet"
    err "  of the VPC that ${STACK_PREFIX}Network made, or that VPC, is already excluded (allow-bidirectional), add"
    err "  --ignore-vpc-block-public-access."
    if [[ "$exclusions_allowed" == "not-allowed" ]]; then
      err "  This account may not make exclusions (ExclusionsAllowed: not-allowed, set by its organization)."
    else
      if [[ -n "$vpc" ]]; then
        err "  If they are not excluded yet, whoever may do that in this account excludes them:"
      else
        err "  If there is no ${STACK_PREFIX}Network yet: --network-only makes it and prints the VPC and its private"
        err "  subnets, and whoever may do that in this account then excludes them:"
      fi
      if [[ "$form" == "vpc" ]]; then
        bpa_create "--vpc-id ${vpc:-<the VPC>}"; bpa_why_vpc
      else
        bpa_create "--subnet-id <a private subnet${vpc:+ of $vpc}>"
        err "     once for each private subnet."
      fi
    fi
    err "  Or deploy in an account or Region where the mode is off."
  elif [[ "$only_waiting" == "true" ]]; then
    err "  Run this command again as it is once the State below reads create-complete (update-complete after a change):"
    err "       aws ec2 describe-vpc-block-public-access-exclusions $as \\"
    err "         --exclusion-ids $waiting_ids \\"
    err "         --query 'VpcBlockPublicAccessExclusions[].[ExclusionId,State]' --output text"
  elif [[ "$exclusions_allowed" == "not-allowed" ]]; then
    err "  This account may not make exclusions (ExclusionsAllowed: not-allowed, set by its organization)."
    err "  Deploy in an account or Region where the mode is off, or ask whoever set the block."
  else
    if [[ -z "$vpc" ]]; then
      err "  1. Run this command again with --network-only added: it makes ${STACK_PREFIX}Network, prints the VPC and"
      err "     its private subnets, and stops."
      if [[ "$form" == "vpc" ]]; then
        err "  2. Have the VPC excluded by whoever may do that in this account:"
        bpa_create "--vpc-id <the VPC>"; bpa_why_vpc
      else
        err "  2. Have each private subnet excluded by whoever may do that in this account, once for each:"
        bpa_create "--subnet-id <a private subnet>"
      fi
      err "  3. Run this command again as it is, once each exclusion's State is create-complete."
    else
      if [[ "$form" == "vpc" ]]; then
        err "  1. Have the VPC excluded by whoever may do that in this account:"
        bpa_create "--vpc-id $vpc"; bpa_why_vpc
      else
        err "  1. Have each of these private subnets excluded by whoever may do that in this account:"
        for subnet in $missing; do bpa_create "--subnet-id $subnet"; done
      fi
      err "  2. Run this command again as it is, once each exclusion's State is create-complete."
    fi
    err "  Or deploy in an account or Region where the mode is off."
  fi
  err "To deploy as things are: --ignore-vpc-block-public-access. More: $VPC_BPA_GUIDE."
  exit 1
}
check_vpc_block_public_access

# ── Summary ─────────────────────────────────────────────────
header "Deployment Summary"

echo -e "  AWS Profile:    ${BOLD}$AWS_PROFILE${NC}"
echo -e "  AWS Region:     ${BOLD}$AWS_REGION${NC}"
echo -e "  Account ID:     ${BOLD}$ACCOUNT_ID${NC}"
echo -e "  Domain:         ${BOLD}${APP_DOMAIN:-<CloudFront default>}${NC}"
echo -e "  .env file:      ${BOLD}${ENV_FILE}${NC}"
if [[ "$NETWORK_ONLY" == "true" ]]; then
  echo -e "  Stacks:         ${BOLD}${STACK_PREFIX}Network alone (--network-only)${NC}"
else
  echo -e "  Stacks:         ${BOLD}${STACK_PREFIX}*${NC}"
fi
echo -e "  Fargate CPU:    ${BOLD}$FARGATE_CPU${NC}"
echo -e "  Fargate Memory: ${BOLD}${FARGATE_MEMORY} MiB${NC}"
if [[ "$METERING" == "detach" && "$NETWORK_ONLY" != "true" ]]; then
  echo -e "  Metering:       ${BOLD}detach: step 1 of 3 of taking the module out (${STACK_PREFIX}Metering is not touched)${NC}"
fi
echo -e "  Self sign-up:   ${BOLD}$SELF_SIGNUP${NC}"
echo -e "  Web ACL (WAF):  ${BOLD}$WAF${NC}"
if [[ "$SERVICE_STOPPED" == "on" && "$NETWORK_ONLY" != "true" ]]; then
  echo -e "  Service:        ${BOLD}${RED}stopped: deployed with no task (desired count 0)${NC}"
fi
echo -e "  Group check:    ${BOLD}${GATEWAY_GROUP_CHECK:-on unless infra/deploy.config.json says off}${NC}"
if [[ "$SKIP_CDK_BOOTSTRAP" == "true" ]]; then BOOTSTRAP_PLAN="never (--skip-bootstrap)"
elif [[ "$FORCE_CDK_BOOTSTRAP" == "true" ]]; then BOOTSTRAP_PLAN="always (--bootstrap)"
else BOOTSTRAP_PLAN="when the account needs it"; fi
echo -e "  CDK bootstrap:  ${BOLD}$BOOTSTRAP_PLAN${NC}"
echo ""

confirm "Proceed with deployment?" || { warn "Aborted."; exit 0; }

# ── Persist deployment config for CDK ──────────────────────
info "Writing deployment config to $DEPLOY_CONFIG"
config_set "$(config_key domainName)" "$APP_DOMAIN"
config_set "$(config_key certificateArn)" "$CERTIFICATE_ARN"

# Application settings: the .env lines the task definition carries (appEnv).
# A line that would be dropped without a word stops the deploy here.
APP_ENV_JSON=$(python3 "$SCRIPT_DIR/scripts/deploy-settings.py" --env-file "$ENV_FILE") || {
  err "The .env file holds a setting this deploy would not apply (see STOP above)."
  exit 1
}
config_set "$(config_key appEnv)" "$APP_ENV_JSON" json
log "Deployment config saved (application settings: $APP_ENV_JSON)"

# ── CDK dependencies ────────────────────────────────────────
# `npm ci` installs exactly what infra/package-lock.json names (`npm install`
# may move a version inside its range and rewrite the lock file). It replaces
# node_modules, so it runs once, here, before the first call of the pinned CLI.
# npm says why when it fails (a lock file that package.json has left behind).
info "Installing the CDK dependencies (npm ci in infra)..."
(cd "$INFRA_DIR" && npm ci --loglevel=error) || {
  err "npm ci failed in $INFRA_DIR (it installs infra/package-lock.json as it is)."
  exit 1
}

# ── CDK Bootstrap ───────────────────────────────────────────
# `cdk bootstrap` is needed once per account and region, and again when the
# pinned CLI's bootstrap template is newer than the one deployed there. Both
# sides are a number: the template the CLI would deploy carries its version
# (`cdk bootstrap --show-template`, no AWS call), and the account holds the
# deployed one in the parameter every CDK stack checks at deploy,
# /cdk-bootstrap/<qualifier>/version. One read of that parameter decides. With
# the account at that version or above, `cdk bootstrap` has nothing to bring
# (the CLI does not go down a version) and is not run. Whenever either number
# cannot be read as a number (no parameter, no permission to read it), it runs
# as before. --bootstrap runs it whatever the read says; --skip-bootstrap
# neither reads nor runs.
# The qualifier is the one `cdk bootstrap` and the stacks use: CDK's default,
# or the context value @aws-cdk/core:bootstrapQualifier when infra/cdk.json,
# infra/cdk.context.json or ~/.cdk.json sets one. Files that disagree, or one
# that cannot be read, give no qualifier, and then the read decides nothing.
bootstrap_qualifier() {
  python3 - "$INFRA_DIR/cdk.json" "$INFRA_DIR/cdk.context.json" "$HOME/.cdk.json" <<'PY'
import json, os, re, sys
KEY = "@aws-cdk/core:bootstrapQualifier"
found = set()
for path in sys.argv[1:]:
    if not os.path.exists(path):
        continue
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        sys.exit(0)
    if not isinstance(data, dict):
        sys.exit(0)
    for holder in (data, data.get("context")):
        if isinstance(holder, dict) and KEY in holder:
            found.add(str(holder[KEY]))
if not found:
    print("hnb659fds")
elif len(found) == 1 and re.fullmatch(r"[a-z0-9]{1,10}", next(iter(found))):
    print(found.pop())
PY
}
cli_bootstrap_version() {
  (cd "$INFRA_DIR" && $CDK bootstrap --show-template 2>/dev/null) \
    | awk '/^  CdkBootstrapVersion:/ { found = 1; next }
           found && /^  [^ ]/ { exit }
           found && /^      Value:/ { gsub(/[^0-9]/, "", $2); print $2; exit }'
}
account_bootstrap_version() {
  aws_cmd ssm get-parameter --name "/cdk-bootstrap/$1/version" \
    --query Parameter.Value --output text 2>/dev/null
}
bootstrap_needed() {
  [[ "$FORCE_CDK_BOOTSTRAP" == "true" ]] && { info "--bootstrap: running cdk bootstrap without reading the account's version."; return 0; }
  local wanted have qualifier
  qualifier="$(bootstrap_qualifier || true)"
  if [[ -z "$qualifier" ]]; then
    info "The CDK context files do not agree on one bootstrap qualifier; bootstrapping."
    return 0
  fi
  wanted="$(cli_bootstrap_version || true)"
  if [[ ! "$wanted" =~ ^[0-9]{1,9}$ ]]; then
    info "The pinned CDK CLI did not say which bootstrap version it brings; bootstrapping."
    return 0
  fi
  have="$(account_bootstrap_version "$qualifier" || true)"
  have="${have%$'\r'}"
  if [[ ! "$have" =~ ^[0-9]{1,9}$ ]]; then
    info "No readable CDK bootstrap version in $ACCOUNT_ID/$AWS_REGION (/cdk-bootstrap/$qualifier/version); bootstrapping (version $wanted)."
    return 0
  fi
  if (( 10#$have < 10#$wanted )); then
    info "CDK bootstrap in $ACCOUNT_ID/$AWS_REGION is at version $have; the pinned CLI brings $wanted."
    return 0
  fi
  log "CDK bootstrap in $ACCOUNT_ID/$AWS_REGION is at version $have (the pinned CLI brings $wanted): not run. --bootstrap runs it anyway."
  return 1
}
# `cdk bootstrap` gets an empty --app. Where its settings name an application
# (infra/cdk.json does) the CLI builds that application before it bootstraps,
# also for an environment given by name, and this one cannot be built yet: its
# address, its image and the console build come further down, and a first
# deployment has no address at all. With an empty --app the CLI has no
# application, whatever cdk.json, ~/.cdk.json or CDK_APP name, and still reads
# the context of those files, the bootstrap qualifier among them.
if [[ "$SKIP_CDK_BOOTSTRAP" != "true" ]]; then
  header "CDK Bootstrap"
  if bootstrap_needed; then
    info "Bootstrapping CDK in $ACCOUNT_ID/$AWS_REGION..."
    cd "$INFRA_DIR"
    CDK_DEFAULT_ACCOUNT="$ACCOUNT_ID" CDK_DEFAULT_REGION="$AWS_REGION" \
      $CDK bootstrap "aws://$ACCOUNT_ID/$AWS_REGION" --app "" ${CDK_PROFILE_ARGS[@]+"${CDK_PROFILE_ARGS[@]}"}
    log "CDK bootstrap complete"
  fi
fi

# ── Build the metering admin console SPA (metering only) ────
# The MeteringStack ships console/dist to S3 as a deploy asset; synth fails
# with a clear message if the build is missing (docs/METERING.md).
if [[ "${METERING:-off}" == "on" ]]; then
  header "Building metering admin console"
  (cd "$SCRIPT_DIR/console" && npm ci --silent && npm run build --silent) \
    && log "console built (console/dist)" \
    || { err "Metering console build failed (need node+npm; see console/README.md)."; exit 1; }
fi

# ── Vendor the model refresher's Python packages ────────────
# When it is on, the model refresher's asset carries its own boto3:
# scripts/vendor-gateway-packages.sh installs the directory's lock file beside
# the handler and says why. The synthesis refuses a directory that command has
# not filled, so a `cdk deploy` with the refresher and without this script
# runs it first. With the refresher off the command installs nothing and
# does not reach the package index.
header "Vendoring gateway function dependencies"
VENDOR_ARGS=()
if [[ "$(cd "$INFRA_DIR" && npx --no-install cdk context 2>/dev/null | grep -c 'enableModelRefresh.*true')" != "0" \
      || "${ENABLE_MODEL_REFRESH:-false}" == "true" ]]; then
  VENDOR_ARGS+=(--refresher)
fi
bash "$SCRIPT_DIR/scripts/vendor-gateway-packages.sh" ${VENDOR_ARGS[@]+"${VENDOR_ARGS[@]}"} || exit 1

# ── CDK Deploy ──────────────────────────────────────────────
header "CDK Deploy"
cd "$INFRA_DIR"

if [[ "$NETWORK_ONLY" == "true" ]]; then
  info "Deploying ${STACK_PREFIX}Network alone (--network-only)."
elif [[ "$METERING" == "on" ]]; then
  info "Deploying the five base stacks plus opt-in Metering (CDK resolves dependencies)."
elif [[ "$METERING" == "detach" ]]; then
  info "Deploying the five base stacks without metering; Auth and Gateway keep what ${STACK_PREFIX}Metering reads (--metering-detach)."
else
  info "Deploying the five base stacks (CDK resolves dependencies)."
fi
info "No image build — ECS pulls the unmodified official Open WebUI image."
# The model-refresher Lambda is enabled by the CDK context flag
# `enableModelRefresh`. Forward it from the ENABLE_MODEL_REFRESH env var (.env
# or shell) so the same switch that vendored its deps above also deploys it —
# otherwise the env var would vendor but never turn the Lambda on. Optional
# cadence via MODEL_REFRESH_RATE_HOURS (default 24 in the stack).
REFRESH_CTX=()
if [[ "${ENABLE_MODEL_REFRESH:-false}" == "true" ]]; then
  REFRESH_CTX+=(-c "enableModelRefresh=true")
  [[ -n "${MODEL_REFRESH_RATE_HOURS:-}" ]] && REFRESH_CTX+=(-c "modelRefreshRateHours=${MODEL_REFRESH_RATE_HOURS}")
  info "Model-capability refresher: ENABLED (enableModelRefresh=true)"
fi

# Open WebUI image: always an immutable @sha256 digest, so every task launch
# (autoscaling, crash replacement, redeploys) runs identical bytes, and it
# changes only when the operator says so. In order: --image or --image-latest,
# OPEN_WEBUI_IMAGE in .env, then the digest the last deploy pinned in
# deploy.config.json. There is no default: with none of them the deploy stops.
# scripts/resolve-owui-image.py turns a tag (or "the latest release") into a
# digest; a reference it cannot resolve to a digest stops the deploy too.
IMAGE_KEY="$(config_key openWebuiImage)"
PINNED_IMAGE=$(config_get "$IMAGE_KEY")
if [[ "$IMAGE_LATEST" == "true" ]]; then
  OWUI_IMAGE=$(python3 "$SCRIPT_DIR/scripts/resolve-owui-image.py") || {
    err "Could not resolve the latest Open WebUI release (see message above)."
    exit 1
  }
elif [[ -n "${OPEN_WEBUI_IMAGE:-}" ]]; then
  OWUI_IMAGE=$(python3 "$SCRIPT_DIR/scripts/resolve-owui-image.py" "$OPEN_WEBUI_IMAGE") || {
    err "Open WebUI image resolution failed (see message above)."
    exit 1
  }
elif [[ -n "$PINNED_IMAGE" ]]; then
  OWUI_IMAGE="$PINNED_IMAGE"
else
  err "No Open WebUI image is chosen, and there is no default."
  err "Pin one: ./deploy.sh --image-latest (the newest official release), --image <tag or digest>,"
  err "or OPEN_WEBUI_IMAGE in $ENV_FILE. The digest is then kept in $DEPLOY_CONFIG."
  exit 1
fi
if [[ ! "$OWUI_IMAGE" =~ @sha256:[0-9a-f]{64}$ ]]; then
  err "The image reference '$OWUI_IMAGE' is not pinned by digest (…@sha256:<64 hex>)."
  err "A tag could not be resolved from this machine, or the registry is not ghcr.io: give the digest itself."
  exit 1
fi
# Every run first reads whether the Compute stack has the service stopped.
# The image never changes in the run that stops the service, nor in the run
# that starts it (docs/UPGRADE_RUNBOOK.md, "A release that forbids mixed
# versions"): one update that raised the count and changed the task definition
# started a task of the old image first. The read is of the stack's template,
# the DesiredCount the last deploy gave the service; whether its tasks have
# ended is the runbook's read, not this one. SERVICE_STATE is "none" (no
# Compute stack: nothing to stop), "stopped" (DesiredCount 0) or "running".
SERVICE_STATE=none
DEPLOYED_IMAGE=""
if [[ "$NETWORK_ONLY" != "true" ]]; then
  STATE_ERR="$(mktemp)"
  state_stop() {
    err "Could not read ${STACK_PREFIX}Compute to see whether its service is stopped:"
    err "$(cat "$STATE_ERR")"
    err "A run must not start a stopped service and change its image at once (docs/UPGRADE_RUNBOOK.md)."
    err "The read is cloudformation:GetTemplate, and cloudformation:DescribeStacks once it is stopped, with this run's own credentials."
    err "Fix the error and run again."
    rm -f "$STATE_ERR"
    exit 1
  }
  if LIVE_COUNT=$(aws_cmd cloudformation get-template --stack-name "${STACK_PREFIX}Compute" \
      --query "TemplateBody.Resources.* | [?Type=='AWS::ECS::Service'].Properties.DesiredCount | [0]" \
      --output text 2>"$STATE_ERR"); then
    if [[ "$LIVE_COUNT" == "0" ]]; then
      SERVICE_STATE=stopped
    elif [[ "$LIVE_COUNT" =~ ^[0-9]+$ ]]; then
      SERVICE_STATE=running
    else
      # Every release of this sample gives the service a count. An answer
      # that is no number says nothing about it, and is not read as running.
      echo "its template has no ECS service with a DesiredCount that is a number (read: ${LIVE_COUNT:-nothing})" >"$STATE_ERR"
      state_stop
    fi
  elif ! grep -q "does not exist" "$STATE_ERR"; then
    state_stop
  fi
  if [[ "$SERVICE_STATE" == "stopped" && "$SERVICE_STOPPED" != "on" ]]; then
    # The image the stack has, not the pin: the pin is saved before a deploy
    # and stays when that deploy fails and rolls back.
    DEPLOYED_IMAGE=$(aws_cmd cloudformation describe-stacks --stack-name "${STACK_PREFIX}Compute" \
      --query "Stacks[0].Outputs[?OutputKey=='AppImageUri'].OutputValue | [0]" \
      --output text 2>"$STATE_ERR") || state_stop
  fi
  rm -f "$STATE_ERR"
fi
if [[ "$SERVICE_STOPPED" == "on" && "$SERVICE_STATE" == "running" && -n "$PINNED_IMAGE" && "$PINNED_IMAGE" != "$OWUI_IMAGE" ]]; then
  # The stop changes nothing else: an image that changed with it would be in
  # the template a failed upgrade rolls back to, and the pin would move before
  # the old tasks have ended.
  err "--stopped (SERVICE_STOPPED=on) keeps the pinned image while the service runs, and this run names another:"
  err "  pinned: $PINNED_IMAGE"
  err "  named:  $OWUI_IMAGE"
  err "Run the stop without --image, --image-latest and the OPEN_WEBUI_IMAGE line in $ENV_FILE."
  err "Once that run has ended and no task is left, --stopped with the new image registers it"
  err "while nothing runs (docs/UPGRADE_RUNBOOK.md)."
  exit 1
fi
if [[ "$SERVICE_STOPPED" != "on" && "$SERVICE_STATE" == "stopped" && "$DEPLOYED_IMAGE" != "$OWUI_IMAGE" ]]; then
  # Without --stopped this run raises the count, and it would change the task
  # definition in the same update.
  err "${STACK_PREFIX}Compute has the service stopped (DesiredCount 0), and this run would start it and change its image at once:"
  [[ "$DEPLOYED_IMAGE" == "None" ]] && DEPLOYED_IMAGE="(the stack has no AppImageUri output)"
  err "  deployed: $DEPLOYED_IMAGE"
  err "  named:    $OWUI_IMAGE"
  err "To deploy the named image: run this with --stopped first, so that it is registered while nothing runs,"
  err "read the service as docs/UPGRADE_RUNBOOK.md says, then run again without --stopped and with nothing else changed."
  err "To start the deployed image instead: run without --stopped and name it (--image with the deployed line's digest)."
  exit 1
fi
if [[ "$SERVICE_STOPPED" == "on" && "$SERVICE_STATE" == "stopped" && -n "$PINNED_IMAGE" && "$PINNED_IMAGE" != "$OWUI_IMAGE" ]]; then
  info "${STACK_PREFIX}Compute has the service stopped (DesiredCount 0): the new image is registered under a count of 0."
  warn "Every task of the old image must have ended before this run: docs/UPGRADE_RUNBOOK.md."
fi
if [[ -n "$PINNED_IMAGE" && "$PINNED_IMAGE" != "$OWUI_IMAGE" ]]; then
  warn "Image changes: $PINNED_IMAGE → $OWUI_IMAGE (read docs/UPGRADE_RUNBOOK.md before an upgrade)"
fi
# Saved before the deploy: when a deploy fails part-way, the next run takes up
# the same image again instead of going back to the one before it.
config_set "$IMAGE_KEY" "$OWUI_IMAGE"
IMAGE_CTX=(-c "openWebuiImage=${OWUI_IMAGE}")
info "Open WebUI image: $OWUI_IMAGE"

# The application's address. The app client's callback must name it, and the
# Auth stack is deployed before the distribution exists, so it is an input:
# the custom domain, or the distribution's name kept in deploy.config.json.
# Without either, one read of the Compute stack's outputs finds the name of an
# existing deployment. A deployment that does not exist yet has no address: its
# first `cdk deploy` runs with appHostPending and a second one follows below.
APP_HOST_PENDING=false
ADDRESS_CTX=()
EFFECTIVE_DOMAIN="${APP_DOMAIN:-$(config_get "$(config_key domainName)")}"
HOST_NAME='^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$'
if [[ -n "$EFFECTIVE_DOMAIN" && -n "$APP_HOST" ]]; then
  warn "--app-host is not used: the custom domain $EFFECTIVE_DOMAIN is the address."
fi
if [[ -z "$EFFECTIVE_DOMAIN" ]]; then
  [[ -z "$APP_HOST" ]] && APP_HOST=$(config_get "$APP_HOST_KEY")
  if [[ -z "$APP_HOST" ]]; then
    info "No saved address: reading it from ${STACK_PREFIX}Compute, if that stack exists."
    LOOKUP_ERR="$(mktemp)"
    if LOOKUP=$(aws_cmd cloudformation describe-stacks --stack-name "${STACK_PREFIX}Compute" \
        --query "Stacks[0].Outputs[?OutputKey=='DistributionDomainName'].OutputValue | [0]" \
        --output text 2>"$LOOKUP_ERR"); then
      [[ "$LOOKUP" != "None" ]] && APP_HOST="$LOOKUP"
    elif ! grep -q "does not exist" "$LOOKUP_ERR"; then
      err "Could not read ${STACK_PREFIX}Compute to find the application's address:"
      err "$(cat "$LOOKUP_ERR")"
      err "Pass it with --app-host <the distribution's name>, or fix the error and run again."
      exit 1
    fi
  fi
  if [[ -n "$APP_HOST" ]]; then
    if [[ ! "$APP_HOST" =~ $HOST_NAME ]]; then
      err "The application's host must be a lower-case host name without scheme, port or path (got '$APP_HOST')."
      exit 1
    fi
    config_set "$APP_HOST_KEY" "$APP_HOST"
    ADDRESS_CTX=(-c "appHost=${APP_HOST}")
    info "Application address: https://$APP_HOST"
  else
    APP_HOST_PENDING=true
    ADDRESS_CTX=(-c "appHostPending=true")
    warn "New deployment without a custom domain: its address exists only after this deploy."
    warn "A second cdk deploy follows and gives the app client that address. Sign-in works after it."
  fi
else
  info "Application address: https://$EFFECTIVE_DOMAIN"
fi

ENVIRONMENT_CTX=()
[[ -n "$ENVIRONMENT" ]] && ENVIRONMENT_CTX=(-c "environment=${ENVIRONMENT}")

# Fargate sizing (--cpu/--memory or .env FARGATE_CPU/FARGATE_MEMORY)
SIZE_CTX=(-c "fargateCpu=${FARGATE_CPU}" -c "fargateMemory=${FARGATE_MEMORY}")

# Metering mode and staged-GSI upgrade are supported deploy inputs, not
# hidden bare-CDK requirements. Only pass them when the module is enabled.
METERING_CTX=(-c "metering=${METERING}")
if [[ "$METERING" == "on" ]]; then
  METERING_CTX+=(-c "meteringMode=${METERING_MODE}")
  [[ -n "$METERING_GSI_PHASE" ]] && METERING_CTX+=(-c "meteringGsiPhase=${METERING_GSI_PHASE}")
  info "Metering decision mode: $METERING_MODE"
  [[ -n "$METERING_GSI_PHASE" ]] && info "Metering GSI upgrade phase: $METERING_GSI_PHASE"
fi

# Cognito self-registration is always passed explicitly, like metering, so
# the deployed pool follows this run's setting and not an earlier one.
SIGNUP_CTX=(-c "selfSignUp=${SELF_SIGNUP}")

# The web ACL too: a deploy without --waf takes it off the distribution.
WAF_CTX=(-c "waf=${WAF}")

# Whether the service runs is said by every deploy as well: a deploy without
# --stopped starts a stopped service again (infra/lib/service-settings.ts).
STOPPED_CTX=(-c "serviceStopped=${SERVICE_STOPPED}")

# The gateway's group check (infra/lib/gateway-settings.ts) is on unless a
# deployment says off, so it is passed only when this run names it
# (--no-gateway-group-check, or GATEWAY_GROUP_CHECK in .env): a run that does
# not leaves the choice to infra/deploy.config.json, and to "on" without one.
GROUP_CHECK_CTX=()
[[ -n "$GATEWAY_GROUP_CHECK" ]] && GROUP_CHECK_CTX=(-c "gatewayGroupCheck=${GATEWAY_GROUP_CHECK}")

# Everything below this line is `cdk deploy` and reading the file it writes.
# The stacks' outputs come from --outputs-file: after a deploy this script
# makes no call to AWS. (infra/test/deploy-script.test.ts holds it to that.)
OUTPUTS_FILE="$INFRA_DIR/cdk.out/deploy-outputs.json"
mkdir -p "$INFRA_DIR/cdk.out"
rm -f "$OUTPUTS_FILE"
APPROVAL="$([ "$SKIP_CONFIRM" = "true" ] && echo never || echo broadening)"

# ${arr[@]+...} expansion: bash <4.4 treats an empty array as unset under
# set -u, so a bare "${REFRESH_CTX[@]}" would abort default deploys on macOS.
# Its arguments say which stacks: --all, or one stack's name.
run_cdk_deploy() {
  CDK_DEFAULT_ACCOUNT="$ACCOUNT_ID" CDK_DEFAULT_REGION="$AWS_REGION" \
    $CDK deploy "$@" ${ENVIRONMENT_CTX[@]+"${ENVIRONMENT_CTX[@]}"} "${METERING_CTX[@]}" "${SIGNUP_CTX[@]}" "${WAF_CTX[@]}" "${STOPPED_CTX[@]}" \
    ${GROUP_CHECK_CTX[@]+"${GROUP_CHECK_CTX[@]}"} \
    ${REFRESH_CTX[@]+"${REFRESH_CTX[@]}"} "${IMAGE_CTX[@]}" "${SIZE_CTX[@]}" \
    ${ADDRESS_CTX[@]+"${ADDRESS_CTX[@]}"} ${CDK_PROFILE_ARGS[@]+"${CDK_PROFILE_ARGS[@]}"} \
    --outputs-file "$OUTPUTS_FILE" --require-approval "$APPROVAL"
}

# --network-only: the one stack that depends on no other, with the same
# input as a whole deploy (the application is built whole either way), and
# nothing after it: no second run follows, and no address is read back.
if [[ "$NETWORK_ONLY" == "true" ]]; then
  run_cdk_deploy "${STACK_PREFIX}Network"
  log "CDK deploy complete: ${STACK_PREFIX}Network"
  NETWORK_VPC=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Network" "VpcId")
  NETWORK_SUBNETS=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Network" "PrivateSubnetIds")
  header "Network deployed (--network-only)"
  echo -e "  ${GREEN}VPC:${NC}              ${BOLD}${NETWORK_VPC:-<not in $OUTPUTS_FILE: read the VpcId output of ${STACK_PREFIX}Network>}${NC}"
  echo -e "  ${GREEN}Private subnets:${NC}  ${BOLD}${NETWORK_SUBNETS:-<not in $OUTPUTS_FILE: read the PrivateSubnetIds output of ${STACK_PREFIX}Network>}${NC}"
  echo ""
  if [[ "$VPC_BPA_MODE" == "block-bidirectional" ]]; then
    info "Nothing else is deployed. VPC Block Public Access is on here (block-bidirectional): have the VPC excluded"
    info "(allow-bidirectional) before the next run. Its private subnets alone are not enough by AWS's statement, which"
    info "has the NAT gateways in the public subnets blocked as well: $VPC_BPA_GUIDE."
  else
    info "Nothing else is deployed. Where VPC Block Public Access is on, have each of these private subnets"
    info "excluded (allow-bidirectional), or the VPC, before the next run: $VPC_BPA_GUIDE."
  fi
  info "Then run the same command without --network-only."
  exit 0
fi

run_cdk_deploy --all
log "CDK deploy complete"

CF_DOMAIN=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Compute" "DistributionDomainName")

if [[ "$APP_HOST_PENDING" == "true" ]]; then
  header "CDK Deploy (second run: the app client's address)"
  if [[ -z "$CF_DOMAIN" ]]; then
    err "The first deploy wrote no DistributionDomainName for ${STACK_PREFIX}Compute to $OUTPUTS_FILE."
    err "Run ./deploy.sh --app-host <the distribution's name> to finish: sign-in does not work until then."
    exit 1
  fi
  APP_HOST="$CF_DOMAIN"
  config_set "$APP_HOST_KEY" "$APP_HOST"
  ADDRESS_CTX=(-c "appHost=${APP_HOST}")
  info "Application address: https://$APP_HOST (saved in $DEPLOY_CONFIG)"
  run_cdk_deploy --all
  log "Second CDK deploy complete"
fi

# ── Done ────────────────────────────────────────────────────
header "Deployment Complete"

APP_URL=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Compute" "AppUrl")
CF_ID=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Compute" "DistributionId")
SERVICE_NAME=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Compute" "ServiceName")
APP_IMAGE_URI=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Compute" "AppImageUri")
COGNITO_DOMAIN_OUT=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Auth" "CognitoDomain")
CALLBACK_URL=$(deployed_output "$OUTPUTS_FILE" "${STACK_PREFIX}Auth" "AppCallbackUrl")

# A saved address that is not the distribution's: the app client would send
# people back to a host that does not serve this deployment.
if [[ -z "$EFFECTIVE_DOMAIN" && -n "$CF_DOMAIN" && "$APP_HOST" != "$CF_DOMAIN" ]]; then
  warn "The address given to the app client ($APP_HOST) is not this deployment's distribution ($CF_DOMAIN)."
  warn "Sign-in returns to the wrong host. Correct it: ./deploy.sh --app-host $CF_DOMAIN"
fi

if [[ "$SERVICE_STOPPED" == "on" ]]; then
  warn "The service is deployed stopped (desired count 0): the address below answers with an error."
  warn "Read its count and wait for its tasks to end before going on: docs/UPGRADE_RUNBOOK.md,"
  warn "'A release that forbids mixed versions'. The next deploy without --stopped starts it again:"
  warn "change nothing else in that run."
fi

echo -e "  ${GREEN}Application URL:${NC}    ${BOLD}$APP_URL${NC}"
echo -e "  ${GREEN}CloudFront Domain:${NC}  ${BOLD}$CF_DOMAIN${NC}"
echo -e "  ${GREEN}CloudFront ID:${NC}      ${BOLD}$CF_ID${NC}"
echo -e "  ${GREEN}Cognito Domain:${NC}     ${BOLD}https://$COGNITO_DOMAIN_OUT (Managed Login)${NC}"
echo -e "  ${GREEN}Sign-in callback:${NC}   ${BOLD}$CALLBACK_URL${NC}"
echo -e "  ${GREEN}ECS Service:${NC}        ${BOLD}$SERVICE_NAME${NC}"
if [[ -n "$APP_IMAGE_URI" ]]; then
echo -e "  ${GREEN}Image (official):${NC}   ${BOLD}$APP_IMAGE_URI${NC}"
fi
echo ""
echo -e "  ${CYAN}Quick commands (effective profile/region/topology):${NC}"
QUICK_COMMON=(--region "$AWS_REGION")
[[ -n "$AWS_PROFILE" ]] && QUICK_COMMON+=(--profile "$AWS_PROFILE")
[[ -n "$ENVIRONMENT" ]] && QUICK_COMMON+=(--environment "$ENVIRONMENT")
QUICK_TOPOLOGY=(--cpu "$FARGATE_CPU" --memory "$FARGATE_MEMORY")
if [[ "$METERING" == "on" ]]; then
  QUICK_TOPOLOGY+=(--metering --metering-mode "$METERING_MODE")
fi
if [[ "$SELF_SIGNUP" == "on" ]]; then
  QUICK_TOPOLOGY+=(--self-signup)
fi
if [[ "$WAF" == "on" ]]; then
  QUICK_TOPOLOGY+=(--waf)
fi
if [[ "$GATEWAY_GROUP_CHECK" == "off" ]]; then
  QUICK_TOPOLOGY+=(--no-gateway-group-check)
fi
# A later run reads the account's bootstrap version by itself; only a run
# that was told never to bootstrap says so again.
[[ "$SKIP_CDK_BOOTSTRAP" == "true" ]] && QUICK_COMMON=(--skip-bootstrap "${QUICK_COMMON[@]}")
QUICK_REDEPLOY=$(printf '%q ' ./deploy.sh "${QUICK_COMMON[@]}" "${QUICK_TOPOLOGY[@]}")
QUICK_UPGRADE=$(printf '%q ' ./deploy.sh --image-latest "${QUICK_COMMON[@]}" "${QUICK_TOPOLOGY[@]}")
echo -e "    Redeploy (settings in .env, same image):  ${BOLD}${QUICK_REDEPLOY% }${NC}"
echo -e "    Upgrade to the newest release:            ${BOLD}${QUICK_UPGRADE% }${NC}"
if [[ "$METERING" == "detach" ]]; then
  echo -e "    Metering, step 2 of 3: delete ${STACK_PREFIX}Metering (docs/METERING.md, \"De-wire the module\")."
  echo -e "    Metering, step 3 of 3: then the Redeploy command above, which names no metering option (and no METERING in .env)."
fi
if [[ -n "$EFFECTIVE_DOMAIN" ]]; then
  echo -e "    DNS CNAME:        ${BOLD}$EFFECTIVE_DOMAIN → $CF_DOMAIN${NC}"
fi
echo ""
log "Done! 🚀"
