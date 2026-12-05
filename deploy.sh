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
# Uses .env as the single source of truth for all configuration.
# This sample runs the UNMODIFIED official Open WebUI image. There is no image
# build. The version comes from OPEN_WEBUI_IMAGE in .env (default: the latest
# official release, resolved to an immutable digest at deploy time by
# scripts/resolve-owui-image.py). The Amazon Bedrock integration is the
# AgentCore inference gateway (GatewayStack) plus a pipe function + two
# OpenAI connections seeded into the app database at container start.
#
# Usage:
#   ./deploy.sh                              # Full deploy (infra + image + env)
#   ./deploy.sh --env-only                   # Update env vars + restart ECS (no CDK)
#   ./deploy.sh --skip-cdk                   # Update env vars only (alias for --env-only)
#   ./deploy.sh --profile prod --region us-west-2
#   ./deploy.sh --help
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$SCRIPT_DIR/infra"
ENV_FILE="$SCRIPT_DIR/.env"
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
SKIP_CDK_BOOTSTRAP=false
SKIP_CDK_DEPLOY=false
ENV_ONLY=false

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
  --env-only           Update ECS env vars from .env and restart (no CDK deploy)
  --skip-bootstrap     Skip CDK bootstrap step
  --skip-cdk           Skip CDK deploy (alias for --env-only)
  --metering           Enable the opt-in metering/quota module (docs/METERING.md)
  --metering-mode MODE  Metering decision mode: enforce (default) or observe
  --metering-gsi-phase N
                        Metering upgrade phase: 1 adds only the first console GSI
  --self-signup        Let people register their own Cognito account (default: off,
                        an administrator creates each account)
  --yes                Skip confirmation prompts
  --help               Show this help

No Docker or image build is involved — CDK deploys the unmodified official
Open WebUI image and provisions the AgentCore inference gateway. The image
version comes from OPEN_WEBUI_IMAGE in .env: unset it to deploy the latest
official release, or set a vX.Y.Z tag or @sha256 digest to pin one. Tags are
resolved to an immutable digest at deploy time (scripts/resolve-owui-image.py)
so every task launch runs identical bytes until you deliberately upgrade —
see docs/UPGRADE_RUNBOOK.md.
The .env file is the source of truth for application configuration;
infrastructure values (from CDK stack outputs) are auto-populated on first
deploy.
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
    --env-file)      ENV_FILE="$2"; shift 2;;
    --env-only)      ENV_ONLY=true; SKIP_CDK_DEPLOY=true; SKIP_CDK_BOOTSTRAP=true; shift;;
    --skip-bootstrap) SKIP_CDK_BOOTSTRAP=true; shift;;
    --skip-cdk)      ENV_ONLY=true; SKIP_CDK_DEPLOY=true; SKIP_CDK_BOOTSTRAP=true; shift;;
    --metering)      METERING=on; CLI_SET+=" METERING"; shift;;
    --metering-mode) METERING_MODE="$2"; CLI_SET+=" METERING_MODE"; shift 2;;
    --metering-gsi-phase) METERING_GSI_PHASE="$2"; CLI_SET+=" METERING_GSI_PHASE"; shift 2;;
    --self-signup)   SELF_SIGNUP=on; CLI_SET+=" SELF_SIGNUP"; shift;;
    --yes)           SKIP_CONFIRM=true; shift;;
    --help)          usage 0;;
    *) err "Unknown option: $1"; usage 1;;
  esac
done

# ── Load .env file ──────────────────────────────────────────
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
      # CLI flags win over .env for the variables they set
      [[ " $CLI_SET " == *" $key "* ]] && continue
      export "$key=$value" 2>/dev/null || true
    done < "$ENV_FILE"
    log "Loaded .env configuration"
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
METERING_MODE="${METERING_MODE:-enforce}"
METERING_GSI_PHASE="${METERING_GSI_PHASE:-}"
SELF_SIGNUP="${SELF_SIGNUP:-off}"

if [[ "$SELF_SIGNUP" != "on" && "$SELF_SIGNUP" != "off" ]]; then
  err "SELF_SIGNUP must be 'on' or 'off' (got '$SELF_SIGNUP')."
  exit 1
fi
if [[ "$METERING" != "on" && "$METERING" != "off" ]]; then
  err "METERING must be 'on' or 'off' (got '$METERING')."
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
    eval "$creds"
    export AWS_PROFILE
  fi
}

