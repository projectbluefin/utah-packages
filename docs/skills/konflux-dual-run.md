---
name: konflux-dual-run
description: >-
  Contract for the self-hosted Konflux Pipelines-as-Code configuration in
  .tekton/: push-to-main-only scope (no pull-request runs),
  internal-registry-only outputs, cohort file splitting, and the GHCR cutover prerequisites. Load
  before changing .tekton/.
metadata:
  type: reference
---

# Konflux dual-run contract

`.tekton/` builds this repository on self-hosted Konflux **in dual-run**
with GitHub CI (#1481). The full operator notes live in
[`.tekton/README.md`](../../.tekton/README.md); this contract records the
invariants a change must not break silently.

- **GitHub CI is the authoritative publisher during dual-run.** Konflux
  push-to-main output goes only to the internal registry; the content-hash
  cache is the in-cluster zot registry only. Adding a GHCR (or any public)
  publish/cache path to `.tekton/` is the Phase 2 cutover, not a
  drive-by change. The maintainers decided on 2026-12-19 to make Konflux
  the publisher with no dual-run waiting period, so the cutover waits only
  on its technical prerequisites, chiefly keyless signing. Do not re-add a
  waiting-period gate, and do not publish unsigned artifacts to GHCR. The
  decision and its evidence are in
  [`architecture.md`](../architecture.md#konflux-trial-and-decision-2026-12).
- **A run builds only a package that changed since its published build.**
  `tools/konflux_changed.py` compares the package with the state label on
  `ghcr.io/projectbluefin/utah-packages:latest`, the record GitHub CI selects
  its rebuilds with (`tools/factory_state.py`). It covers the recipe, the
  inventory entry, the build root pin and `hummingbird.repo`. If the label
  cannot be read, the package builds. Three things follow:
  - A change to a build tool or `.tekton/**` alone builds nothing, so Konflux
    does not test it until a package changes. GitHub CI behaves the same.
  - Konflux does not rebuild a package because a library it links moved.
    GitHub CI rebuilds direct dependents; add that before Konflux publishes.
  - If GitHub CI publishes a change before its Konflux run starts, Konflux
    skips it.
- **Touching `.tekton/**`, a tool that builds run (`BUILD_TOOLS` in
  `tools/package_cache_key.py`) or a `config/` file that builds read
  (`BUILD_CONFIG_PATHS` in `tools/gen_tekton.py`) starts a run for the whole
  cohort** on its push to `main`. A run that skips its package still takes a
  queue slot for the checkout. Those tools and `.tekton/` are in the cache
  key, so a package that does build then misses the cache. Keep documentation about Konflux in `docs/`, not
  in `.tekton/README.md`, unless the change needs to touch `.tekton/`
  anyway.
- **Konflux runs publishing builds only — no pull-request PipelineRuns
  (2026-12-21).** James: "utah should only do publishing runs on my
  konflux". A single `config/` PR (#1580) fanned out 399 unprivileged PR
  builds that published nothing and starved the push queue. PR validation
  is GitHub Actions (`validate.yml`, `canary.yml`, `build-stage.yml`,
  `bot-pr-validate.yml`). `tools/gen_tekton.py` generates push files only,
  deletes any other `rpms-on-*.yaml`, and `--check` plus
  `tests/test_konflux_tekton.py` fail if a `pull_request` trigger or the
  old `build-rpm-package-pr` task reappears. The repository's PaC
  provenance is `default_branch`, so a trigger change takes effect only
  once it is on `main`; the PR that makes it still runs `main`'s triggers.
  `tasks/build-rpm-package.yaml` defaults `CACHE_PUBLISH` to `0`; the push
  PipelineRuns pass `CACHE_PUBLISH=1`.
- **One PipelineRun per package, on `push` to `main`.**
  Triggers are on-path-change: `packages/<name>/**`,
  the tools in `BUILD_TOOLS` (`tools/package_cache_key.py`), the `config/`
  files in `BUILD_CONFIG_PATHS`, `.tekton/**`. When a build starts to run
  another tool or read another `config/` file, add it there. Dropping a shared path makes Konflux
  silently skip rebuilds GitHub CI performs. The one exception is
  `SLOW_PACKAGES` in `tools/gen_tekton.py` (webkitgtk, about three hours):
  those build only when their recipe, `config/buildroot-image` or `.tekton/**`
  changes. Konflux therefore does not test a tool change on them, and does not
  rebuild them when a library they link moves; GitHub CI does. Empty the set
  before Konflux becomes the publisher. Do not add
  `on-path-change-ignore` to dodge a cohort: Pipelines-as-Code skips the
  run when *any* changed file matches it, even alongside a package change.
- **Keep each `rpms-*.yaml` file under ~512 KB.** Pipelines-as-Code
  reads only roughly the first 512 KB of a file; the trial's single
  1.3 MB file silently never triggered 234 of 400 packages. Split into
  more files as the cohort grows instead of growing a file.
- **The cohort is explicit and generated.** Edit
  `config/konflux-cohort.txt` (blank lines separate shards, at most 100
  packages each) and run `python3 tools/gen_tekton.py`; never hand-edit a
  generated PipelineRun. `python3 tools/gen_tekton.py --check` is the
  drift gate.
- **Cache keys include tooling and pipeline inputs.** `BUILD_TOOLS`
  and `.tekton/` hash into `tools/package_cache_key.py` schema 4, so a tooling
  or pipeline change rebuilds rather than reusing a cache entry built by
  different tooling.
- **Warm builds skip the resolve.** `tools/repo_snapshot.py` hashes the
  state of every repository `mock.cfg` names. With the recipe, the tooling
  and `mock.cfg` it gives a `pre-<hash>` tag in the zot cache
  (`tools/preflight_key.py`) that holds the cache key and lock those inputs
  led to last time. A hit restores that cache entry without running mock.
  When a repository did change, builds that see the same state still share
  mock's minimal root (`mock-root/` in the cache workspace). Both are only
  written when the state was the same before and after the lock, and any
  failure falls back to the full resolve. Never let an input that changes
  the resolved root stay out of these two names.
- **Step images are `config/konflux-tools-image`, built on
  `config/buildroot-image`.** The image's `org.projectbluefin.buildroot`
  label names the root it was built on; `refresh-buildroot.yml` moves both
  pins and regenerates `.tekton/` together. Take the tag from the part
  before `@`: the first image was tagged with the digest hex because
  `${pin##*:}` cut at the colon in `sha256:`. Never add a `dnf install` to a
  step — bake the tool into `containers/konflux-tools/Containerfile`
  instead; the test fails on a runtime install.
- **Push the result one file at a time, with a retry.** The internal
  registry drops any file that takes over 60 seconds, and Konflux's operator
  manages it without a setting for that. bihar reaches it over the internet at
  1.4 to 5 MB/s. Eight files of 8 to 30 MB sent from bihar on 2026-12-22 failed
  at oras's default of five at once and arrived one at a time. This does not
  help a very large file: `linux-firmware`'s 184 MB one is dropped even alone,
  so that package fails whenever it is built on bihar. Do not restart the
  registry: its storage is an `emptyDir`.
- **The push-to-main build step is privileged** (mock chroot),
  tenant-namespace scoped. Widening that scope is a maintainer isolation
  decision, not a config tweak.
- **Step tools are baked into the Konflux step image, not dnf-installed
  per run.** `containers/konflux-tools/Containerfile` is the build root plus
  git, mock, createrepo_c, rpm-build, python3, iproute and oras;
  `refresh-buildroot.yml` builds it on the root it mirrors, pushes
  `ghcr.io/projectbluefin/utah-konflux-tools:<buildroot tag>` and pins it in
  `config/konflux-tools-image` in the same pull request. Each runtime
  `dnf install` refetched the Fedora metadata (2-4 minutes and ~100 MB per
  call, several calls per build) onto karnataka's root disk. Dispatch the
  workflow with `konflux-tools-only` to rebuild the image on the current
  pin. mock still bootstraps from `config/buildroot-image`, so RPMs and
  cache keys do not depend on the step image.
  Installing mock and podman in the image creates `/var/lib/mock` and
  `/var/lib/containers`, so the build step removes them before linking them
  to the workspace. `ln -sfn` onto a directory nests the link: every build
  then pulls the build root itself and fails when mock's 120-second pull
  limit passes. The cluster mounts a volume on `/var/lib/mock` that this
  repository does not declare, so the step leaves a mounted directory
  alone. Try a change to this step in a real PipelineRun before merging.
