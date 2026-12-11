#!/usr/bin/env bash
# Retry keyless cosign signing steps in .github/workflows/publish-repository.yml
# across transient Sigstore/Rekor/Fulcio/TUF outages.
#
# cosign v2.4.1 uploads each signature to Sigstore's Rekor v1 transparency log
# (POST https://rekor.sigstore.dev/api/v1/log/entries) through go-retryablehttp,
# which exhausts its 4 internal attempts inside ~7.5 seconds. When Rekor is
# intermittently returning server errors (status.sigstore.dev, issue #1470),
# all 4 attempts land inside the same bad window and kill both
# `cosign sign-blob` and `cosign sign` -- and when `cosign sign` fails after
# `podman push`, the published tag is left unsigned for the next run's
# `cosign verify` seed check.
#
# Waiting between outer attempts spreads retries across ~2.5 minutes
# (10s, 20s, 40s, 80s) so intermittent service errors can clear, while
# permanent failures (bad flags, missing files, denied credentials,
# verification mismatches) fail immediately on the first attempt with
# cosign's own exit code.

# shellcheck shell=bash

COSIGN_TRANSIENT_PATTERN='giving up after [0-9]+ attempt|\[(429|500|502|503|504)\]|(http|status|code)[[:space:]:=]+(429|500|502|503|504)([^0-9]|$)|internal server error|service unavailable|bad gateway|gateway timeout|too many requests|i/o timeout|context deadline exceeded|tls handshake timeout|connection reset|connection refused|temporary failure|unexpected eof|:[[:space:]]+eof($|[[:space:]])'

cosign_with_backoff() {
  : "${1:?missing command}"
  local max_attempts="${COSIGN_BACKOFF_ATTEMPTS:-5}"
  local delay="${COSIGN_BACKOFF_DELAY:-10}"
  local log
  local attempt
  local status

  log=$(mktemp)
  for ((attempt = 1; attempt <= max_attempts; attempt++)); do
    status=0
    ( set -o pipefail; "$@" 2>&1 | tee "$log" ) || status=$?
    if [ "$status" -eq 0 ]; then
      rm -f "$log"
      return 0
    fi
    if ! grep -qiE "$COSIGN_TRANSIENT_PATTERN" "$log"; then
      rm -f "$log"
      return "$status"
    fi
    if [ "$attempt" -eq "$max_attempts" ]; then
      echo "$1 failed after $max_attempts attempts" >&2
      rm -f "$log"
      return "$status"
    fi
    echo "::warning title=cosign retry::$1 attempt $attempt failed on a transient signing-service error, waiting ${delay}s" >&2
    sleep "$delay"
    delay=$((delay * 2))
  done
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  cosign_with_backoff "$@"
fi