prompt() {
  local var_name="$1" prompt_text="$2" default="$3"
  local current_val="${!var_name:-$default}"
  # Non-interactive (--yes): keep the current/default value without reading stdin.
  if [[ "$SKIP_CONFIRM" == "true" ]]; then
    eval "$var_name=\"$current_val\""
    return 0
  fi
  if [[ -n "$current_val" ]]; then
    read -rp "$(echo -e "${CYAN}?${NC}") $prompt_text [${current_val}]: " input
    eval "$var_name=\"${input:-$current_val}\""
  else
    read -rp "$(echo -e "${CYAN}?${NC}") $prompt_text: " input
    eval "$var_name=\"$input\""
  fi
}

prompt_select() {
  local var_name="$1" prompt_text="$2"
  shift 2
  local options=("$@")
  # Non-interactive (--yes): keep the current value (or first option) without stdin.
  if [[ "$SKIP_CONFIRM" == "true" ]]; then
    local current_val="${!var_name:-${options[0]}}"
    eval "$var_name=\"$current_val\""
    return 0
  fi
  echo -e "${CYAN}?${NC} $prompt_text"
  for i in "${!options[@]}"; do
    echo "  $((i+1))) ${options[$i]}"
  done
  local choice
  read -rp "  Select [1]: " choice
  choice="${choice:-1}"
  eval "$var_name=\"${options[$((choice-1))]}\""
}

confirm() {
  if [[ "$SKIP_CONFIRM" == "true" ]]; then return 0; fi
  local msg="${1:-Continue?}"
  read -rp "$(echo -e "${YELLOW}?${NC}") $msg [Y/n]: " yn
  [[ -z "$yn" || "$yn" =~ ^[Yy] ]]
}

stack_output() {
  local stack="$1" key="$2"
  aws_cmd cloudformation describe-stacks \
    --stack-name "$stack" \
    --query "Stacks[0].Outputs[?OutputKey==\`$key\`].OutputValue" \
    --output text 2>/dev/null || echo ""
}

check_command() {
  if ! command -v "$1" &>/dev/null; then
    err "$1 is required but not installed."
    exit 1
  fi
}

# ── Collect ECS environment variables from .env ─────────────
# These are the vars that get passed to the ECS task as environment overrides.
# Infrastructure vars (DATABASE_HOST, REDIS_URL, etc.) are auto-populated from stack outputs.
# Application vars from .env override defaults.
build_ecs_env_overrides() {
  # Vars that are safe to pass as ECS environment (not secrets)
  # Infrastructure vars are set from stack outputs; .env can override application-level vars
  local APP_VARS=(
    WEBUI_URL WEBUI_NAME
    ENABLE_OAUTH_SIGNUP OAUTH_CLIENT_ID OPENID_PROVIDER_URL OAUTH_PROVIDER_NAME
    OAUTH_SCOPES OPENID_REDIRECT_URI ENABLE_OAUTH_PERSISTENT_CONFIG
    OAUTH_USERNAME_CLAIM
    ENABLE_OAUTH_ROLE_MANAGEMENT OAUTH_ROLES_CLAIM OAUTH_ADMIN_ROLES OAUTH_ALLOWED_ROLES
    ENABLE_OAUTH_GROUP_MANAGEMENT OAUTH_GROUP_CLAIM ENABLE_OAUTH_GROUP_CREATION
    OAUTH_MERGE_ACCOUNTS_BY_EMAIL WEBUI_AUTH_SIGNOUT_REDIRECT_URL
    ENABLE_WEBSOCKET_SUPPORT
    ENABLE_OLLAMA_API OLLAMA_BASE_URLS
    ENABLE_OPENAI_API OPENAI_API_BASE_URLS OPENAI_API_KEYS
    ENABLE_SIGNUP DEFAULT_USER_ROLE WEBUI_ADMIN_EMAIL WEBUI_ADMIN_NAME
    ENABLE_RAG_WEB_SEARCH RAG_WEB_SEARCH_ENGINE
    ENABLE_IMAGE_GENERATION IMAGE_GENERATION_ENGINE
    DEFAULT_MODELS WEBUI_AUTH
    HF_HUB_OFFLINE
  )

  # Emit JSON via python3 so values containing quotes/backslashes can't
  # produce malformed JSON (they are operator-controlled .env content).
  APP_VAR_NAMES="${APP_VARS[*]}" python3 - <<'PYEOF'
import json
import os

entries = []
for name in os.environ['APP_VAR_NAMES'].split():
    value = os.environ.get(name, '')
    if value:
        entries.append({'name': name, 'value': value})
print(json.dumps(entries))
PYEOF
}

