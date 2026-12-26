#!/bin/bash
# A hermetic mock build, the way Hummingbird's ci/build_rpms.sh --hermetic
# does it: resolve the build root once and record it, then build offline from
# exactly that record.
#
#   hermetic_build.sh lock    online: render the mock config, let mock
#                             resolve every BuildRequires (dynamic ones
#                             included) and write buildroot_lock.json
#   hermetic_build.sh preflight  optional, before lock: render the mock config
#                             and record the state of the package
#                             repositories in hermetic/snapshot; leaves
#                             no snapshot when one cannot be read
#   hermetic_build.sh build   materialize the lock into a local repository,
#                             then build with no network at all
#
# Run by build-stage.yml inside the shared build root (utah-buildroot:run),
# privileged, with /work, /packages, /repos (config) and /tools mounted.
# Between the two phases the workflow computes the package cache key from
# the lock, so a cache hit skips the offline build entirely.
#
# Environment: PACKAGE, FACTORY_REPO, DIST_BUMP, BUILDROOT_ICU77,
# BOOTSTRAP_IMAGE (the pinned build root, from config/buildroot-image),
# ROOT_CACHE_DIR (a directory shared between builds; when set, builds that see
# the same repositories share mock's minimal root instead of each installing it),
# HERMETIC_NET_ATTEMPTS (how many times each online step may run, default 4),
# HERMETIC_NET_RETRY_BASE (first retry delay in seconds, default 5; each
# later attempt triples it, as tools/dnf_backoff.sh does on the other lane).
#
# Outputs under /work/hermetic: mock.cfg and mock.cfg.sha256, the lockfile
# lock/buildroot_lock.json with the SRPM mock built beside it, repo/ (build
# phase); /work/cache/root and /work/cache/disttag for the cache key; RPMs in
# /work/result.
set -euo pipefail
phase=${1:?lock or build}
# mock keeps upstream build code inside its chroot, away from /work, but the
# credential file setup-sccache leaves there is only for mozjs140 on the
# container lane. Drop it here too, so a lane change cannot expose it.
if [ "${PACKAGE:-}" != mozjs140 ]; then
  rm -f /work/tools/sccache.env /work/tools/sccache
fi
H=/work/hermetic
mkdir -p "$H" /work/cache /work/result /work/reports
# Only two steps in this lane reach the network: mock resolving the root
# into the lock, and mock-hermetic-repo fetching the 200-300 RPMs the lock
# names. Both fetch from Hummingbird's repositories and Fedora mirrors (a
# fetch retry goes through Fedora's redirector), and a single reset or
# short read there took down mdadm, setxkbmap and dmidecode in one run
# (#287) with nothing wrong in the package. Retry them; the offline build
# itself is never retried here, its %check retry is separate and deliberate.
NET_ATTEMPTS=${HERMETIC_NET_ATTEMPTS:-4}
NET_RETRY_BASE=${HERMETIC_NET_RETRY_BASE:-5}
NET_RETRY_FACTOR=3

