#!/usr/bin/env bash
# Verify the exact image digest before the publish workflow reads its repository.
# A missing signature is recoverable: an earlier run may have pushed the tag
# before a transient Sigstore outage stopped signing. By default only a
# Canary-only tag may be discarded; pass a non-empty fourth argument when the
# caller never copies unsigned bytes and decides for itself what may replace
# them. Exit 20 tells the caller to discard that image.

# shellcheck shell=bash

set -euo pipefail

image_ref=${1:?missing image digest reference}
publish_tag=${2:-}
identity_regexp=${3:?missing signer identity regexp}
recover_any_unsigned=${4:-}
verify_log=$(mktemp)
trap 'rm -f "$verify_log"' EXIT

if cosign verify "$image_ref" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp "$identity_regexp" >"$verify_log" 2>&1; then
  cat "$verify_log"
  exit 0
else
  verify_status=$?
fi

cat "$verify_log" >&2
if grep -Fq 'Error: no signatures found' "$verify_log" \
  && { [ -n "$recover_any_unsigned" ] || [[ "$publish_tag" =~ ^canary-[[:alnum:]._-]+$ ]]; }; then
  if [[ "$publish_tag" =~ ^canary-[[:alnum:]._-]+$ ]]; then
    echo "::warning title=unsigned canary seed::discarding ${publish_tag}; starting from an empty repository" >&2
  fi
  exit 20
fi

exit "$verify_status"