# ── Preflight checks ───────────────────────────────────────
header "Preflight Checks"

# No Docker required: this sample runs the unmodified official Open WebUI
# image (the version selected by OPEN_WEBUI_IMAGE, resolved to a digest at
# deploy time). The Bedrock integration is the AgentCore inference gateway +
# a pipe function seeded at container start. python3 is used for the image
# resolution, deploy.config.json writes, and the task-definition env merge.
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
# mismatch ("Maximum schema version supported is …"). Both CDK call sites below
# cd into $INFRA_DIR and run `npm install` first, so the pinned CLI is present
# by the time it is actually invoked.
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

# ── Interactive configuration (skip if --env-only) ──────────
if [[ "$ENV_ONLY" != "true" ]]; then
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
fi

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

# ── Summary ─────────────────────────────────────────────────
header "Deployment Summary"

echo -e "  AWS Profile:    ${BOLD}$AWS_PROFILE${NC}"
echo -e "  AWS Region:     ${BOLD}$AWS_REGION${NC}"
echo -e "  Account ID:     ${BOLD}$ACCOUNT_ID${NC}"
echo -e "  Domain:         ${BOLD}${APP_DOMAIN:-<CloudFront default>}${NC}"
echo -e "  .env file:      ${BOLD}${ENV_FILE}${NC}"
if [[ "$ENV_ONLY" == "true" ]]; then
echo -e "  Mode:           ${BOLD}Env update only (no CDK, no build)${NC}"
else
echo -e "  Fargate CPU:    ${BOLD}$FARGATE_CPU${NC}"
echo -e "  Fargate Memory: ${BOLD}${FARGATE_MEMORY} MiB${NC}"
echo -e "  Self sign-up:   ${BOLD}$SELF_SIGNUP${NC}"
echo -e "  Skip Bootstrap: ${BOLD}$SKIP_CDK_BOOTSTRAP${NC}"
echo -e "  Skip CDK:       ${BOLD}$SKIP_CDK_DEPLOY${NC}"
fi
echo ""

confirm "Proceed with deployment?" || { warn "Aborted."; exit 0; }

# ── Persist deployment config for CDK ──────────────────────
DEPLOY_CONFIG="$INFRA_DIR/deploy.config.json"
info "Writing deployment config to $DEPLOY_CONFIG"
python3 -c "
import json
config = {}
try:
    with open('$DEPLOY_CONFIG') as f:
        config = json.load(f)
except: pass
domain = '$APP_DOMAIN'
cert = '$CERTIFICATE_ARN'
if domain:
    config['domainName'] = domain
if cert:
    config['certificateArn'] = cert
with open('$DEPLOY_CONFIG', 'w') as f:
    json.dump(config, f, indent=2)
    f.write('\n')
"
log "Deployment config saved"

# ── CDK Bootstrap ───────────────────────────────────────────
if [[ "$SKIP_CDK_BOOTSTRAP" != "true" ]]; then
  header "CDK Bootstrap"
  info "Bootstrapping CDK in $ACCOUNT_ID/$AWS_REGION..."
  cd "$INFRA_DIR"
  npm install --silent
  CDK_DEFAULT_ACCOUNT="$ACCOUNT_ID" CDK_DEFAULT_REGION="$AWS_REGION" \
    $CDK bootstrap "aws://$ACCOUNT_ID/$AWS_REGION" ${CDK_PROFILE_ARGS[@]+"${CDK_PROFILE_ARGS[@]}"}
  log "CDK bootstrap complete"
fi

# ── Build the metering admin console SPA (metering only) ────
# The MeteringStack ships console/dist to S3 as a deploy asset; synth fails
# with a clear message if the build is missing (docs/METERING.md).
if [[ "${METERING:-off}" == "on" && "$SKIP_CDK_DEPLOY" != "true" ]]; then
  header "Building metering admin console"
  (cd "$SCRIPT_DIR/console" && npm ci --silent && npm run build --silent) \
    && log "console built (console/dist)" \
    || { err "Metering console build failed (need node+npm; see console/README.md)."; exit 1; }
fi