# Run one online step up to NET_ATTEMPTS times: `online <label> <cleanup>
# <command...>`. cleanup runs before every retry so a half-fetched result
# never counts as a whole one. When retries are exhausted, classify all
# attempts together. An early download failure can leave an invalid RPM
# that later attempts reject without logging another download error.
# /work/reports/infra-failure records the outage: the build never ran, so the bump
# gate must not hold the package's version as broken (#1179). A lock resolve
# that loses the repository mid-query ends `Command failed: ... repoquery`
# with no dnf error text (#287), so that counts too unless dnf named a
# dependency problem. A dependency error takes precedence over earlier
# transfer warnings from downloads that recovered.
NET_ERRORS='All mirrors were tried|No more mirrors to try|Curl error|Cannot download|Status code: 5[0-9][0-9]|IncompleteRead|Connection reset|ConnectionResetError|Connection aborted|RemoteDisconnected|Read timed out|MaxRetryError'
SILENT_RESOLVE='Command failed: .*repoquery'
DEP_ERRORS='No match for argument|Failed to resolve the transaction|nothing provides|Problem: |conflicting requests|none of the providers can be installed'
infra_failed() {
  grep -qE "$DEP_ERRORS" "$1" && return 1
  grep -qE "$NET_ERRORS|$SILENT_RESOLVE" "$1"
}
REPORT_DIR=${REPORT_DIR:-/work/reports}
online() {
  label=$1 cleanup=$2
  shift 2
  attempt=1
  delay=$NET_RETRY_BASE
  mkdir -p "$REPORT_DIR"
  log=$REPORT_DIR/online.log
  : > "$log"
  while true; do
    status=0
    "$@" 2>&1 | tee -a "$log" || status=$?
    if [ "$status" -eq 0 ]; then
      return 0
    fi
    if [ "$attempt" -ge "$NET_ATTEMPTS" ]; then
      echo "::error title=$label failed::$PACKAGE: $label failed $attempt times (last exit $status)"
      if infra_failed "$log"; then
        echo "$label" > "$REPORT_DIR/infra-failure"
      fi
      return "$status"
    fi
    echo "::warning title=$label retry::$PACKAGE: $label failed (exit $status); attempt $((attempt + 1)) of $NET_ATTEMPTS in ${delay}s"
    sleep "$delay"
    $cleanup
    delay=$((delay * NET_RETRY_FACTOR))
    attempt=$((attempt + 1))
  done
}

install_tools() {
  # The Konflux step image (containers/konflux-tools) ships these already;
  # skipping dnf there avoids refetching the Fedora metadata on every call.
  rpm -q mock createrepo_c rpm-build python3 iproute >/dev/null 2>&1 \
    || dnf -y -q install mock createrepo_c rpm-build python3 iproute >/dev/null
  # The keys the mock config verifies Fedora and Hummingbird with
  # (tools/mock_config.py KEYS_DIR); mock copies them into its chroots.
  install -D -m 0644 -t /etc/pki/mock /repos/keys/RPM-GPG-KEY-*
  # mock builds as the user who invoked it. Invoked as root, the whole
  # build ran as root, and flac's %check refused it -- "iterator claims file
  # is writable when tester thinks it should not be; are you running as
  # root?" -- exactly the failure the container lane's mockbuild user fixed.
  # Hummingbird runs its mock as mockbuilder for the same reason.
  id -u mockbuilder >/dev/null 2>&1 || useradd -m -G mock mockbuilder
  mkdir -p "$H" /work/result /work/cache /work/staged
  chown -R mockbuilder:mock "$H" /work/result /work/cache /work/staged
  # mock pulls the bootstrap image with podman inside this container. The
  # container root is overlayfs, which podman cannot stack overlay on, so
  # its storage lives on the volume build-stage.yml mounts there.
  mkdir -p /etc/containers
  printf "[storage]\ndriver = \"overlay\"\ngraphroot = \"/var/lib/containers/storage\"\n" \
    > /etc/containers/storage.conf
}

render_config() {
  PRIOR=
  STAGES=
  if [ -n "$(find /work/prior -name "*.rpm" -print -quit 2>/dev/null)" ]; then
    createrepo_c -q /work/prior
    PRIOR=$(find /work/prior -name "*.rpm" -type f -print0 \
      | xargs -0 -r rpm -qp --qf "%{NAME}\n" 2>/dev/null | sort -u | paste -sd, -)
    STAGES=/work/prior
  fi
  HB_EXTRA=
  if [ "${BUILDROOT_ICU77:-false}" != true ]; then
    HB_EXTRA="libicu-77.*-*hum1,libicu-devel-77.*-*hum1"
  fi
  python3 /tools/mock_config.py \
    --output "$H/mock.cfg" \
    --factory-repo "${FACTORY_REPO:-}" \
    --stages-dir "$STAGES" \
    --prior-built "$PRIOR" \
    --bootstrap-image "$BOOTSTRAP_IMAGE" \
    --hummingbird-exclude "$HB_EXTRA" >/dev/null
  sha256sum "$H/mock.cfg" | tee "$H/mock.cfg.sha256"
}

