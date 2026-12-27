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
  on its technical prerequisites — do not re-add a waiting-period gate, do
  not publish unsigned artifacts to GHCR, and do not cut over to publishing
  before [#1584](https://github.com/projectbluefin/utah-packages/issues/1584)
  is fixed on the cluster. The decision and its evidence are in
  [`architecture.md`](../architecture.md#konflux-trial-and-decision-2026-12).
  All technical cutover prerequisites before Konflux publishes:
  - **Keyless signing and GHCR promotion** (private Sigstore on karnataka
    trusting Tekton Chains, plus the promotion path to GHCR).
  - **Trusted-only writes to the in-cluster zot build cache
    ([#1584](https://github.com/projectbluefin/utah-packages/issues/1584)).**
    Today zot accepts unauthenticated plain-HTTP writes from any pod in
    `default-tenant` and push builds trust cache hits before publishing;
    maintainers accepted that for Phase 1 while output stays internal and
    pull-request PipelineRuns are absent (#1592), with no cluster change now,
    and require cluster-side write restriction (e.g., NetworkPolicy plus zot
    write auth for push-lane pods only) before Konflux publishes.
  - **Stage-ordered build waves and `work/prior` handoff.** Konflux currently
    shards `config/konflux-cohort.txt` by file size and starts every
    PipelineRun independently with an empty `work/prior`. Before publishing,
    Konflux must build in BuildRequires dependency order and feed earlier-wave
    RPMs into later waves so a push updating a library and its consumer does
    not build against the old library or fail to resolve a new `BuildRequires`.
    (Wave-ordering design is deferred to a follow-up.)
  - **Direct-dependent rebuilds and emptying `SLOW_PACKAGES`** when a library a
    package links moves.
  - **Automated refresh of the verified `factory/` repository input
    (`FACTORY_REPO`).** In-repo extraction and fail-closed verification are
    handled by `tools/konflux_factory_repo.py` and
    `.tekton/tasks/sync-factory-repo.yaml`; cluster automation must keep
    `factory/` refreshed after each publish and rebuild selection must stay
    consistent with it.
- **`FACTORY_REPO` is extracted in-repo by digest with cosign verification,
  and `build-rpm-package` fails closed when it is absent.**
  `tools/konflux_factory_repo.py` (wrapped by
  `.tekton/tasks/sync-factory-repo.yaml`) accepts a digest-pinned image
  (`--image repo@sha256:...`) or resolves a tag to a digest first
  (`--resolve-tag`), verifies that exact digest with checksum-pinned `cosign`
  v2.4.1 against GitHub Actions OIDC and `(rebuild-rpms|publish-repository).yml@refs/heads/main`
  (matching `.github/actions/load-factory-repo`), checks manifest and layer
  SHA-256 digests, extracts `/repository` into `factory-releases/<sha256>` on
  the cache PVC, and atomically flips the `factory` symlink (keeping the
  previous digest so concurrent builds finish cleanly). Because Tekton
  defaults a `TaskRun` timeout to 60 minutes unless the run or cluster sets
  another value—which can be shorter than `blob_fetch_timeout()` and its
  retries on a multi-GB layer—set an explicit `timeout` on the `TaskRun` (or
  `PipelineRun`) invoking `sync-factory-repo` when running over a slower link.
  `.tekton/tasks/build-rpm-package.yaml` resolves `readlink -f` once per build
  so a refresh mid-build cannot change `FACTORY_REPO` between `lock` and
  `build`, and exits non-zero if `factory/repodata/repomd.xml` is missing.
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
- **Step images are `config/konflux-tools-image`, built on
  `config/buildroot-image`.** The image's `org.projectbluefin.buildroot`
  label names the root it was built on; `refresh-buildroot.yml` moves both
  pins and regenerates `.tekton/` together. Take the tag from the part
  before `@`: the first image was tagged with the digest hex because
  `${pin##*:}` cut at the colon in `sha256:`. Never add a `dnf install` to a
  step — bake the tool into `containers/konflux-tools/Containerfile`
  instead; the test fails on a runtime install.
- **The push-to-main build step is privileged** (mock chroot),
  tenant-namespace scoped. Widening that scope is a maintainer isolation
  decision, not a config tweak.
- **Step tools are baked into the Konflux step image, not dnf-installed
  per run.** `containers/konflux-tools/Containerfile` is the build root plus
  git, mock, createrepo_c, rpm-build, python3, iproute, oras and
  checksum-pinned `cosign` v2.4.1 (matching `load-factory-repo`; until the
  step image is rebuilt, `tools/konflux_factory_repo.py` falls back to
  downloading the same checksum-pinned binary);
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