# ── Vendor boto3 for the gateway provisioner Lambda ─────────
# The Lambda python3.12 runtime bundles boto3 < 1.43, which does not know the
# AgentCore "inference" gateway-target parameter. Vendor a current boto3 into
# the provisioner asset so it can create the bedrock-mantle inference target.
# (gitignored; installed here at deploy time.)
if [[ "$SKIP_CDK_DEPLOY" != "true" ]]; then
  header "Vendoring provisioner dependencies"
  PIP="python3 -m pip"; command -v pip3 >/dev/null 2>&1 && PIP="pip3"
  PROV_DIR="$SCRIPT_DIR/gateway/provisioner"
  if [[ ! -d "$PROV_DIR/boto3" ]]; then
    $PIP install --quiet --target "$PROV_DIR" -r "$PROV_DIR/requirements.txt" \
      && log "boto3 vendored into gateway/provisioner" \
      || { err "Failed to vendor boto3 (need python3 + pip)."; exit 1; }
  else
    log "provisioner boto3 already vendored"
  fi

  # The opt-in model-refresher Lambda (enableModelRefresh) also needs a current
  # boto3 + requests. Only vendor when the flag is on, so default deploys stay lean.
  if [[ "$(cd "$INFRA_DIR" && npx --no-install cdk context 2>/dev/null | grep -c 'enableModelRefresh.*true')" != "0" \
        || "${ENABLE_MODEL_REFRESH:-false}" == "true" ]]; then
    REFR_DIR="$SCRIPT_DIR/gateway/refresher"
    if [[ ! -d "$REFR_DIR/boto3" ]]; then
      $PIP install --quiet --target "$REFR_DIR" -r "$REFR_DIR/requirements.txt" \
        && log "boto3 + requests vendored into gateway/refresher" \
        || { err "Failed to vendor refresher deps (need python3 + pip)."; exit 1; }
    else
      log "refresher deps already vendored"
    fi
  fi
fi

# ── CDK Deploy ──────────────────────────────────────────────
if [[ "$SKIP_CDK_DEPLOY" != "true" ]]; then
  header "CDK Deploy"
  cd "$INFRA_DIR"
  npm install --silent

  if [[ "$METERING" == "on" ]]; then
    info "Deploying the five base stacks plus opt-in Metering (CDK resolves dependencies)."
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

  # Open WebUI image: selected via .env OPEN_WEBUI_IMAGE (tag or digest); unset
  # means "the latest official release". scripts/resolve-owui-image.py turns the
  # selection into an immutable @sha256 digest reference so the task definition
  # is deterministic — every task launch (autoscaling, crash replacement,
  # redeploys) runs identical bytes until the operator deliberately upgrades.
  # An explicit digest skips the network; an unresolvable tag proceeds with a
  # warning; the unset default fails hard rather than guess.
  OWUI_IMAGE=$(python3 "$SCRIPT_DIR/scripts/resolve-owui-image.py" ${OPEN_WEBUI_IMAGE:+"$OPEN_WEBUI_IMAGE"}) || {
    err "Open WebUI image resolution failed (see message above)."
    exit 1
  }
  IMAGE_CTX=(-c "openWebuiImage=${OWUI_IMAGE}")
  info "Open WebUI image: $OWUI_IMAGE"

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

  # ${arr[@]+...} expansion: bash <4.4 treats an empty array as unset under
  # set -u, so a bare "${REFRESH_CTX[@]}" would abort default deploys on macOS.
  CDK_DEFAULT_ACCOUNT="$ACCOUNT_ID" CDK_DEFAULT_REGION="$AWS_REGION" \
    $CDK deploy --all "${METERING_CTX[@]}" "${SIGNUP_CTX[@]}" ${REFRESH_CTX[@]+"${REFRESH_CTX[@]}"} "${IMAGE_CTX[@]}" "${SIZE_CTX[@]}" ${CDK_PROFILE_ARGS[@]+"${CDK_PROFILE_ARGS[@]}"} --require-approval "$([ "$SKIP_CONFIRM" = "true" ] && echo never || echo broadening)"
  log "CDK deploy complete"
fi

# ── Collect stack outputs ───────────────────────────────────
header "Collecting Stack Outputs"