# In the run's own directory: /work/cache outlives a run on Konflux, and a
# snapshot left there would describe the wrong moment.
SNAPSHOT=$H/snapshot
preflight() {
  install_tools
  render_config
  rm -f "$SNAPSHOT" "$SNAPSHOT.stable"
  if python3 /tools/repo_snapshot.py "$H/mock.cfg" > "$SNAPSHOT.new"; then
    mv "$SNAPSHOT.new" "$SNAPSHOT"
  else
    rm -f "$SNAPSHOT.new"
  fi
}

# mock keeps the root it installs before any BuildRequires as one tarball. It
# is the same for every package that renders the same mock.cfg against the same
# repositories, and installing it is most of a lock (2 of 3 minutes, 2026-12-22).
# The name covers all of that, so a tarball is only ever reused for a root mock
# would have installed identically; anything else misses and installs afresh.
MOCK_ROOT_CACHE=${MOCK_ROOT_CACHE:-/var/cache/mock/utah-hummingbird-x86_64/root_cache}
shared_root() {
  [ -n "${ROOT_CACHE_DIR:-}" ] && [ -s "$SNAPSHOT" ] || return 1
  printf '%s/%s.tar.gz\n' "$ROOT_CACHE_DIR" "$( { cat "$SNAPSHOT"; cut -d' ' -f1 "$H/mock.cfg.sha256"
    echo "$BOOTSTRAP_IMAGE"; rpm -q mock; } | sha256sum | cut -d' ' -f1)"
}
restore_root() {
  shared=$(shared_root) && [ -s "$shared" ] || return 0
  mkdir -p "$MOCK_ROOT_CACHE"
  if cp "$shared" "$MOCK_ROOT_CACHE/cache.tar.gz" && gzip -t "$MOCK_ROOT_CACHE/cache.tar.gz"; then
    # mock discards a root cache older than its configuration.
    touch "$MOCK_ROOT_CACHE/cache.tar.gz"
    chown -R mockbuilder:mock "$(dirname "$MOCK_ROOT_CACHE")"
    echo "minimal root: shared copy $(basename "$shared")"
  else
    rm -f "$MOCK_ROOT_CACHE/cache.tar.gz"
  fi
}
# Reuse is only sound when the repositories did not move while mock resolved.
save_root() {
  [ -s "$SNAPSHOT" ] || return 0
  if [ "$(python3 /tools/repo_snapshot.py "$H/mock.cfg")" != "$(cat "$SNAPSHOT")" ]; then
    echo "repositories changed during the lock; nothing shared"
    return 0
  fi
  touch "$SNAPSHOT.stable"
  shared=$(shared_root) || return 0
  if [ -s "$shared" ] || [ ! -s "$MOCK_ROOT_CACHE/cache.tar.gz" ]; then
    return 0
  fi
  mkdir -p "$ROOT_CACHE_DIR"
  find "$ROOT_CACHE_DIR" -maxdepth 1 -name '*.tar.gz*' -mtime +7 -delete || true
  part=$(mktemp "$shared.XXXXXX")
  if cp "$MOCK_ROOT_CACHE/cache.tar.gz" "$part" && mv "$part" "$shared"; then
    echo "minimal root: shared as $(basename "$shared")"
  else
    rm -f "$part"
  fi
}

