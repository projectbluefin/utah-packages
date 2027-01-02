#!/usr/bin/env bash
# Verify the exact image digest before the publish workflow reads its repository.
# A missing signature is recoverable only for a Canary-only tag: an earlier run
# may have pushed it before a transient Sigstore outage stopped signing. Exit 20
# tells the caller to discard that image and start with an empty repository.

# shellcheck shell=bash

set -euo pipefail

image_ref=${1:?missing image digest reference}
publish_tag=${2:-}
identity_regexp=${3:?missing signer identity regexp}
verify_log=$(mktemp)
trap 'rm -f "$verify_log"' EXIT

if cosign verify --new-bundle-format=false "$image_ref" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp "$identity_regexp" >"$verify_log" 2>&1; then
  cat "$verify_log"
  exit 0
else
  verify_status=$?
fi

cat "$verify_log" >&2
if [[ "$publish_tag" =~ ^canary-[[:alnum:]._-]+$ ]] \
  && grep -Fq 'Error: no signatures found' "$verify_log"; then
  echo "::warning title=unsigned canary seed::discarding ${publish_tag}; starting from an empty repository" >&2
  exit 20
fi

exit "$verify_status"