CF_DOMAIN=$(stack_output "OpenWebUI-Compute" "DistributionDomainName")
CF_ID=$(stack_output "OpenWebUI-Compute" "DistributionId")
APP_URL=$(stack_output "OpenWebUI-Compute" "AppUrl")
SERVICE_NAME=$(stack_output "OpenWebUI-Compute" "ServiceName")
APP_IMAGE_URI=$(stack_output "OpenWebUI-Compute" "AppImageUri")
USER_POOL_ID=$(stack_output "OpenWebUI-Auth" "UserPoolId")
CLIENT_ID=$(stack_output "OpenWebUI-Auth" "UserPoolClientId")
COGNITO_DOMAIN_OUT=$(stack_output "OpenWebUI-Auth" "CognitoDomain")

# Fail fast if the stacks aren't there — otherwise empty values would be
# written into .env and the first hard error would be a cryptic Cognito call.
if [[ -z "$APP_URL" || -z "$USER_POOL_ID" || -z "$CLIENT_ID" ]]; then
  err "Could not read stack outputs (OpenWebUI-Compute / OpenWebUI-Auth) in $AWS_REGION."
  err "Are the stacks deployed in this account/region? For --env-only, run a full ./deploy.sh first."
  exit 1
fi

log "App URL:           $APP_URL"
log "CloudFront Domain: $CF_DOMAIN"
log "ECS Service:       $SERVICE_NAME"

# ── Auto-populate .env with infrastructure values ───────────
header "Updating .env with Infrastructure Values"

# Create .env from template if it doesn't exist
if [[ ! -f "$ENV_FILE" ]]; then
  if [[ -f "$SCRIPT_DIR/.env.example" ]]; then
    cp "$SCRIPT_DIR/.env.example" "$ENV_FILE"
    info "Created .env from .env.example"
  else
    touch "$ENV_FILE"
  fi
fi

# Update infrastructure values in .env (these come from CDK stack outputs).
# python3 instead of sed -i: values like WEBUI_AUTH_SIGNOUT_REDIRECT_URL
# contain '&', which sed expands to the whole matched line (corrupting the
# file on every redeploy), and BSD/macOS sed -i needs a suffix argument.
update_env_var() {
  local key="$1" value="$2"
  ENV_KEY="$key" ENV_VALUE="$value" ENV_FILE_PATH="$ENV_FILE" python3 - <<'PYEOF'
import os

key = os.environ['ENV_KEY']
value = os.environ['ENV_VALUE']
path = os.environ['ENV_FILE_PATH']

lines = []
if os.path.exists(path):
    with open(path) as f:
        lines = f.read().splitlines()

replaced = False
for i, line in enumerate(lines):
    if line.startswith(key + '='):
        lines[i] = f'{key}={value}'
        replaced = True
        break
if not replaced:
    lines.append(f'{key}={value}')

with open(path, 'w') as f:
    f.write('\n'.join(lines) + '\n')
PYEOF
}

update_env_var "WEBUI_URL" "$APP_URL"
update_env_var "OAUTH_CLIENT_ID" "$CLIENT_ID"
update_env_var "OPENID_PROVIDER_URL" "https://cognito-idp.${AWS_REGION}.amazonaws.com/${USER_POOL_ID}/.well-known/openid-configuration"
update_env_var "OPENID_REDIRECT_URI" "${APP_URL}/oauth/oidc/callback"
update_env_var "OAUTH_PROVIDER_NAME" "Amazon Cognito"
update_env_var "ENABLE_OAUTH_SIGNUP" "true"
update_env_var "DEFAULT_USER_ROLE" "pending"
update_env_var "OAUTH_SCOPES" "openid email profile"
update_env_var "ENABLE_OAUTH_PERSISTENT_CONFIG" "false"
update_env_var "OAUTH_USERNAME_CLAIM" "email"
update_env_var "ENABLE_OAUTH_ROLE_MANAGEMENT" "true"
update_env_var "OAUTH_ROLES_CLAIM" "cognito:groups"
update_env_var "OAUTH_ADMIN_ROLES" "admin,webui-admins,admins"
update_env_var "OAUTH_ALLOWED_ROLES" "admin,webui-admins,admins,user,power-users,basic-users"
update_env_var "ENABLE_OAUTH_GROUP_MANAGEMENT" "true"
update_env_var "OAUTH_GROUP_CLAIM" "cognito:groups"
update_env_var "ENABLE_OAUTH_GROUP_CREATION" "true"
update_env_var "OAUTH_MERGE_ACCOUNTS_BY_EMAIL" "true"
update_env_var "WEBUI_AUTH_SIGNOUT_REDIRECT_URL" "https://${COGNITO_DOMAIN_OUT}/logout?client_id=${CLIENT_ID}&logout_uri=${APP_URL}/auth"
update_env_var "S3_BUCKET_NAME" "$(stack_output 'OpenWebUI-Data' 'S3BucketName')"
update_env_var "S3_REGION_NAME" "$AWS_REGION"