lock() {
  install_tools
  render_config
  restore_root
  staged=/work/staged/$PACKAGE
  rm -rf "$staged" "$H/lock"
  mkdir -p "$staged"
  cp -a "/packages/$PACKAGE/." "$staged/"
  cp -a "/work/sources/$PACKAGE/." "$staged/"
  spec=$(find "$staged" -maxdepth 1 -name "*.spec" -print -quit)
  # Canary only (flaky_check): %check fails unless the build defines
  # canary_flaky_attempt 2, which only the retry below does. A marker file
  # cannot carry this lane's state: each attempt gets a fresh mock root.
  if [ -n "${FLAKY_CHECK:-}" ]; then
    sed -i "0,/^%check/s//%check\n[ \"%{?canary_flaky_attempt}\" = 2 ] || { echo canary: failing this check once on purpose; exit 1; }/" "$spec"
    grep -n -A1 "^%check" "$spec"
  fi
  # The disttag is Hummingbird's release tag, which a fresh mock root only
  # knows after it has resolved. Resolve with the shape of it, read the real
  # tag from the lock, and build with that.
  chown -R mockbuilder:mock "$staged"
  resolve_lock() {
    runuser -u mockbuilder -- mock -r "$H/mock.cfg" --calculate-build-dependencies \
      --spec "$spec" --sources "$staged" --resultdir "$H/lock" \
      --define "dist .hum1.bfin${DIST_BUMP:-}"
  }
  clean_lock() { rm -rf "$H/lock"; }
  online "lock resolve" clean_lock resolve_lock
  test -s "$H/lock/buildroot_lock.json"
  python3 - "$H/lock/buildroot_lock.json" <<'PY'
import json, re, sys
lock = json.load(open(sys.argv[1]))
rpms = lock["buildroot"]["rpms"]
def nevra(r):
    epoch = f"{r['epoch']}:" if r.get("epoch") else ""
    return f"{r['name']}-{epoch}{r['version']}-{r['release']}.{r['arch']}"
open("/work/cache/root", "w").write("".join(sorted(nevra(r) + "\n" for r in rpms)))
tags = sorted({m.group(0) for r in rpms if (m := re.search(r"hum\d+$", r["release"]))})
if not tags:
    sys.exit("no Hummingbird package in the locked root; cannot derive a disttag")
print(f"locked {len(rpms)} packages; Hummingbird tag {tags[0]}")
open("/work/cache/humtag", "w").write(tags[0] + "\n")
PY
  printf ".%s.bfin%s\n" "$(cat /work/cache/humtag)" "${DIST_BUMP:-}" > /work/cache/disttag
  ls "$H"/lock/*.src.rpm
  save_root
}

# Rewrite every Fedora mirror URL in a lock to Fedora's redirector. Any path
# that ends in fedora/linux/ (or the doubled fedora/fedora/linux/ some mirrors
# use), under whatever prefix that mirror serves it from -- /pub/, /fedora-linux/
# (run 48662266208: mirror.dst.ca refused connections and every retry kept the
# dead URL because its layout did not match), and so on -- matches; anything
# else, such as packages.redhat.com, is left exactly as it is.
redirect_fedora_urls() {
  python3 - "$1" <<'PY'
import json, re, sys
path = sys.argv[1]
FEDORA_PATH = re.compile(r"^https?://[^/]+/(?:[^/]+/)*?fedora/(?:fedora/)?linux/")
REDIRECTOR = "https://download.fedoraproject.org/pub/fedora/linux/"
lock = json.load(open(path))
for r in lock["buildroot"]["rpms"]:
    r["url"] = FEDORA_PATH.sub(REDIRECTOR, r["url"], count=1)
json.dump(lock, open(path, "w"))
PY
}

# Hummingbird has no redirector, and packages.redhat.com sits behind Akamai
# with max-age=86400: an edge that cached a bad answer for one RPM serves it
# to every retry of the same URL for up to a day (48 of 52 failed builds in run
# 44478890278 were one shadow-utils RPM with "not an RPM file (bad lead)",
# while the same URL fetched elsewhere was fine). The origin ignores an extra
# slash, the cache key does not, so each retry asks for a different spelling
# of the same path. The basename -- the file name mock-hermetic-repo saves
# and verify_hermetic_repo.py checks -- never changes, and verification is
# by SIGMD5 against the lock whatever URL served the bytes.
vary_hummingbird_urls() {
  python3 - "$1" "$2" <<'PY'
import json, re, sys
path, attempt = sys.argv[1], int(sys.argv[2])
PREFIX = "https://packages.redhat.com/api/pulp-content/public-hummingbird/"
SPELLINGS = (
    "https://packages.redhat.com/api/pulp-content/public-hummingbird//",
    "https://packages.redhat.com/api/pulp-content//public-hummingbird/",
    "https://packages.redhat.com/api//pulp-content/public-hummingbird/",
)
lock = json.load(open(path))
HOST = "https://packages.redhat.com/"
for r in lock["buildroot"]["rpms"]:
    url = r["url"]
    if not url.startswith(HOST):
        continue
    # Undo an earlier retry's spelling first; only this host is touched.
    url = HOST + re.sub(r"/{2,}", "/", url[len(HOST):])
    if url.startswith(PREFIX):
        r["url"] = SPELLINGS[(attempt - 2) % len(SPELLINGS)] + url[len(PREFIX):]
json.dump(lock, open(path, "w"))
PY
}

# Some Akamai edges in front of packages.redhat.com answer with
# Content-Encoding: gzip, and mock-hermetic-repo saves response.raw, the body
# still encoded. The "not an RPM file (bad lead)" shadow-utils in run
# 44735693275 was 1381217 bytes starting 1f8b; gzip -6 of the real
# 1523508-byte RPM is 1381142. A changed URL spelling gets the same encoding,
# so undo it here: an .rpm that is a gzip stream around an RPM lead becomes
# that RPM. Nothing is trusted for it -- verify_hermetic_repo.py still checks
# every file's SIGMD5 against the lock -- and createrepo_c, which failed on
# the encoded file, runs again on the next attempt with nothing left to fetch.
#
# A file whose gzip stream is itself corrupt cannot be unwrapped: zlib raises
# zlib.error, which is neither OSError nor EOFError. Letting that out of this
# step stopped the fetch before verify_hermetic_repo.py ran, so the file that
# could not be decoded was never removed and every retry fetched it again.
# An undecodable file is left exactly as it is: the verifier rejects it and
# the retry drops it.
unwrap_gzip_rpms() {
  python3 - "$1" <<'PY'
import gzip, sys, zlib
from pathlib import Path
for rpm in sorted(Path(sys.argv[1]).glob("*.rpm")):
    with rpm.open("rb") as handle:
        if handle.read(2) != b"\x1f\x8b":
            continue
    try:
        body = gzip.decompress(rpm.read_bytes())
    except (OSError, EOFError, zlib.error):
        continue
    if body[:4] != b"\xed\xab\xee\xdb":
        continue
    rpm.write_bytes(body)
    print(f"{rpm.name}: removed a gzip Content-Encoding the download kept ({len(body)} bytes)")
PY
}

materialize() {
  # mock-hermetic-repo downloads over HTTP(S) and saves the bootstrap image;
  # it cannot read file:// URLs, which is where the earlier stages and the
  # published factory live. Split the lock: the network half goes through
  # it, the local half is copied, and one repository is made of both.
  rm -rf "$H/repo"
  python3 - "$H/lock/buildroot_lock.json" "$H/lock/remote.json" "$H/local.txt" <<'PY'
import json, sys
from urllib.parse import unquote, urlparse
lock = json.load(open(sys.argv[1]))
local, remote = [], []
for r in lock["buildroot"]["rpms"]:
    (local if r["url"].startswith("file://") else remote).append(r)
lock["buildroot"]["rpms"] = remote
json.dump(lock, open(sys.argv[2], "w"))
open(sys.argv[3], "w").write("".join(unquote(urlparse(r["url"]).path) + "\n" for r in local))
print(f"{len(remote)} to download, {len(local)} already local")
PY
  # On success three lines are enough. On failure the cause -- createrepo_c
  # naming the RPM it could not read, a download error -- sits above the
  # traceback, so show the log without the per-RPM download noise.
  #
  # mock-hermetic-repo keeps whatever each URL answers, and the root was
  # resolved with gpgcheck=0, so a fetch only counts once every downloaded
  # RPM is the one the lock names: same SIGMD5, same NEVRA, nothing missing,
  # nothing extra (tools/verify_hermetic_repo.py). It is part of the fetch, so
  # a mismatch is cleaned up and fetched again like a dropped connection, and
  # every retry passes through the same check whatever URL served it.
  # The lock names whichever Fedora mirror the metalink handed mock, so a
  # dead mirror failed every retry. The first attempt uses the lock as
  # resolved. Each retry points Fedora URLs at Fedora's own redirector,
  # download.fedoraproject.org, which sends each request to a live mirror
  # from the same MirrorManager pool the metalink draws from: no mirror list
  # of our own, and no new host to trust. Hummingbird URLs keep their host and
  # path but change spelling per retry (vary_hummingbird_urls); file:// URLs
  # are never rewritten. Retry only RPMs not verified against the original lock.
  cp "$H/lock/remote.json" "$H/lock/pending.json"
  fetch_remote() {
    fetch_log="$H/fetch.log"
    fetch_status=0
    if [ "$attempt" -gt 1 ]; then
      # Keep verified RPMs, not the derived metadata or bootstrap image.
      # Mock's skopeo sync refuses an existing image destination, including
      # after an otherwise successful fetch whose RPMs failed verification.
      if [ -d "$H/repo" ]; then
        find "$H/repo" -mindepth 1 -maxdepth 1 -type d -exec rm -rf -- {} + || return
      fi
      redirect_fedora_urls "$H/lock/pending.json" || return
      vary_hummingbird_urls "$H/lock/pending.json" "$attempt" || return
    fi
    mock-hermetic-repo --lockfile "$H/lock/pending.json" --output-repo "$H/repo" \
      >"$fetch_log" 2>&1 || fetch_status=$?
    if [ "$fetch_status" -eq 0 ]; then
      tail -3 "$fetch_log"
    else
      grep -vE "Downloading |urllib3" "$fetch_log" | tail -40 || true
      # The filter above hides urllib3's outage lines (IncompleteRead, resets)
      # that `online` must still see to tell an outage from a bad lock.
      grep -E "urllib3" "$fetch_log" | grep -E "$NET_ERRORS" | tail -5 || true
    fi
    if [ -d "$H/repo" ]; then
      unwrap_gzip_rpms "$H/repo" || return
    fi
    verify_status=0
    python3 /tools/verify_hermetic_repo.py --lockfile "$H/lock/remote.json" --repo "$H/repo" \
      --retry-lockfile "$H/lock/pending.json" || verify_status=$?
    if [ "$fetch_status" -ne 0 ]; then
      return "$fetch_status"
    fi
    return "$verify_status"
  }
  online "lock fetch" true fetch_remote
  while read -r path; do
    [ -n "$path" ] || continue
    cp "$path" "$H/repo/"
  done < "$H/local.txt"
  # The repository as the offline build will see it -- downloads and the
  # local earlier-stage and factory RPMs together -- against the whole lock.
  # Nothing is retried here: the network is done, and a mismatch is fatal.
  python3 /tools/verify_hermetic_repo.py --lockfile "$H/lock/buildroot_lock.json" --repo "$H/repo"
  createrepo_c -q "$H/repo"
  echo "hermetic repository: $(find "$H/repo" -maxdepth 1 -name "*.rpm" | wc -l) RPMs"
}

build() {
  install_tools
  materialize
  srpm=$(find "$H/lock" -maxdepth 1 -name "*.src.rpm" -print -quit)
  disttag=$(cat /work/cache/disttag)
  # No network from here on: a new network namespace has no interface but
  # loopback, so neither mock nor anything in %build can reach out. mock
  # --hermetic-build itself installs only from the local repository.
  #
  # Loopback has to be brought up by hand -- a new namespace starts with lo
  # down -- or every test that serves on 127.0.0.1 fails: git's HTTP tests
  # (t0611 "serving ls-remote", t0410 "fetching of missing objects from an
  # HTTP server") did exactly that on the first wider-subset run.
  offline() {
    unshare --net -- bash -c 'ip link set lo up && exec "$@"' offline "$@"
  }
  build_offline() {
    attempt=$1
    rm -rf /work/result/*
    # mock keeps rpmbuild output in build.log rather than the Actions log.
    # Sample it while the build runs: a job timeout cannot upload artifacts.
    (
      while sleep 60; do
        if [ -s /work/result/build.log ]; then
          printf 'Build progress (%s, attempt %s):\n' "$(date -u +%FT%TZ)" "$attempt"
          tail -n 5 /work/result/build.log | cut -c 1-500 | sed 's/^/  | /'
        fi
      done
    ) &
    progress_pid=$!
    local build_status=0
    offline runuser -u mockbuilder -- mock --hermetic-build "$H/lock/buildroot_lock.json" "$H/repo" \
      --resultdir /work/result \
      --define "dist $disttag" \
      --define "debug_package %{nil}" \
      --define "__debug_install_post %{nil}" \
      --define "canary_flaky_attempt $attempt" \
      "$srpm" || build_status=$?
    kill "$progress_pid" 2>/dev/null || true
    wait "$progress_pid" 2>/dev/null || true
    return "$build_status"
  }
  # A failed %check is retried once, as in the other lanes.
  status=0
  build_offline 1 || status=$?
  if [ "$status" -ne 0 ] && grep -qE "Bad exit status from .*\(%check\)" /work/result/build.log 2>/dev/null; then
    echo "::warning title=flaky %check retry::$PACKAGE failed in %check (exit $status); retrying the build once"
    mkdir -p "/work/reports/check/$PACKAGE/attempt-1"
    cp /work/result/*.log "/work/reports/check/$PACKAGE/attempt-1/" || true
    status=0
    build_offline 2 || status=$?
    if [ "$status" -eq 0 ]; then
      echo "::warning title=flaky %check::$PACKAGE failed %check once and passed on retry"
      printf "%s\n" "$PACKAGE" > /work/reports/flaky-check
    fi
  fi
  if [ "$status" -ne 0 ]; then
    mkdir -p "/work/reports/check/$PACKAGE"
    cp /work/result/*.log "/work/reports/check/$PACKAGE/" 2>/dev/null || true
    chmod -R a+rX /work/reports/check || true
    exit "$status"
  fi
  # Only this package's binaries may leave the job: %build runs as the mock
  # user and mock copies out anything in RPMS/, and publish replaces by
  # %{SOURCERPM}. The lock SRPM is what mock was given, so its name is the
  # one every binary must claim. tools/check_rpm_source.sh, as in the
  # container lane.
  bash /tools/check_rpm_source.sh \
    "$(rpm -qp --nosignature --qf "%{NAME}" "$srpm")" /work/result
  # mock leaves the SRPM beside the binaries; the repository ships binaries.
  rm -f /work/result/*.src.rpm
  find /work/result -name "*.rpm" -type f -print0 | \
    xargs -0 -r rpm -qp --qf "%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\n"
  test -n "$(find /work/result -name "*.rpm" -type f -print -quit)"
  chmod -R a+rX /work/result /work/hermetic
}

case "$phase" in
  preflight) preflight ;;
  lock) lock ;;
  build) build ;;
  *) echo "unknown phase $phase" >&2; exit 2 ;;
esac
