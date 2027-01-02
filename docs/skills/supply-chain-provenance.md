---
name: supply-chain-provenance
description: >-
  Buildroot locking, pinned package signature keys, live package NEVRA
  snapshots, recipe provenance validation, source-lock name order, and the
  factory manifest published beside the OCI digest.
metadata:
  type: procedure
---

# Supply chain provenance and buildroot locking

A factory rebuild is only reviewable if it can say what it consumed. Three
inputs decide the output — the recipe, the source archive, and the build root —
and each of them used to be described by something mutable. This is what pins
them and what the run publishes about them.

## Choose the container by its job

Binary package builds use the hermetic Mock lane by default (#264), with
`ghcr.io/projectbluefin/utah-buildroot` pinned in
[`config/buildroot-image`](../../config/buildroot-image) and refreshed by
[`refresh-buildroot.yml`](../../.github/workflows/refresh-buildroot.yml).
Mock resolves each package's BuildRequires, locks the root, then builds
offline; installing those dependencies in the isolated root is not permission
to patch the outer container's toolchain at runtime.

The separately digest-pinned `quay.io/packit/packit` image serves SRPM
generation/import in
[`packit-srpm-chunk.yml`](../../.github/workflows/packit-srpm-chunk.yml) and
[`import-rawhide-package.yml`](../../.github/workflows/import-rawhide-package.yml).
Do not infer the binary build environment from an SRPM workflow's image.
When repairing container guidance, check both `AGENTS.md` and the execution
environment section of [`contributing.md`](../contributing.md) so the same
obsolete single-container rule does not survive in a second entry point.

### Red Hat Hardened Images: where they fit and where they do not

Red Hat publishes Hummingbird-built images, signed and free, at
`registry.access.redhat.com/hi/<name>` (catalog: <https://images.redhat.com>,
API in [`.agents/skills/hummingbird`](../../.agents/skills/hummingbird/SKILL.md)).
`:latest` is distroless (no shell, no dnf, UID 65532); `:latest-builder` adds
bash and dnf5. Use one when the job only needs what the image carries, and pin
it `tag@sha256:` so the `build-root-image` Renovate manager (which matches
`quay.io` and `registry.access.redhat.com` in workflows) moves the digest;
`tools/check_build_container_pinning.py` fails a bare tag on either registry.
Verify it before use with the pinned key,
`cosign verify --key config/redhat-hardened-images.pub --insecure-ignore-tlog`
(Red Hat release key 3; Red Hat does not log these signatures in Rekor). The
key stays out of `config/keys/`, which holds exactly the RPM keys
`tools/mock_config.py` lists.

[`recalculate-hummingbird-gaps.yml`](../../.github/workflows/recalculate-hummingbird-gaps.yml)
asks the Hummingbird RPM repository for its package names in
`hi/core-runtime:latest-builder`: dnf5 has `repoquery` built in, so nothing
is installed at runtime, and the names go to stdout so the image keeps its
non-root user (a bind-mounted output directory is not writable by UID 65532
under rootless podman). Its unpinned `fedora:rawhide` predecessor had to
`dnf install dnf-plugins-core` through `config/hummingbird.repo`, whose
`gpgkey` it never mounted, and queried a repository id (`tunaos-hummingbird`)
the file no longer defines; the job failed every run.

[`bootstrap-direct-sources.yml`](../../.github/workflows/bootstrap-direct-sources.yml)
carried the same three faults until #1272. It now runs in the factory build
root, pulled by the digest in `config/buildroot-image`, installs `rpm-build`
from Fedora before it adds the Hummingbird repo file, and mounts `config/` at
`/repos` so the file's `gpgkey` paths resolve. A dnf `--repo` in any workflow
must name a section `config/hummingbird.repo` defines;
`tests/test_workflow_repo_ids.py` fails the next rename that leaves one behind.

No RHHI image replaces the others, so do not swap them:

| Image | Why it stays |
| --- | --- |
| `ghcr.io/projectbluefin/utah-buildroot` (`fedora:44` mirror), also mock's bootstrap image and `bootstrap-direct-sources.yml`'s `rpmspec` | The build root is Fedora 44 paired with the Hummingbird repo, as Hummingbird pairs them in `images/variables.yml`; RHHI has no RPM build root, and a runtime image is not one. `rpmspec` over Fedora recipes needs `rpm-build` with Fedora's macros, which no RHHI image ships |
| `quay.io/packit/packit` | Packit and its SRPM toolchain; RHHI has no packit image |
| `quay.io/hummingbird-community/bootc-os` (gap report, runtime contract, publish fallback base) | The bootc base Utah consumes; community image, not in `/hi` |
| `fedora:rawhide` in `detect-rawhide-updates.yml`, `import-bluefin-rawhide.yml` | They query Fedora Rawhide's own repositories; RHHI images carry only Hummingbird's |
| cosign (canary, publish, `load-factory-repo`) | A checksum-pinned v2.4.1 release binary, not an image; RHHI's `cosign` is v3, whose signing defaults (bundle format) are a separate decision for the signature Utah verifies |

## The buildroot lock

[`config/buildroot-lock.json`](../../config/buildroot-lock.json) is the
declarative record of which image a buildroot is, pinned by digest. It carries
`fedora-44` because that is the only root the rebuild runs; entries nothing
consumes are decoration, so do not add one ahead of its caller.

`tools/buildroot_lock.py`:

- `image <name>` prints the locked reference, for inspecting the lock without
  parsing it.
- `snapshot <name> --output <path>` writes every package NEVRA in the image,
  the digest the run resolved (`image`), and the digest the lock expected
  (`locked_image`). `--packages-from <file>` reads `rpm -qa` output captured
  elsewhere instead of running `rpm` here. The lock is never used as the
  resolved image: with no `--image`, `--digest` or `BUILDROOT_DIGEST` the
  snapshot records `image: null` and warns, so an empty digest cannot quietly
  re-assert the lock's provenance. Those three are the *only* inputs — in
  particular `BUILDROOT_IMAGE` is not read: prepare sets it from the pin, and
  `tools/validate.py` forces the lock to equal the pin, so reading it would
  re-assert that pin through a second door.
- `--strict` turns a digest mismatch, and any divergence from a non-empty
  locked package list, into a failure.
- An inventory line that is not three tab-separated fields is dropped, but
  never silently: `parse_packages` warns on stderr naming the dropped lines,
  and `--strict` refuses the snapshot outright. A truncated or corrupted
  `rpm -qa` capture makes the snapshot under-report the root's contents, and a
  snapshot that under-reports cannot answer the question `--strict` asks — the
  packages it could not read might be the divergence.
- A lock entry with no `nevra` is reported as a malformed lock, not as a
  missing package. `load_lock` only checks that `packages` is a list (the
  per-entry requirement lives in `tools/validate.py`), so running this module
  standalone against a hand-edited lock can reach the comparison with an
  unusable entry; it names the defect instead of raising.

**The rebuild does not pass `--strict`, deliberately.** With the factory
mirror pin (`ghcr.io/projectbluefin/utah-buildroot`) prepare pulls the exact
digest or fails, so the resolved and locked digests agree. A legacy
`quay.io/fedora/fedora:44` pin pulls the moving tag and only warns when it
moved, because failing on it recreates the outage
[`repeated-mistakes.md`](repeated-mistakes.md) section 7 records — thirty-seven
jobs dead mid-run on a pin that was correct when the run started. The snapshot
follows prepare and records the drift; `--strict` is for an operator asking
whether a root is exactly what was locked.

**The digest is written twice** — in the lock and in
[`config/buildroot-image`](../../config/buildroot-image), the pin prepare
pulls — because the manifest needs the declarative record and the pin file
holds exactly one reference and nothing else. Two copies of one digest drift,
so:

- `tools/buildroot_pin.py set`, which the weekly `refresh-buildroot.yml` runs,
  moves both. It reads the lock first, so a lock it cannot parse fails the
  move instead of leaving the pin moved alone. A locked `packages` list is left
  as it was: it described the old root, and `snapshot --strict` should say so.
- `tools/validate.py` fails `just check` when any locked buildroot is not
  exactly the pinned reference, tag and digest, or when there is no pin.

Renovate does not track either copy. It used to move `quay.io/fedora/fedora:44`
in the workflow; the factory now mirrors that image itself, and a quay.io
digest pin rots (`tests/test_renovate_coverage.py`).

## What the snapshot describes

The snapshot is the pinned image's own package set: preflight runs `rpm -qa`
first, before it adds repositories or installs anything. That is the set the
recorded digest names, so the NEVRA list and the digest beside it make one
claim about one thing.

It is not the root any package was built in, and it does not pretend to be.
The hermetic lane resolves each package's root in mock from its real
BuildRequires and uploads it, NEVRA by NEVRA with its URL, as
`lock-s<N>-<package>` (`buildroot_lock.json`, with the image recorded as the
bootstrap by digest). The container lane installs `@buildsys-build` and the
BuildRequires on top of this image, and its post-builddep `rpm -qa` is what
the package cache key hashes. Read the snapshot as the shared base those roots
start from.

## The hermetic repository is checked against its lock

`mock-hermetic-repo` saves whatever each lock URL returns, and the offline
repository it builds is installed with `gpgcheck=0`. `tools/verify_hermetic_repo.py`
therefore holds the materialized repository to `buildroot_lock.json` before
the offline build: every locked RPM present, no other `*.rpm` anywhere in the
tree, the MD5 of each file's header and payload equal to the lock's `sigmd5`,
the NEVRA in that header equal to the entry, and the signing key ID equal to
the lock's `signature` when it records one. The MD5 is computed from the
bytes, never read from the file's own signature header. `hermetic_build.sh`
runs it inside `fetch_remote`, so a mismatch is cleaned up and refetched like
a dropped connection, and again on the whole repository after the `file://`
half is copied in. Do not move it out of the retried fetch, and do not key it
by URL: a mirror or a redirect has to pass the same check.

Retries retain verified RPMs and rebuild the derived repository metadata and
bootstrap image. Mock accepts an existing output repository, but its image
sync refuses to overwrite an existing bootstrap image directory.

A step that repairs the repository before the check runs must never raise.
`unwrap_gzip_rpms` undoes a `Content-Encoding: gzip` that an edge kept, and
a gzip stream whose deflate data is corrupt raises `zlib.error` -- neither
`OSError` nor `EOFError`. Uncaught, it ended the fetch before
`verify_hermetic_repo.py` ran, so the file that could not be decoded was never
removed and every retry fetched the same corrupt RPM again (#1323). A file
such a step cannot decode is left exactly as it is: the verifier rejects it,
the retry drops it, and the next attempt brings a good copy. Catch the
decoder's own errors there, and let the verifier judge the bytes.

When changing fetch retries, preserve the regression tests for three boundaries:
only lock resolution and network fetch are retried; Fedora retries use Fedora's
redirector, not a private mirror list; and whole-lock verification runs after
copying local RPMs but before publishing repository metadata for the offline
build. Update assertions for changed retry mechanics without dropping those
boundaries.

The check proves the build used the root the lock phase resolved. The lock
phase is what proves that root genuine: it installs every RPM with dnf, and
the `fedora`, `updates` and Hummingbird repositories verify package
signatures against keys pinned in the repository (next section). mock
records `signature` from `%{SIGPGP}`, which current Fedora and Hummingbird
RPMs (header-only `RSAHEADER` signatures) leave empty, so the key ID check
rarely has anything to compare; the SIGMD5 check ties the offline repository
to the RPMs the lock phase verified.

## Package signatures are checked against pinned keys

`config/keys/` pins the public keys, each with its source, full fingerprint
and how it was cross-checked in the file's preamble;
`tools/mock_config.py` `KEYS` records the fingerprints, and
`tests/test_package_keys.py` parses each file and fails if it is not the key
named there.

- Fedora 44: `RPM-GPG-KEY-fedora-44-primary`, fingerprint
  `36F612DCF27F7D1A48A835E4DBFCF71C6D9F90A6`.
- Hummingbird: Red Hat release key 2 (v4 RSA,
  `567E347AD0044ADE55BA8A5F199E2F91FD431D51`) and release key 4 (v6
  ML-DSA-87+Ed448,
  `FCD355B305707A62DA143AB6E422397E50FE8467A2A95343D246D6276AFEDF8F`).
  Every Hummingbird RPM carries a header signature from each, and dnf5 fails
  the transaction ("Import of the key didn't help, wrong key?") unless it
  trusts both, so `gpgkey` names both files. Hummingbird's own
  `yum-repos/hummingbird.repo` sets `gpgcheck=0` for its lockfile tooling;
  that is not a sign its RPMs are unsigned.

Where the keys are read from:

- mock: dnf runs in the bootstrap chroot, which sees no host path except
  repository baseurls. mock copies `/etc/pki/mock/RPM-GPG-KEY-*` into each
  chroot, so `hermetic_build.sh` (`install_tools`) and the mock lane in
  `build-stage.yml` install `config/keys/` there, and the rendered config
  names `file:///etc/pki/mock/...`. A `gpgkey` under `/repos` fails with
  "cannot open file".
- Container lane: `config/hummingbird.repo` names
  `file:///repos/keys/...`, the `config/` mount every installing job uses.
  Fedora comes from the build-root image's own repository files
  (`gpgcheck=1`, the image's `fedora-gpg-keys`, byte-identical to the pinned
  Fedora key).
- `stages` and `factory` stay `gpgcheck=0`: their RPMs are this factory's
  own output, nothing signs them with an RPM key, and the factory image that
  carries the published repository is cosign-signed.

When Fedora branches or Hummingbird rotates a key: fetch the new key from
the official source, cross-check its fingerprint against a second source,
add it to `config/keys/` with that record and to `KEYS`, and prove it with a
real `dnf install` from each repository. `rpmkeys --checksig -v` against a
temporary `--dbpath` names every signature an RPM carries.

## The snapshot runs on the runner

`rpm -qa` runs inside the build root; the JSON is assembled outside it. The
root is a Fedora container that carries no interpreter this factory may assume,
and installing one so the root can inventory itself would change the set being
inventoried. Extend `parse_packages`, not the container.

## Recipe provenance

Every recipe in `packages/<name>/` carries `.hummingbird-upstream.json`, and
`tools/validate.py` rejects the tree without it:

- The `package` field must match the recipe directory name (`packages/<name>`),
  ensuring any remote or identity derivation bound to the package name cannot
  be bypassed by a mislabeled provenance file.
- **`branch: rawhide`** — the Fedora dist-git snapshot, pinned by full
  40-character `commit` and `tree` SHAs. An abbreviated SHA is not a pin: it
  is ambiguous and it is not what `git` resolved at import.
- **`branch: upstream`** — imported from the project's own release repository,
  so it carries a non-empty `remote` and no dist-git `commit`/`tree`. Its
  source lock lives in `config/upstream-sources.json` instead.
- **`branch: master`** — a codec recipe imported from RPM Fusion or
  negativo17, whose packaging repositories use `master` rather than Fedora's
  `rawhide`. Its `remote` must be exactly
  `https://github.com/rpmfusion/<name>.git` or
  `https://github.com/negativo17/<name>.git`, and like `rawhide` it is pinned
  by full 40-character `commit` and `tree` SHAs.

Do not hand-edit these files. Re-import; editing provenance makes a recipe
claim an origin it does not have.

## The source lock is kept in name order

`config/upstream-sources.json` lists `packages` sorted by `name` in
code-point order — Python's `sorted`, `LC_ALL=C sort`, jq's `sort_by(.name)` —
so it is case-sensitive: `ModemManager` sorts before `acl`, `libICE` before
`libacl`. When imports appended at the tail, every open import pull request
edited the same last lines, and each merge to `main` re-conflicted the rest. In
name order an import edits only the lines between its alphabetical neighbours.

- Every writer keeps the order. `merge_candidates` in
  `tools/bootstrap_upstream_sources.py` (and so `tools/import_proposal.py`)
  inserts each candidate at its sorted position; `tools/upstream_bump.py` and
  `bump_gate.py trim` replace entries in place.
- `tools/validate.py` (`just check`, CI) fails on an unsorted lock and names
  the first misordered pair. `just sort-source-locks`
  (`python3 tools/source_lock_order.py`) repairs it, and
  `just regenerate-inventory` runs it first. Sorting moves whole entry objects
  and never edits a field, so it cannot touch a `sha512`, URL or fallback.
- A hand-written lock entry goes at its sorted position, not the end. If a
  rebase conflicts in the lock, keep every entry from both sides, then run
  `just sort-source-locks` rather than ordering them by hand.

## Updating URLs after a GitHub repository transfer

When an old repository URL redirects to a new owner, compare the numeric
repository IDs returned by `gh api repos/OWNER/REPO` for both paths. Matching
IDs confirm the same repository moved. Download the pinned archive from the
current address and compare its SHA-512 with the committed lock. If it
matches, update the lock `url`, keeping the version, filename, and digest.

For Fedora-imported recipes, leave the spec as Fedora shipped it. The source
pipeline fetches from the lock, and local spec edits make the recipe ineligible
for automated Rawhide re-imports (rule 4 in
[Rawhide recipe re-imports](rawhide-recipe-reimports.md#the-safety-rules-classify-all-must-hold)).
Dash to Dock's move from `micheleg/dash-to-dock` to `ubuntu/dash-to-dock`
is one example.

## Moving a lookaside lock to an upstream release

A `feed` discovers versions; it does not change the payload fetched from `url`.
For GNOME releases, an existing `https://download.gnome.org/sources/` feed can
also name the exact locked archive. Download it and compare its SHA-512 with
the committed lock before promoting it to `url`. Keep the version, filename,
and digest unchanged when the bytes match, retain the former lookaside URL in
`fallback_urls`, and remove the package from
[`config/fedora-primary-sources.txt`](../../config/fedora-primary-sources.txt)
in the same change. The validator rejects stale ratchet entries.

Use the archive's upstream name and version spelling, not the recipe name or
RPM version: `gcr3` downloads `gcr`, `rest` downloads `librest`, and an RPM
`~alpha` version can correspond to a `.alpha` archive. Do not generalize a
verified GNOME release URL into a blanket promotion of all feeds: forge tag
archives can differ from Fedora's pinned bytes. Bytes that do not match the
lock are never accepted; a fallback is used only when it serves the locked ones.

The generator guidance above applies when upstream source can be transformed
into the locked bytes. For Fedora-maintained metadata and build macros with no
first-party upstream source, use the separate dist-git exception below.

For these exceptions, use Fedora dist-git's raw
file URL pinned to the full commit
(`https://src.fedoraproject.org/rpms/<package>/raw/<commit>/f/<path>`), and
verify that the fetched bytes match the existing SHA-512. Keep the package on
`config/fedora-primary-sources.txt`: a digest proves the bytes, not that they
came from an independent upstream. State the Fedora-only reason for each
exception in the pull request; remove it from the ratchet only when a real
upstream release can serve those same locked bytes.

For a bulk migration, use direct archive feeds and the recipe's `Source0`
as candidate locators, not as proof. A release-monitoring project page is
metadata, not a source archive. Expand recipe macros explicitly and strip
RPM's `#/local-filename` suffix from the download URL while preserving the
lock's `filename`. Project names can differ from recipe names, as with
`gstreamer1-plugins-base` and the upstream `gst-plugins-base` archive.
For PyPI packages, resolve the version's source distribution from
`https://pypi.org/pypi/<project>/<version>/json` and verify the returned
`files.pythonhosted.org` URL against the locked SHA-512 before promoting it.
SourceForge's version-specific project path can be used over HTTPS even when
the recipe names an HTTP download: for example, `xmlrpc-c` 1.60.04 uses the
`Xmlrpc-c Super Stable/1.60.04` release directory. Verify the downloaded
bytes, not just the project and version in the URL.

Stream each candidate primary directly through SHA-512 without using the
pipeline's fallback path. Promote only exact matches to the existing lock;
leave mismatches and unavailable archives on the ratchet for separate
investigation. A successful HTTP response can even be an HTML error page,
so transport success alone is insufficient. Compare the old and new lock
objects after editing: only `url` and `fallback_urls` should change in a
transport-only migration. Preserve all existing fallbacks as well as the
former primary, and remove exactly the promoted names from the ratchet.

The fixed native Canary set has an additional lookaside-primary contract in
`tests/test_canary.py`: libical, vulkan-headers, vulkan-loader, and the
python-typing-inspection perturbation package. Treat their source migration
as a separate change that also reconciles the Canary's availability contract
and verifies it on the native runner; do not weaken that test during a bulk
transport-only migration. Also check candidate hosts against the validator's
Fedora-host policy before editing: a project's own repository on
`forge.fedoraproject.org` still counts as Fedora infrastructure.

### A URL-only move still rebuilds the package

`factory_state.input_digest` hashes the whole lock entry, so promoting `url`
marks the package changed even though the bytes are identical, and
`rebuild_plan.cacheable()` excludes changed packages, so it compiles for real
instead of hitting `package_cache_key.py`'s cache (whose key does not include
the lock). Its direct BuildRequires dependents are dragged in too, but those
stay cacheable. Batch such moves into one pull request so they cost one
rebuild.

### Where the remaining lookaside locks come from

`words` was re-pointed off the ratchet to
`https://web.archive.org/web/20060527013227/http://www.dcs.shef.ac.uk/research/ilash/Moby/mwords.tar.Z`
— the recipe's own `Source0`, the only surviving copy of the Moby dictionary
after the Sheffield host was retired — whose bytes hash exactly to the locked
SHA-512, so the digest is unchanged and the Fedora lookaside now lives in
`fallback_urls`. Several others were checked against the locked SHA-512
(2026-11) but stayed on the ratchet:

- A release asset can be re-uploaded after the release. enchant 2.8.19's
  GitHub asset was replaced six days after publication and no longer matches
  the bytes Fedora fetched, so a recipe's `Source0` is not proof.
- A release with no asset can still have a matching tag archive:
  printer-driver-ptouch 1.7.1 has no asset, but `archive/v1.7.1` matches.
  The reverse also happens: protobuf's `protobuf-all-3.19.6.tar.gz` asset
  differs, while the tag archive Fedora names matches.
- Codeberg/Forgejo tag archives (`noopenh264`, `libuser`) and some old GitHub
  ones (`srt`, `lsof`) do not reproduce Fedora's bytes. srt's existing GitHub
  fallback therefore fails the lock and is not a usable fallback.
- `libmpeg2.sourceforge.io/files/` and `liba52.sourceforge.io/files/` return
  404, even from the project's own download page, and `pagure.io` itself is
  gone like `releases.pagure.org` (usermode, volume_key, livesys-scripts).
- `kde-settings` matches on `forge.fedoraproject.org`, and `fdk-aac-free`
  matches on `wtaymans.fedorapeople.org`. Both are Fedora infrastructure, so
  they stay on the ratchet until an owner decides otherwise.
- `foo2zjs` — its `foo2zjs.zharving.ca` mirror no longer resolves, so the
  archive is unreachable.
- `foomatic-db` — the `openprinting.org/download/foomatic/` snapshot path 404s
  and the freedesktop mirror carries no matching snapshot.
- `mozc` — the locked `2.29.5111.102` is not a GitHub tag (only newer 2.29.x
  exist), and the release list is empty.
- `spandsp` — the locked `0.0.6-clean.tar.gz` is not published by
  `jart/spandsp` or `freeswitch/spandsp`, both of which only carry v3.x.
- `xevd` and `xeve` — the locked `-free` tarballs are generated from
  `github.com/mpeg5/{xevd,xeve}` archives (the recipe's gen script strips
  `src_main` and repacks), so no single download serves the locked bytes; they
  need a generator, not a URL re-point.
- `kde-filesystem` and `kf5` lock single files (`teamnames`, `macros.kf5`)
  that exist only in Fedora dist-git, with no upstream release. Both are
  already pinned to a fixed dist-git commit (`raw/<commit>/f/...`), not
  `raw/rawhide`, so the bytes cannot move under the lock; they stay.
- `redhat-menus` is maintained inside Fedora: its spec's `Source0` is a bare
  `%{name}-%{version}.tar.gz` and its `URL` is `www.redhat.com`, so the
  lookaside is the only publisher.
- `samba` — `download.samba.org/pub/samba/rc/` serves only
  `samba-4.25.0rc1.tar.gz` (plus a `.tar.asc` signature over the
  uncompressed tar); the locked `.tar.xz` is Fedora's recompression, so
  re-pointing changes `filename` and digest and is a version bump, not a
  transport-only move. samba.org has also served a GitHub runner bytes that
  did not match the lock (see `canary.yml`).
- `vulkan-headers` and `vulkan-loader` match Khronos's generated
  `archive/vulkan-sdk-<version>` tag archives (verified 2026-11), but they
  are Canary members, which `tests/test_canary.py` keeps on the lookaside, and
  a generated tag archive can change bytes, so it is not a safe Canary
  primary; they stay.
- `libical` (the third Canary member) and `python-typing-inspection` (the
  recipe Canary's pass3 perturbs, `tools/canary.py` `PERTURBED`) are pinned
  to the lookaside by the same test. Their upstream copies do match the
  locked SHA-512 (2026-11): libical's GitHub release asset
  `releases/download/v3.0.20/libical-3.0.20.tar.gz` and the PyPI sdist
  `typing_inspection-0.4.4.tar.gz`. They stay until an owner moves the
  Canary off the lookaside; until then the Canary set is the floor of the
  ratchet, not unfinished migration work.

### Fork Canary approval is not a source-integrity failure

A source-lock migration can require Canary even when its native package set
is unchanged. If the fork's `Canary / Decide` step reports no maintainer-run
proof and the build passes are skipped, no package build failed. Do not alter
the locks, narrow Canary's relevance rules, or push an empty commit to bypass
this gate.

After reviewing the final head, a maintainer runs
[`Canary for a fork pull request`](../../.github/workflows/canary-fork-pr.yml)
on `main`, supplying the PR number and its full 40-character `head_sha`.
The workflow copies that exact commit to `canary/pr-<N>`, dispatches Canary,
and refreshes the fork's required check after a successful proof. Every new
push, including a merge from `main`, invalidates the previous head's proof.
If the agent lacks upstream write permission or workflow dispatch is blocked,
report the approval blocker and final head to a maintainer; local validation
and rerunning the fork check alone cannot supply that proof.

## Dead upstream hosts: releases.pagure.org

`releases.pagure.org` stopped serving release tarballs around 2026-10-13
(every path returns 404), and `source-pipeline.yml` failed every run from
then on because `libosinfo` locked a pagure primary with no `fallback_urls`.
The libosinfo projects (`libosinfo`, `osinfo-db-tools`, `osinfo-db`) now
publish release assets on GitLab:
`https://gitlab.com/libosinfo/<project>/-/releases/v<version>/downloads/<file>`
(list them with `GET /api/v4/projects/libosinfo%2F<project>/releases/v<version>`).
Those assets are byte-identical to the old pagure tarballs, so the locked
SHA-512 did not change; the `/-/archive/` tag tarballs are generated and are
not the same bytes. `volume_key` also used pagure, but its lock already has the
Fedora lookaside as primary (ratchet-listed), so it was unaffected.

When a primary host dies:

- Find the project's new release-asset URL, download it, and compare the
  SHA-512 with the committed lock. Keep the digest; never relock to new bytes
  to get green.
- Give direct-download locks a working backup in `fallback_urls`. Fetch the
  Fedora lookaside URL
  (`https://src.fedoraproject.org/repo/pkgs/rpms/<pkg>/<file>/sha512/<sha512>/<file>`)
  when Fedora carries the exact archive. If Fedora lacks it or the file differs,
  use an independent upstream release mirror. Download the candidate archive
  and compare its SHA-512 with the committed lock before adding the URL.
  `www.x.org` and `xorg.freedesktop.org` are not independent: the
  `www.x.org/releases/` and `www.x.org/pub/` archive URLs redirect to
  `xorg.freedesktop.org`, so neither name can back up the other. Check the
  final host with `curl -fsSL -o /dev/null -w '%{url_effective}' URL`. For
  X.Org archives Fedora does not carry, use
  `https://ftp.netbsd.org/pub/pkgsrc/distfiles/<filename>`. The archives for
  libSM 1.2.6 and libXdamage 1.1.7 (#1676), and libXfixes 6.0.2, libxkbfile
  1.2.0 and font-util 1.4.2 (#1678), matched their locked SHA-512 there.
- For an archive on `ftp.gnu.org`, list `https://mirrors.kernel.org/gnu/<path>`
  after the Fedora copy. A bump drops a Fedora URL whose new file is not
  uploaded yet, but carries the mirror forward with its version swapped. Do not
  use `ftpmirror.gnu.org`: it redirects to a rotating pool. One runner that
  could not reach `ftp.gnu.org` failed the `bc` build on 2026-12-30 because the
  lock had no backup. A `signature_url` has no backup field, so `gnu-env` still
  needs `ftp.gnu.org` for its signature.
- A git.kernel.org snapshot URL can answer HTTP 403 to a CI runner for every
  package on that host at once, so a lock whose primary is such a URL needs a
  backup on another host.
- If `all source URLs failed:` lists only the primary or includes a dead
  backup, look for a verified fallback before retrying. In October 2026,
  brief timeouts and 503s caused eight scheduled source-check failures for
  locks without backups (#805). For a backup-only repair, keep the primary
  URL, version, filename and digest unchanged. A SHA-512 mismatch is
  recorded and the next URL is tried; see "A mismatch uses a backup and
  raises an issue" below.
- Leave the recipe's `Source:` line alone: the spec is Fedora's, and the build
  stages sources from the lock, not from the spec URL.

### An expired certificate is a dead host with a fatal first URL

`bitmath.org`'s Let's Encrypt certificate expired on 2026-11-24, so the daily
bump's re-verify rejected `mtdev` and no bump PR opened. The primary failed
with `SSL: CERTIFICATE_VERIFY_FAILED`, and the only fallback was a Fedora
lookaside path for a file Fedora never uploaded — `rpms/mtdev` packages
1.1.6 — so it answered 404. A certificate failure stays fatal for the URL it
happens on: those bytes are never trusted. It is not fatal for the lock. The
next configured URL is fetched over verified TLS and still has to match the
pinned SHA-512, so a lock whose fallback serves those bytes is accepted
while the primary's certificate is still expired.

Check every backup even when an earlier mirror works. A single 404 makes
the source check reject the package if all other sites time out. For
`libSM` 1.2.6 and `libXdamage` 1.1.7, Fedora returned 404 for both archives
([#1697](https://github.com/projectbluefin/utah-packages/issues/1697)).
Removing those addresses keeps NetBSD as the backup. Future bumps update
the NetBSD paths and only probe Fedora when the lock already lists it.

Two things that fix needs:

- A fallback has to be a URL that serves the pinned bytes today. The Fedora
  lookaside holds only what Fedora packaged, so a version Fedora never built
  has no lookaside object: the lookaside is not the fallback that always
  works. `mtdev` 1.1.7 lives on the BLFS conglomerate mirror at
  `ftp.osuosl.org`, whose bytes hash to the locked
  `e6174a38cf67a7f12a3b91e4e27bf74a18d6b40a956950ebb748b0ff87092333daa07e647b26038a5a533f8c48e845d649848e6ba99ea009ab87fd96ed188152`.
  Download the mirror's file and hash it before locking it in: the primary
  stays on the project's own host, and the mirror is only there so the bytes
  stay reachable.
- When a version or digest changes, a bump keeps a new Fedora lookaside
  candidate only if its downloaded SHA-512 matches the lock. Any other mirror
  only has its version swapped. The swapped path has to exist for the next
  release as well, and a mirror that carries one version of a tarball does not
  carry the next.

## A source with no release archive: pin the tag's commit

Some projects tag source revisions without publishing release files.
`distribution-gpg-keys` is one example: its Fedora archive is made by the
packaging repository, not published as an upstream release. Use the
`GIT_ARCHIVE_SOURCES` resolver in
[`tools/generated_sources_vendored.py`](../../tools/generated_sources_vendored.py): record the
upstream remote, tag pattern, compression, and full commit resolved by that
tag. The generator fetches the tag, fails if it no longer resolves to the
pinned commit, then archives that immutable commit with a stable prefix and
compression. Pin the resulting SHA-512 in both the source lock and the recipe's
`sources` file.

## A source with no release and a huge archive: pick files, pin each

A recipe can only take one primary source from the lock; a second `sources`
line is fetched from a dist-git lookaside — Fedora's by default, or
`pkgs.rpmfusion.org` when the lock entry sets `lookaside: rpmfusion-free` — so
a Utah-only recipe cannot use one.
The same holds for a version past Fedora's: a second `sources` line named
after the version (jpegxl's `third_party-<version>.tar.gz` and
`testdata-<version>.tar.gz`, cut by hand from git submodules) exists in the
lookaside only for versions Fedora built. Fold such tarballs into a
generated primary instead: the `jpegxl` generator fills the release
archive's empty submodule directories from the GitHub archives of the
commits the tag's gitlinks pin (`gh api
repos/<o>/<r>/contents/<path>?ref=<tag>` gives the commit), each archive
SHA-512-pinned, applies the hand script's deletions (`skcms/profiles`), and
the spec drops the extra Sources and the second `%setup`. The commits are
pinned by hand per version; re-read the tag's gitlinks on every bump, since
the generator cannot see them. 0.12.0 also builds with
`-DJPEGXL_ENABLE_DEVTOOLS=OFF`, as Dakota does: its `djxl_fuzzer_corpus`
fails to link against `libjxl_extras-internal`'s OpenEXR decoder. 0.12.0's
`doc/` is its own CMake project, so the Doxygen HTML lands in
`%{_vpath_builddir}/doc/html`, not `%{_vpath_builddir}/html`.

A Utah-only Go recipe whose upstream publishes its `go mod vendor` tree as a
release asset, the layout Fedora's go-vendor-tools recipes take as Source1
(gum, glow), folds it the same way: the `bluefin-cli` generator pins the tag
archive and `bluefin-cli-<version>-vendor.tar.gz` by SHA-512 per version
(`BLUEFIN_CLI_INPUT_SHA512`), unpacks `vendor/` into the tag tree and repacks
it, refusing a tag that already vendors or a vendor archive with anything
outside `vendor/`. The spec keeps go-vendor-tools' license check with
`go-vendor-tools.toml` as Source1. A bump adds both digests to the table
before relocking, since the upstream bump tool cannot fetch them.

When the upstream has no release and its commit archive is far larger than
what the recipe needs, add a `tools/generated_sources.py` generator that
fetches only the needed files at a pinned commit, checks a SHA-512 per file,
and packs them deterministically (sorted, owner-less, fixed mtime, single xz
stream). `bluefin-artwork-logos` does this for three files of
`projectbluefin/artwork`, whose archive carries every wallpaper. Take the
commit from the spec's `%global commit`, so moving the pin is one spec edit
plus a new digest table entry, and include the upstream `LICENSE` so the
package can ship it.

When the recipe builds one subtree of a release that is published only as a
whole (Fedora's hyperv-daemons takes the kernel's `tools/hv` as a hand-cut
lookaside snapshot), pin the whole release's SHA-512 and cut the subtree in
the generator. `hyperv-daemons` reads the 160 MB stable kernel `.tar.xz`
once (about 15 s), keeps `tools/hv` plus the `tools/build` and
`tools/scripts` makefiles its Makefile includes (the file list of Fedora's
snapshot, which still builds at v7.3.1), and fails if any of them is
missing. kernel.org signs only `sha256sums.asc`: check the archive against
its line there before pinning the SHA-512. Moving to a newer kernel is the
spec `Version:` plus a `HYPERV_KERNEL_INPUT_SHA512` entry.

Every new generator ships with generate-step tests in
`tests/test_generated_sources_generate.py`, not only transform tests: an
unpinned version fails before any download, a download whose SHA-512 does not
match fails with nothing written, and the pinned input produces the named
target. A generator that fetches one pinned archive subclasses
`SinglePinGenerateCases` there and supplies the URL, pin table, target name and
a synthetic archive. The transform tests alone leave the pin check unexecuted,
so a refactor that drops it would still pass CI.

Rust vendor generators must read the release root's exact lock path, not
the first archive member ending in `Cargo.lock`. For `prefixdevname`, both
dependency downloads and repacking use `prefixdevname-<version>/Cargo.lock`;
an example or nested workspace lock must not select a different crate set.

A Rust recipe Fedora vendors nowhere needs no Rust toolchain to vendor:
`_cargo_vendored_generate` reproduces `cargo vendor --versioned-dirs` from the
Cargo.lock in pure Python, checking each `.crate` against its lock checksum,
so it runs anywhere `generated_sources.py` does. gst-thumbnailers (#527) is
the second user after prefixdevname; its input is a GNOME `.tar.xz`, so the
shared transform opens the release with `r:*`. Vendor the lock as released.
A Fedora patch that moves a crate version (gst-thumbnailers' 0003 bumped
libglycin-rebind for Rawhide's crate RPMs) would need a new lock, and only
cargo can resolve one; drop such a patch when the released version still
works against the factory's libraries, and say so in a `# Utah:` comment.
A patch that only removes dependencies (0002 drops criterion) is fine: cargo
prunes the lock offline. To move the version, add the new release's SHA-512
to the recipe's `*_INPUT_SHA512` table, bump the spec, regenerate, and pin the
new digest in both `sources` and the lock.

When the recipe's own patches move crate versions, the released lock is the
wrong crate set. gstreamer-plugins-rs (#1040) carries freedesktop-sdk's patch
that moves gtk-rs from git branches to crates.io, so its generator applies
every spec `Patch:` to Cargo.lock (`git apply --include=Cargo.lock` in a
scratch repository) and vendors what that lock pins; the archived tree stays
as released and `%prep` applies the same patches. Name patch files literally:
the generator reads them from the package directory and refuses a macro. A
workspace member whose dependency comes from git (gst-plugins-rs' ffv1 and
flavors) cannot be vendored, and cargo resolves every member even when it
builds one, so cut the workspace to what the recipe builds: drop the members
from `Cargo.toml`, run `cargo metadata` once so cargo prunes Cargo.lock
without moving any version, and carry the result as a patch. For
gst-plugins-rs that cut 1116 crates to 485. A version bump redoes both: pin
the new tag's commit in `GSTREAMER_PLUGINS_RS_COMMITS`, rebase the patches,
regenerate, and pin the digest in `sources` and the lock. The project
publishes no release file, so the input is `git archive` of the pinned
commit, sharing `_git_tag_tar` with `GIT_ARCHIVE_SOURCES`.

## A source published only inside a container image: copy it out by digest

Some artifacts exist only as a file inside an upstream OCI image. Universal
Blue's prebuilt Homebrew prefix (`homebrew.tar.zst`, which Dakota's
`bluefin/brew-tarball.bst` stages) is built by `install.sh` in the
`ghcr.io/ublue-os/brew` image and published nowhere else; its builder clones
Homebrew and downloads portable Ruby, so it cannot be regenerated. The
`brew-tarball` generator pins the per-architecture manifest digest Dakota
pins, keyed by the Homebrew version inside (`git describe` of the archive's
Homebrew checkout), fetches an anonymous pull token from `ghcr.io/token`,
checks the manifest and each layer blob against their digests, and copies the
member out of the topmost layer that carries it, byte for byte. Do not pin a
tag (`latest` moves weekly) and do not repack the member. To move it, read the
new per-arch digest from Dakota's element, add it to
`BREW_TARBALL_MANIFESTS` under the new Homebrew version, and relock.

## A hand-repacked zstd source: generate xz, rename the Source

When Fedora's repack script writes `.tar.zst` (7zip's
`strip-rar-support.sh` removes the unRAR-restricted files), the generator
cannot reproduce it: `tools/generated_sources.py` uses only the standard
library, which writes no zstd before Python 3.14. Generate the same tree as a
deterministic `.tar.xz`, change only the extension on the recipe's `Source:`
line with a `# Utah:` comment, and pin the xz digest in `sources` and the lock.
This is the one case where the `Source:` line moves: the build stages the
lock's `filename`, so the two must agree. Before pinning, unpack Fedora's
lookaside archive and `diff -r` it against the generated tree; for 7zip 26.04
and 26.05 they are identical. A security-only point release moves this way
too: the recipe's input pin table and the spec version are the only edits
the generator needs, and the upstream bump feed leaves generated sources
alone by design, so watch these upstreams by hand.

## Source verification reporting

`tools/source_pipeline.py` records how each accepted source was verified:

| `verification` | `checksum_only` | Meaning |
| --- | --- | --- |
| `signature` | `false` | Upstream supplied a signature and it verified |
| `sha256-manifest` | `true` | Upstream published checksums, not a signature |
| `sha512` | `true` | Only the locked SHA-512 stands behind the bytes |

A checksum is not a signature. `tools/factory_manifest.py` counts each kind and
names the packages in the checksum-only classes under `source_verification`, so
the exceptions are a list to shorten rather than a property to grep for.

### Unavailable is not accepted

A report's `result` is `accepted`, `rejected`, or `unavailable`. `unavailable`
means the primary source's host never answered: every URL in the lock
(including `fallback_urls`) failed with a DNS, connect, timeout, reset or
408/429/5xx error, or a generator exited `EXIT_UPSTREAM_UNREACHABLE` (75)
because its git fetch or pinned-input download hit the same kind of outage
(utah-packages#875). Nothing was verified for that package, and nothing was
staged.

A reply cut off part-way is the same outage (`http.client.IncompleteRead`).
It is not an `OSError`, so it escaped every handler, and with a `Content-Length`
the short body was hashed as the archive and reported as a `SHA-512 mismatch`,
which reads like a re-rolled tarball. `fetch` in `tools/source_pipeline.py`
now raises `IncompleteRead` when the body is shorter than an integer
`Content-Length` and no `Content-Encoding` applies, and `is_transport_failure`
classifies it with the other transport failures, so it is retried and the next
configured URL is tried; every URL cut off leaves the package `unavailable`,
not `rejected`. The generators' `_fetch` and `_registry_fetch` map it to
`EXIT_UPSTREAM_UNREACHABLE` too. Integrity is unchanged: a complete download
is still hashed, and bytes that do not match the lock are never accepted
(utah-packages#1360).

A download that never finishes is an outage too. `urlopen(timeout=60)` only
limits silence, so a server that trickles bytes can hold one package for as long
as it likes; one package took 50 minutes and the full check was stopped with
over 100 packages unchecked. `fetch` gives each URL `FETCH_BUDGET_SECONDS` for
its body, attempts included, does not retry it after that, and moves on to the
next URL. A healthy source that needs longer from every URL is `unavailable`
too, and fails a build: add a faster verified mirror to `fallback_urls` (#1704).

In a full-inventory run an unavailable package does not fail the run, so one
dead host cannot stop the rest of the audit. The run is still incomplete: the
pipeline writes `unavailable.json` beside the per-package reports (an empty
list means every source was checked), prints an `audit incomplete` line and,
on Actions, lists the packages in the job summary. Re-run once the host is
back, or add a verified mirror to `fallback_urls`. A named-package run (a
build) fails on `unavailable`, because the build cannot proceed without the
source.

Everything else stays `rejected` and fails the run: a digest mismatch on every
configured URL (see "A mismatch uses a backup"), a moved
tag, a pinned input archive mismatch, a 404/410, a certificate failure, an
unknown generator or git error, and an unfetchable signature, SHA-256
manifest or bundled source. An anti-bot HTML page served for an archive URL
(`ChallengePage`, #889) is not an outage either: the host answered, so the
next configured URL is tried, and if none serves the file the package is
`rejected`; add a verified mirror to `fallback_urls`. A body whose leading
bytes do not match the URL's archive extension (`ARCHIVE_MAGIC` in
`tools/source_pipeline.py`: `.tar.xz`, `.tar.gz`, `.tar.bz2` and so on) is
treated as the same `ChallengePage` case, not as a digest mismatch, unless
the body already hashes to its pinned SHA-512: then it is the pinned file,
whatever its name says (vvdec's lookaside `bitstreams.tar.xz` is a bzip2
tarball, made with `tar -cvjf`).

A certificate failure is fatal for the URL, never trusted: the next configured
URL is fetched over verified TLS and must still match the pinned SHA-512, and
only when none serves the file is the package `rejected`. A primary that
redirects to a rotating mirror pool, such as `mirrors.ctan.org`, therefore
needs one or more fixed mirrors in `fallback_urls`, each checked against the
pinned digest before it is added: one pool mirror with a bad certificate
rejected `tex-gyre-fonts` and stopped the daily bump (#1280).

GitLab builds `/-/archive/` files on request, so a GitLab host can change the
bytes of many locks at once without any tag moving. On 2026-12-22
gitlab.freedesktop.org began to send gzip data under `.tar.bz2` names and
re-packed `.tar.gz` files, and on 2026-12-24 it served `libfprint` v1.94.100
with a `<name>-<commit>-<commit>/` top-level directory instead of
`libfprint-v1.94.100/` (#1621). The set of affected packages changed within the
hour, and plymouth and libinput went back to the locked bytes. Do not re-pin
during such an episode: the new digest breaks when the host settles, and a
renamed top-level directory also breaks `%autosetup -n`. Compare the contents
inside the unpacked top-level directory (not the extraction parent directory)
with the tag to rule out a changed source, then give the lock a mirror that
serves the locked bytes. When Fedora's lookaside never had the file, try
`https://distfiles.gentoo.org/distfiles/<xx>/<file>`, where `<xx>` is the first
two hex digits of the BLAKE2b-512 of the file name (the daily bump recomputes
it). A Fedora lookaside URL built from a lock can be 404 because Fedora never
uploaded that exact file, so request it before adding it.

When no known mirror has the locked bytes, try to rebuild them from the tag.
For `waypipe` 0.11.3 (#1646), GitLab's original `.tar.gz` was `git archive
--prefix=<name>-<tag>/ <commit>` piped to `gzip -n -6`. If that gives the locked
SHA-512, the lock is proven to be the tag's own tree. Add the package to
`GIT_ARCHIVE_SOURCES` (`prefix` sets the directory, `gzip_level` the level) and
replace `url` and `fallback_urls` with a `generate` block; the digest, `sources`
and spec do not change. The cost: the daily bump does not follow a `generate`
entry, so a new version needs its commit pinned by hand.

You can identify a re-packed file from the digest in the issue, even after the
host settles: clone the project and hash
`git archive --format=tar --prefix=<dir>/ <tag> | gzip -n -6` for each
directory name GitLab uses (`<name>-<tag>`, `<name>-<tag>-<commit>`,
`<name>-<commit>`, `<name>-<commit>-<commit>`). An equal digest proves the
source is the tag's. `libglvnd` 1.7.0 is locked as `libglvnd-v1.7.0-<commit>/`
and was served as `libglvnd-v1.7.0/` (#1650). `git archive` of the tag's
commit under the locked directory, through `gzip -n -6`, gives the locked
SHA-512, so #1710 moved `libglvnd` to a `generate` block. `GIT_ARCHIVE_SOURCES`
takes `{commit}` in `prefix` and a separate `filename` for this case; the file
is still `libglvnd-1.7.0.tar.gz`.

The same repair works for bzip2. For virglrenderer 1.3.0 (#1743), GitLab
served `virglrenderer-virglrenderer-1.3.0/` while the locked archive used
`virglrenderer-1.3.0/`. Both archives matched the tag's files, modes and
link targets after removing that directory. Compressing `git archive` with
the locked prefix at bzip2 level 9 reproduced the original SHA-512. Use the
pinned tag generator so builds keep the archive layout the recipe expects.

`git.kernel.org` can answer `403 Forbidden` for `/snapshot/` files on a CI
runner while it serves the locked bytes elsewhere. On 2026-12-25 that rejected
every lock that used it without a backup (#1650). A 403 is not an outage, so
the package is `rejected`; the lock itself is good. Give every
`git.kernel.org` snapshot a verified backup, and do not change its digest.

When two recipes share an archive, check their source locks for matching
filenames and SHA-512 digests. Each lock needs its own `fallback_urls` entry.
For `pipewire-libs-extra` (#1610), the `pipewire` lock already pointed to a
Fedora lookaside copy. Download and hash that copy before reusing its URL in
the second lock.

Do not wait for each lock to fail in turn. When one host re-packs its archives,
list every `/-/archive/` lock on that host without `fallback_urls`, and add a
verified backup while the primary still serves the locked bytes. `bolt` 0.9.11
(#1666) got its Fedora copy that way. Files a project uploaded itself
(`/-/project/<id>/uploads/`, as `adcli` uses) are not generated on request, so
this re-packing does not affect them.

When no mirror has the generated archive, move the lock to the project's own
release file. `exempi` 2.6.6 (#1641) moved to `libopenraw.freedesktop.org`,
with MacPorts (`https://distfiles.macports.org/<port>/<file>`) as the backup.
Compare the two trees first: every file they share must be identical, and the
release may add only generated build files and omit only files the build does
not use. Keep the GitLab archive URL as `feed`, or the daily bump stops
seeing new versions. Do not bump such a package with `--package`: that relocks
the primary back onto the `feed` archive and drops `feed`. The top-level
directory can change too: on 2026-12-24 `xdg-utils` v1.2.1 unpacked to
`xdg-utils-<tag commit>/` with identical contents, so compare inside that
directory. Its backup works; leave it alone.

A `SHA-512 mismatch` with the same "got" on every run is not proof that
upstream re-rolled a tarball. Before re-pinning, verify the locked bytes
against the project's own signature or checksum and what other distributions
record. `v4l-utils` 1.32.0 was rejected that way twice before the
`ARCHIVE_MAGIC` check (#1016) existed; the locked `5bf24c28…` is the release
Gregor Jasny signed (`05D0169C26E41593418129DF199A64FADFB500FF`, signature in
Debian's `v4l-utils_1.32.0.orig.tar.xz.asc`) and the digest Gentoo, Alpine
and Arch pin, while linuxtv.org answers with an Anubis page, so the lookaside
fallback serves it. Leave such a lock alone (#1280).

A moved tag is the other half of that paragraph. When a GitHub `archive/`
lock starts mismatching with a stable "got", check whether upstream re-cut
the tag after the lock was written: clone the upstream repo, compare the
tarball's extracted tree with `git archive <tag>` from the fresh clone, and
look at the tag's tagger date against the lock's commit date. `wildmidi`
0.5.1 (#1425) was locked at 11:52 UTC on 2026-12-05 against a tag that still
pointed at the pre-release commit; upstream moved the tag to the release
commit at 13:22 UTC the same day, so the archive bytes changed under the
lock. When the tarball matches the current tag's tree and the content diff
is only the release itself (version strings, changelog), the new bytes are
a re-pin candidate. Prefer switching the lock to the upstream release asset
when one exists (its bytes do not depend on GitHub's archive generation; adjust
`Source0` and the `%autosetup` directory to match); otherwise change the lock's
`sha512` and the package's `sources` manifest together, in one commit. Put
the evidence in the pull request body and leave the merge to a human
(AGENTS.md, Escalate). When the tarball does *not*
match the current tag, or the diff carries unrelated changes, stop and
escalate — that is a substituted source, not a re-cut.

For libfprint v1.94.100 (#1729), GitLab had already returned to the locked
bytes by the time we checked. At commit `80a4b5ec612892c5c056c48dddaa561452cf37ec`,
`git archive` with `libfprint-<commit>-<commit>/` and `gzip -n -6` reproduced
the reported `e6d1306b…` digest. With `libfprint-v1.94.100/` it reproduced
the locked `c7a167b8…` digest. All 424 entries matched the Fedora backup
after stripping the first path component, including modes and link targets.
The generator uses the directory required by `%autosetup`. For the next
release, pin the new tag's commit in `GIT_ARCHIVE_SOURCES` and regenerate
the lock and recipe checksum by hand.

### A mismatch uses a backup and raises an issue

When a URL serves a complete file with another digest, `fetch_with_fallbacks`
tries the next URL, and accepts a file only if it has the locked SHA-512. So a
re-packed archive no longer stops a build that has a good backup, and changed
bytes still cannot enter one. The report keeps every such URL under
`mismatches`, with the expected and actual digest. The `report` job of
`source-pipeline.yml` lists them in one issue through `tools/source_alert.py`,
and closes it after a complete run without problems (utah-packages#1604). A
mismatch can be a tampered upstream, so do not close that issue by hand and do
not re-pin before comparing the unpacked files with the tag. A failed signature
or SHA-256 manifest check still rejects the package without another try.
In a named-package build run, failing to fetch the main source from any address
(including an unreachable host or a SHA-512 mismatch) also writes `infra-failure`
into the report directory so the bump gate does not hold the version (#1661);
failed signatures, upstream checksum manifests, and bundled extra sources stay
normal failures and do not write that marker.

### Backups are checked every week

A build tries `fallback_urls` only when the main address fails, so a dead backup
stays hidden until it is needed. `check-backups.yml` downloads every backup once a
week with `tools/check_backups.py` and tracks dead backups and unexpected
responses in one issue (utah-packages#1604). An outage, a 403 or a throttle
leaves the check incomplete and keeps an existing issue open. Replace a dead
address with one that serves the locked bytes and keep its recorded `sha512`.

The weekly report lists web pages and unexpected archive types by address under
*Unexpected responses*. A bot check and a missing-file page can both arrive
with HTTP 200. Either can open the tracking issue on its own. If a later run
cannot reach the address, it retains the earlier finding. The host outage limit
excludes unexpected responses, and any earlier dead finding stays on the issue
when the address returns a web page. A 404, a 410, or an archive with a different
digest still counts as dead.

## The scheduled verification run is never cancelled

`.github/workflows/source-pipeline.yml` runs every two hours over every lock;
build and source-bump workflows also verify the sources they use. The periodic
full-lock audit drops from 336 to 84 scheduled runs per week without changing
package selection, digest/signature checks, or rejected-source reporting.
Keep `cancel-in-progress: false` and the job's `timeout-minutes`: with
cancellation on, a slow-upstream day made each run outlast the old 30-minute
cron tick and be cancelled by the next, so for hours no run reported a mismatch
at all (#445). Set the timeout above the observed full-lock scan runtime with
headroom: the scheduled job uses 100 minutes because recent successful scans
took up to 51 minutes and the previous 60-minute ceiling silently cancelled
the slow tail (#1512). GitHub keeps only one pending run per group, so nothing
piles up.

## FIPS-mode OpenSSL refuses `hashlib.new('md5')`

`source_manifest()` in `tools/source_pipeline.py` reads only sha512 `sources`
lines, and md5 pins are no longer accepted in the tree: `tools/validate.py`
`check_sources_digests` fails the validate gate on any `sources` line that is
not a `SHA512 (file) = <128 hex>` pin, so a legacy md5 line (or a BSD-form
`MD5 (file) = ...` line) is refused before it can become a fetch path, even
if md5 parsing (#351) lands later. md5 is collision-broken; repin such entries
to SHA-512 (see `docs/skills/upstream-version-bumps.md`). A plain
`hashlib.new('md5')` on a FIPS-mode OpenSSL host raises `ValueError`, because
md5 is blocked for security use, so the digest helper still passes
`usedforsecurity=False` for md5 and explicitly passes
`usedforsecurity=True` for sha512 and sha256 — a future algorithm addition
cannot silently opt out of FIPS policy. `tests/test_source_pipeline.py::DigestTests`
pins the kwarg so a future cleanup that removes it regresses on a test instead
of on a FIPS-only runner.

## The manifest

`tools/factory_manifest.py` writes `manifest.json` beside the repository: the
published RPMs, the source reports and their verification summary, the
buildroot snapshots, the lock itself, and the published OCI reference and
digest. Every publication in `.github/workflows/publish-repository.yml` writes
it twice — once before the container build, so it ships inside the image, and
once after, when the OCI digest exists — and uploads it as
`factory-manifest` (the final publication) or `factory-manifest-wave<N>` (an
early one), prefixed like every other artifact of the run.

Its sources are `repository/reports`, so those reports move the way the RPMs
do. `publish_gate.py assemble` decides which packages this publication
replaced; their fresh reports come from `built/reports` (each package's
`rpm-s<N>-<package>` artifact), a failed or losing package keeps the report it
was published with, and a pruned source loses its report with its RPMs.

Reports are classified by shape, not by filename: a buildroot snapshot is
`schema`+`name`+`packages`, a source report carries `package`. Unrelated JSON
published beside the repository is not folded in.

### A buildroot snapshot has to belong to the run that publishes it

`buildroots` is the one part of the manifest that attests rather than
describes: it says which root *this* run built in. That claim has a way of
going stale. Publish seeds `repository/` from the previously published factory
image, that image was built `COPY repository /repository` with the last run's
`reports/` inside it, and preflight — which writes the replacement — is skipped
outright when `build_list` is `[]` and downloads `continue-on-error`. So a
cleanup-only run, or any run whose preflight failed, can reach the manifest
step with last week's snapshot on disk and nothing marking it as someone
else's.

Two things stop it, and they are independent on purpose:

* the seed step deletes `repository/reports/buildroot-*.json` straight after
  the `podman cp`, so only this run's `preflight-buildroot` artifact can put
  one back. Source reports are left alone — they describe the seeded RPMs,
  which really are in the repository being published;
* `factory_manifest.py --buildroot-digest` keeps a snapshot only when the image
  it resolved carries the digest `prepare` resolved. Anything else is named
  under `buildroots_discarded` with a reason, and warned about on stderr.
  `rebuild-rpms.yml` hands that digest to every publication as
  `buildroot_digest`, and every publication `needs: preflight`, so an early
  one cannot run before the snapshot it would attest has been uploaded.

Withheld, not silently dropped: "no root was measured" and "a root was measured
and not attested" are different answers to the question asked after a bad
package ships. With no `--buildroot-digest` — standalone use, or a run whose
own digest resolution failed — nothing can be judged and nothing is discarded;
that case is covered by the prune, not by the tool.

A fork source migration must also pass the native Canary on a maintainer-owned branch. Independently stream and hash every promoted primary archive; a preserved feed or a fallback download alone does not prove the new primary URL serves the locked bytes.

## Keyless cosign signing retries transient Sigstore outages

Both keyless signing calls in [`.github/workflows/publish-repository.yml`](../../.github/workflows/publish-repository.yml) — `cosign sign-blob` over `repository/repodata/repomd.xml` and `cosign sign` over the published OCI digest — run through [`tools/cosign_backoff.sh`](../../tools/cosign_backoff.sh).

`cosign` v2.4.1 uploads each signature to Sigstore's Rekor v1 transparency log (`POST https://rekor.sigstore.dev/api/v1/log/entries`) through `go-retryablehttp`, which exhausts its four internal attempts in roughly 7.5 seconds. During intermittent Rekor 5xx degradation (issue #1470), both signing steps fail inside the same bad window — and a `cosign sign` failure after `podman push` leaves the published tag pointing at an unsigned digest, which fails the next run's `cosign verify` seed check with `no signatures found`.

`cosign_with_backoff` spreads up to five outer attempts across 10s / 20s / 40s / 80s backoff (~2.5 minutes) only when cosign fails on a transient signing-service or transport error (retry exhaustion, HTTP 429/500/502/503/504, timeouts, connection resets, unexpected EOF). Permanent failures — bad flags, missing files, denied credentials, or verification mismatches — fail immediately on attempt 1 with cosign's own exit status. Keep `cosign` pinned at v2.4.1 and keep every signing invocation wrapped by `tools/cosign_backoff.sh` (`tests/test_cosign_backoff.py` pins the wiring).

If all retries fail after an image was pushed, its tag can point at an unsigned digest. `tools/verify_factory_seed.sh` treats only the exact `no signatures found` result as an absent seed: by default only on Canary publish tags matching `^canary-[[:alnum:]._-]+$` (both `canary-pr<number>` and the dispatched `canary-bump-upstream-sources`), and, when the caller passes its fourth argument, on any tag. Invalid signatures, signer mismatches, and other verification errors remain fatal; `tests/test_verify_factory_seed.py` pins that boundary.

A `cosign sign` that fails after `podman push` leaves the tag pointing at an unsigned digest. The next run's `prepare` resolved that digest, and the `load-factory-repo` check refused it with `no signatures found` before the publish seed step ever ran, so every later run — and every re-run of the run that pushed it — stopped in `prepare`. That is the shared `pass1 / publish / publish` failure in #1476.

`prepare` (`Resolve the published factory image`) and the publish seed step now classify a failed `cosign verify` by its stderr. Only `no signatures found` is treated as unsigned; a signature by an unexpected identity, or a registry error, still fails the job and copies nothing. `prepare` decides first, so the rest of the run sees one answer:

* an unsigned branch tag, canary tag, or `factory_tag` digest is no witness: `prepare` drops it from `factory_image` and `factory_signer_ref`, so nothing is skipped and every selected package builds. The seed it hands publish is still the digest `prepare` witnessed — publish's freshness guard compares that against the tag it sees, and its own check decides how to proceed;
* an unsigned `latest` with no `publish_tag` on `refs/heads/main` is the consumer tag, refused in `prepare` before any build — with no signed seed left there is no trusted state to extend;
* any other verification failure is fatal and copies nothing.

The publish seed step passes the verifier's fourth argument, so a missing signature on any tag is reported rather than failing outright, and applies this recovery order:

* the digest `prepare` witnessed, when it differs and verifies, is the seed — same tag state as before the bad push, and the run's own artifacts still replace what this run built;
* otherwise a canary tag (`publish_tag` set), or a branch tag or re-run whose earlier attempt pushed the unsigned image, publishes a **fresh** repository from this run's artifacts, with a warning annotation. Nothing is copied out of the unsigned image;
* otherwise `latest` — the consumer tag — is refused. Silently republishing over it would drop every package this run did not rebuild. A human re-signs or deletes the unsigned tag, then reruns.

`tests/test_incremental_publish.py::UnsignedSeedRecoveryTests` runs the seed step against stubbed `podman` and `cosign` for each case; `tests/test_factory_witness.py::PrepareUnsignedFactoryTests` does the same for `prepare`'s resolution step, including the plain-branch run that used to stop there. The fixture in run 48746474624 (`no signatures found` at seed, after run 48739516523 failed signing at Rekor) is the regression this pins.