# Reload .env after updates
load_env_file

log ".env updated with infrastructure values"

# ── Sync Cognito client secret to Secrets Manager ──────────
header "Syncing Cognito Client Secret"

CLIENT_SECRET=$(aws_cmd cognito-idp describe-user-pool-client \
  --user-pool-id "$USER_POOL_ID" \
  --client-id "$CLIENT_ID" \
  --query 'UserPoolClient.ClientSecret' \
  --output text)

if [[ -n "$CLIENT_SECRET" && "$CLIENT_SECRET" != "None" ]]; then
  aws_cmd secretsmanager put-secret-value \
    --secret-id "open-webui/cognito-client-secret" \
    --secret-string "$CLIENT_SECRET" >/dev/null
  log "Cognito client secret synced to Secrets Manager"
else
  warn "No client secret found"
fi

# ── Update ECS environment variables from .env ──────────────
header "Updating ECS Environment Variables"

info "Building environment overrides from .env..."
ENV_OVERRIDES=$(build_ecs_env_overrides)
ENV_COUNT=$(echo "$ENV_OVERRIDES" | python3 -c "import sys,json; print(len(json.load(sys.stdin)))")
log "Found $ENV_COUNT application env vars to set"

# Get current task definition and create new revision with updated env vars
TASK_DEF_ARN=$(aws_cmd ecs describe-services \
  --cluster open-webui-cluster \
  --services "$SERVICE_NAME" \
  --query 'services[0].taskDefinition' --output text)

info "Current task definition: $TASK_DEF_ARN"

# Get the task def, merge env vars, register new revision
TASKDEF_JSON=$(mktemp) && TASKDEF_NEW_JSON=$(mktemp)
trap 'rm -f "$TASKDEF_JSON" "$TASKDEF_NEW_JSON"' EXIT
aws_cmd ecs describe-task-definition --task-definition "$TASK_DEF_ARN" \
  --query 'taskDefinition' --output json > "$TASKDEF_JSON"

ENV_OVERRIDES_JSON="$ENV_OVERRIDES" TASKDEF_JSON="$TASKDEF_JSON" \
  TASKDEF_NEW_JSON="$TASKDEF_NEW_JSON" python3 - <<'PYEOF'
import json, os

with open(os.environ['TASKDEF_JSON']) as f:
    td = json.load(f)

# Merge .env overrides into container environment
env_overrides = json.loads(os.environ['ENV_OVERRIDES_JSON'])
override_keys = {e['name'] for e in env_overrides}

# Deprecated vars to remove from previous task definitions
deprecated_vars = {
    'ENABLE_COGNITO_AUTH', 'COGNITO_USER_POOL_ID', 'COGNITO_CLIENT_ID',
    'COGNITO_DOMAIN', 'COGNITO_REGION', 'COGNITO_REDIRECT_URI',
    'BEDROCK_GROUP_MODEL_ACCESS', 'BEDROCK_ENFORCE_GROUP_ACCESS',
    'BEDROCK_USER_TOKEN_QUOTA_ENABLED', 'BEDROCK_USER_DAILY_TOKEN_LIMIT',
    'BEDROCK_USER_MONTHLY_TOKEN_LIMIT', 'BEDROCK_GROUP_TOKEN_QUOTAS',
    'BEDROCK_MODEL_PRICING', 'BEDROCK_USAGE_RETENTION_DAYS',
}

container = td['containerDefinitions'][0]
existing_env = [e for e in container.get('environment', [])
                if e['name'] not in override_keys and e['name'] not in deprecated_vars]
container['environment'] = existing_env + env_overrides

# Keep only fields needed for register-task-definition
keep_fields = [
    'family', 'taskRoleArn', 'executionRoleArn', 'networkMode',
    'containerDefinitions', 'volumes', 'placementConstraints',
    'requiresCompatibilities', 'cpu', 'memory', 'runtimePlatform',
]
new_td = {k: td[k] for k in keep_fields if k in td}

with open(os.environ['TASKDEF_NEW_JSON'], 'w') as f:
    json.dump(new_td, f)
PYEOF

