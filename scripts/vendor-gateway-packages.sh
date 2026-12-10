#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Vendors the Python packages of the gateway function that carries its own:
# the model refresher (enableModelRefresh).
#
#   scripts/vendor-gateway-packages.sh --refresher   the model refresher
#   scripts/vendor-gateway-packages.sh               nothing: a deployment
#                                                    without the refresher
#                                                    packages no function that
#                                                    needs this command
#
# The Lambda python3.12 runtime bundles boto3 < 1.43, which does not know the
# AgentCore "inference" gateway-target parameter, so the function's asset
# carries its own packages. They are not in git: this command installs them
# beside the handler, and the synthesis refuses to package a directory this
# command has not filled from its current lock file
# (infra/lib/vendored-packages.ts). deploy.sh runs it; a deployment with the
# refresher that does not come through deploy.sh runs it before `cdk synth` or
# `cdk deploy`.
#
# It needs python3 with pip and the package index. It reads no AWS credentials
# and makes no AWS call.
#
# requirements.txt in the directory is a lock file: exact versions with
# hashes, compiled from requirements.in by the command its header names. pip
# installs nothing whose hash is not in it. The wheels asked for are the
# function's (CPython 3.12 on x86_64 Linux, as infra/lib/gateway-stack.ts
# declares it), not this machine's, so the packages are the same wherever the
# command runs. The asset's hash is not: pip writes the packages' console
# scripts under bin/ with the path of the Python that ran it, and their hashes
# into the packages' RECORD files, so the function's asset differs from one
# machine to another in those files alone. The function runs none of them.
# The directory's .vendored file holds the lock file's SHA-256
# with the platform asked for, and the names installed: a lock file or a
# platform that changed since, or a name that is gone, installs again, and
# what the last install left is removed first.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENDOR_WHEELS=(--platform manylinux2014_x86_64 --implementation cp --python-version 3.12)

log() { echo "[✓] $*"; }
err() { echo "[✗] $*" >&2; }

REFRESHER=false
for arg in "$@"; do
  case "$arg" in
    --refresher) REFRESHER=true ;;
    -h|--help) echo "usage: scripts/vendor-gateway-packages.sh [--refresher]"; exit 0 ;;
    *) err "Unknown argument: $arg (usage: scripts/vendor-gateway-packages.sh [--refresher])"; exit 2 ;;
  esac
done

# What a run of the infra tests stands in while the packages are not vendored
# (infra/test/gateway-packages-placeholder.ts). A record that names it is of
# no install: one that a killed test run left behind is installed over.
TEST_PLACEHOLDER=vendored-placeholder-written-by-the-tests

PIP=""
find_pip() {   # asked only when there is something to install
  [[ -z "$PIP" ]] || return 0
  if pip3 --version >/dev/null 2>&1; then
    PIP="pip3"
  elif python3 -m pip --version >/dev/null 2>&1; then
    PIP="python3 -m pip"
  else
    err "python3 with pip is required to vendor the gateway function's packages."
    exit 1
  fi
}

vendored_from() {   # vendored_from DIR KEY: DIR holds what the install recorded as KEY left
  local dir=$1 want=$2 have name names=0
  [[ -f "$dir/.vendored" ]] || return 1
  {
    read -r have || return 1
    [[ "$have" == "$want" ]] || return 1
    while read -r name || [[ -n "$name" ]]; do
      [[ -n "$name" && "$name" != "$TEST_PLACEHOLDER" && -e "$dir/$name" ]] || return 1
      names=$((names + 1))
    done
  } < "$dir/.vendored"
  [[ $names -gt 0 ]]
}
vendor_requirements() {   # vendor_requirements DIR WHAT
  local dir=$1 what=$2 want tmp path name names=()
  want=$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' \
    "$dir/requirements.txt") || { err "Cannot read $dir/requirements.txt."; exit 1; }
  want="$want ${VENDOR_WHEELS[*]}"
  if vendored_from "$dir" "$want"; then
    log "$what packages already vendored from this requirements.txt"
    return 0
  fi
  find_pip
  tmp=$(mktemp -d)
  if ! $PIP install --quiet --no-compile --require-hashes --only-binary=:all: "${VENDOR_WHEELS[@]}" \
      --target "$tmp" -r "$dir/requirements.txt"; then
    rm -rf "$tmp"
    err "Failed to vendor the $what packages (need python3 + pip and the package index)."
    exit 1
  fi
  if [[ -z "$(ls -A "$tmp")" ]]; then
    rm -rf "$tmp"
    err "pip installed nothing for the $what from $dir/requirements.txt."
    exit 1
  fi
  if [[ -f "$dir/.vendored" ]]; then
    while read -r name || [[ -n "$name" ]]; do
      if [[ -n "$name" && "$name" != */* && "$name" != .* ]]; then rm -rf -- "${dir:?}/$name"; fi
    done < <(tail -n +2 "$dir/.vendored")
    rm -f "$dir/.vendored"
  fi
  for path in "$tmp"/*; do
    name=$(basename "$path")
    # A tree vendored before .vendored existed: the same package's older metadata goes too.
    if [[ "$name" == *-*.dist-info ]]; then rm -rf -- "${dir:?}/${name%%-*}"-*.dist-info; fi
    rm -rf -- "${dir:?}/$name"
    mv "$path" "$dir/" || { rm -rf "$tmp"; err "Cannot write the $what packages into $dir."; exit 1; }
    names+=("$name")
  done
  rm -rf "$tmp"
  printf '%s\n' "$want" "${names[@]}" > "$dir/.vendored"
  log "$what packages vendored into ${dir#"$REPO_DIR"/}"
}

if [[ "$REFRESHER" == true ]]; then
  vendor_requirements "$REPO_DIR/gateway/refresher" "refresher"
else
  log "nothing to vendor: only the model refresher carries packages (--refresher)"
fi
