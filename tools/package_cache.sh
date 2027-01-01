#!/usr/bin/env bash
# Restore or publish one package's RPMs in the package cache (build-stage.yml).
#
# A cache hit skips the build and ends up in the signed repository, so an entry
# is only used when build-stage.yml signed it on a ref this run trusts, for
# exactly this key (docs/skills/repeated-mistakes.md, entry 19). Anything else
# is a miss: the package is built, and its signed entry replaces the bad one.
#
#   package_cache.sh restore <key>   prints hit=true or hit=false on stdout
#   package_cache.sh publish <key>

# shellcheck shell=bash
set -euo pipefail

mode=${1:?missing mode}
key=${2:?missing cache key}
[[ "$key" =~ ^[0-9a-f]{32}$ ]] || { echo "not a cache key: $key" >&2; exit 1; }
: "${GITHUB_TOKEN:?}" "${GITHUB_ACTOR:?}" "${GITHUB_REPOSITORY:?}" "${GITHUB_REF:?}" "${RUNNER_TEMP:?}"

label=org.projectbluefin.cache.key
repository="ghcr.io/$(printf '%s' "${GITHUB_REPOSITORY%%/*}" | tr '[:upper:]' '[:lower:]')/utah-packages-cache"
image="$repository:$key"
# cosign reads the Docker config, not podman's own auth file.
export DOCKER_CONFIG="$RUNNER_TEMP/package-cache-auth"
auth="$DOCKER_CONFIG/config.json"

login() {
  mkdir -p "$DOCKER_CONFIG"
  printf '%s' "$GITHUB_TOKEN" | podman login ghcr.io -u "$GITHUB_ACTOR" --password-stdin --authfile "$auth" >&2
}

# Brackets every character a ref could carry that a regexp would read as syntax.
quote() { printf '%s' "$1" | sed 's/[.+(){}|$]/[&]/g'; }

miss() {
  echo "$1" >&2
  echo "hit=false"
  exit 0
}

restore() {
  local digest refs container
  login || miss "::warning title=package cache unavailable::could not authenticate to GHCR"
  podman pull --authfile "$auth" "$image" >&2 || miss "cache miss: $key"
  # Everything below names the digest that was pulled; the tag can move.
  digest=$(podman image inspect "$image" --format '{{index .RepoDigests 0}}' | sed 's/.*@//')
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || miss "::warning title=package cache rejected::no digest for $key"
  # A run trusts its own ref. main also trusts the two bump branches, whose
  # gate builds exactly what it then merges.
  refs=$(quote "$GITHUB_REF")
  if [ "$GITHUB_REF" = refs/heads/main ]; then
    refs+='|refs/heads/bump/(upstream-sources|rawhide-imports)'
  fi
  cosign verify "$repository@$digest" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity-regexp "^https://github[.]com/$(quote "$GITHUB_REPOSITORY")/[.]github/workflows/build-stage[.]yml@($refs)\$" >&2 \
    || miss "::warning title=package cache rejected::$key is not signed by a trusted build; building it"
  # Without this, a genuine entry could be re-tagged under another key.
  [ "$(podman image inspect "$repository@$digest" --format "{{index .Labels \"$label\"}}")" = "$key" ] \
    || miss "::warning title=package cache rejected::$repository@$digest was not built for $key; building it"
  container=$(podman create "$repository@$digest" /bin/true)
  mkdir -p work/result
  podman cp "$container:/rpms/." work/result/
  podman rm "$container" >&2
  test -n "$(find work/result -name '*.rpm' -print -quit)"
  echo "cache hit: $key" >&2
  echo "hit=true"
}

publish() {
  test -n "$(find work/result -name '*.rpm' -print -quit)"
  printf 'FROM scratch\nCOPY work/result /rpms\n' > Containerfile.package-cache
  if ! login; then
    echo "::warning title=package cache unavailable::could not authenticate to GHCR"
    return 0
  fi
  podman build --tag "$image" --label "$label=$key" --file Containerfile.package-cache . \
    && podman push --authfile "$auth" --digestfile "$RUNNER_TEMP/package-cache-digest" "$image" \
    && bash "$(dirname "$0")/cosign_backoff.sh" cosign sign --yes "$repository@$(cat "$RUNNER_TEMP/package-cache-digest")" \
    || echo "::warning title=package cache publish failed::the build artifact remains valid; a later run will rebuild this package"
}

case "$mode" in
  restore) restore ;;
  publish) publish ;;
  *) echo "unknown mode: $mode" >&2; exit 1 ;;
esac