NEW_TASK_DEF_ARN=$(aws_cmd ecs register-task-definition \
  --cli-input-json "file://$TASKDEF_NEW_JSON" \
  --query 'taskDefinition.taskDefinitionArn' --output text)

log "Registered new task definition: $NEW_TASK_DEF_ARN"

# ── Update Cognito callback URLs ────────────────────────────
header "Updating Cognito Callback URLs"

ACTUAL_CALLBACK="${APP_URL}/oauth/oidc/callback"
ACTUAL_LOGOUT="${APP_URL}/auth"

aws_cmd cognito-idp update-user-pool-client \
  --user-pool-id "$USER_POOL_ID" \
  --client-id "$CLIENT_ID" \
  --callback-urls "$ACTUAL_CALLBACK" \
  --logout-urls "$ACTUAL_LOGOUT" \
  --allowed-o-auth-flows "code" \
  --allowed-o-auth-scopes "openid" "email" "profile" \
  --allowed-o-auth-flows-user-pool-client \
  --supported-identity-providers "COGNITO" >/dev/null
log "Cognito callback URL updated to OIDC path"

# ── Deploy new task definition to ECS ───────────────────────
header "Deploying to ECS"

info "Updating service with new task definition..."
aws_cmd ecs update-service \
  --cluster open-webui-cluster \
  --service "$SERVICE_NAME" \
  --task-definition "$NEW_TASK_DEF_ARN" \
  --force-new-deployment >/dev/null
log "ECS deployment triggered"

info "Waiting for service to stabilize..."
aws_cmd ecs wait services-stable \
  --cluster open-webui-cluster \
  --services "$SERVICE_NAME" 2>/dev/null && \
  log "ECS service is stable" || \
  warn "Timed out waiting — check ECS console for status"

# ── Done ────────────────────────────────────────────────────
header "Deployment Complete"

echo -e "  ${GREEN}Application URL:${NC}    ${BOLD}$APP_URL${NC}"
echo -e "  ${GREEN}CloudFront Domain:${NC}  ${BOLD}$CF_DOMAIN${NC}"
echo -e "  ${GREEN}CloudFront ID:${NC}      ${BOLD}$CF_ID${NC}"
echo -e "  ${GREEN}Cognito Domain:${NC}     ${BOLD}https://$COGNITO_DOMAIN_OUT (Managed Login)${NC}"
echo -e "  ${GREEN}ECS Cluster:${NC}        ${BOLD}open-webui-cluster${NC}"
echo -e "  ${GREEN}ECS Service:${NC}        ${BOLD}$SERVICE_NAME${NC}"
if [[ -n "$APP_IMAGE_URI" ]]; then
echo -e "  ${GREEN}Image (official):${NC}   ${BOLD}$APP_IMAGE_URI${NC}"
fi
echo ""
echo -e "  ${CYAN}Quick commands (effective profile/region/topology):${NC}"
QUICK_COMMON=(--region "$AWS_REGION")
[[ -n "$AWS_PROFILE" ]] && QUICK_COMMON+=(--profile "$AWS_PROFILE")
QUICK_TOPOLOGY=(--cpu "$FARGATE_CPU" --memory "$FARGATE_MEMORY")
if [[ "$METERING" == "on" ]]; then
  QUICK_TOPOLOGY+=(--metering --metering-mode "$METERING_MODE")
fi
if [[ "$SELF_SIGNUP" == "on" ]]; then
  QUICK_TOPOLOGY+=(--self-signup)
fi
QUICK_ENV=$(printf '%q ' ./deploy.sh --env-only "${QUICK_COMMON[@]}")
QUICK_REDEPLOY=$(printf '%q ' ./deploy.sh --skip-bootstrap "${QUICK_COMMON[@]}" "${QUICK_TOPOLOGY[@]}")
QUICK_FULL=$(printf '%q ' ./deploy.sh "${QUICK_COMMON[@]}" "${QUICK_TOPOLOGY[@]}")
echo -e "    Update env vars only:    ${BOLD}${QUICK_ENV% }${NC}"
echo -e "    Redeploy (infra+image):  ${BOLD}${QUICK_REDEPLOY% }${NC}"
echo -e "    Full redeploy:           ${BOLD}${QUICK_FULL% }${NC}"
if [[ -n "$APP_DOMAIN" ]]; then
  echo -e "    DNS CNAME:        ${BOLD}$APP_DOMAIN → $CF_DOMAIN${NC}"
fi
echo ""
log "Done! 🚀"
