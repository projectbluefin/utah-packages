# Konflux push-to-main builds

Pipelines-as-Code configuration for building this repository on the
self-hosted Konflux instance (#1481).

## Contract

- **Konflux runs publishing builds only: `push` to `main`.** Nothing in
  `.tekton/` triggers on `pull_request`. Pull-request validation is
  GitHub Actions' job (`validate.yml`, `canary.yml`, `build-stage.yml`,
  `bot-pr-validate.yml`, …); a PR that touches `config/` or `tools/` would
  otherwise fan out the whole cohort on the cluster for no publishing
  value. Do not re-add pull-request PipelineRuns.
- **GitHub CI is still the publisher until the cutover lands.** Nothing in
  `.tekton/` publishes to GHCR or any public registry. The maintainers
  decided on 2026-12-19 to make Konflux the publisher with no dual-run
  waiting period; the cutover waits on keyless signing, the GHCR promotion
  path, stage-ordered dependency waves with `work/prior` handoff,
  direct-dependent rebuilds, and automated refresh of the verified `factory/`
  repository input (see `docs/skills/konflux-dual-run.md`).
- Push-to-main runs build the packages for real and push RPM bundles
  only to the **internal registry** (`{{ registry }}/default-tenant/…`).
  The content-hash build cache is the in-cluster zot registry only;
  there is no GHCR cache fallback.
- Cache entries are keyed on `tools/` and `.tekton/` as well as the
  recipe, build root, resolved root and disttag, so a tooling or pipeline
  change cannot hit an RPM built by different tooling.

## Layout

| File | Contents |
| --- | --- |
| `rpms-on-push{,-2,-3,-4}.yaml` | One PipelineRun per package, `push` to `main`, internal-registry output and cache publish enabled |
| `tasks/build-rpm-package.yaml` | Push-to-main Task: fetch+verify source, hermetic mock build against the verified `factory/` tree, oras push to the internal registry, optional cache publish |
| `tasks/sync-factory-repo.yaml` | Unprivileged prep Task: pull the published factory image by digest, verify its keyless cosign signature, and atomically update `factory/` on the cache PVC via `tools/konflux_factory_repo.py` |
| `config/konflux-cohort.txt` | Cohort membership and shard layout (source package names, max 100 runs per file) |
| `config/konflux-tools-image` | Step image pin for every step (see below) |

`.github/workflows/tekton-prototype.yml` (manual dispatch, #1691) also runs
`tasks/build-rpm-package.yaml`, in a throwaway kind cluster on a GitHub-hosted
runner with a local registry and the cache off. Check it when changing the
Task's params, secret, resource requests or push flags.

The cohort is the 400-package trial set minus `icu`, which was removed
upstream in #1217 (399 packages). Files are split at most 100
PipelineRuns each because Pipelines-as-Code only reads roughly the first
512 KB of a file; a single file silently dropped most of the cohort in
the trial. Regenerate the files with:

```sh
python3 tools/gen_tekton.py
python3 tools/gen_tekton.py --check   # CI drift check
```

The generator also removes (and `--check` reports) any
`rpms-on-*.yaml` file the cohort no longer produces, so a stale
pull-request shard cannot linger.

Every PipelineRun triggers on-path-change for its own package plus the
shared inputs: `packages/<name>/**`, the tools a build runs
(`BUILD_TOOLS` in `tools/package_cache_key.py`), the
`config/` files builds read (`BUILD_CONFIG_PATHS` in `tools/gen_tekton.py`),
and `.tekton/**`. A change to any of those starts a run for the whole
cohort, but a run builds only a package that changed since its published
build: the `clone` task asks `tools/konflux_changed.py`, and `build-rpm` is
skipped on `false`. A skipped run ends as `Completed` and pushes no image.
Packages in `SLOW_PACKAGES` (`tools/gen_tekton.py`) ignore
the tools and all of `config/` except the build root image. Push runs do not
cancel in progress.

## Operating notes

- The push-to-main build step is privileged (mock chroot), scoped to the
  tenant namespace — the same posture as `docker run --privileged` in
  `.github/workflows/build-stage.yml`. Host isolation acceptance is a
  maintainer decision recorded on #1481, not implied by this config.
- **Factory repository prep (`FACTORY_REPO`).** `tasks/build-rpm-package.yaml`
  fails closed if `factory/repodata/repomd.xml` is missing on the cache PVC.
  Seed or refresh it with `tasks/sync-factory-repo.yaml` (or directly with
  `python3 tools/konflux_factory_repo.py --resolve-tag ghcr.io/projectbluefin/utah-packages:latest --output <cache>/factory`,
  or `--image <repo>@sha256:<digest>`), which verifies the digest's keyless
  cosign signature before extracting `/repository` and atomically flips the
  `factory` symlink while keeping the previous digest for in-flight builds.
- **Build tools are baked into the step image; no step runs `dnf install`.**
  Every step runs on `config/konflux-tools-image`
  (`ghcr.io/projectbluefin/utah-konflux-tools:<buildroot tag>@sha256:…`):
  the build root from `config/buildroot-image` plus git, mock,
  createrepo_c, rpm-build, python3, iproute, oras and checksum-pinned cosign
  v2.4.1 (`containers/konflux-tools/Containerfile`). `refresh-buildroot.yml`
  builds it on each new root and moves both pins and the regenerated
  `.tekton/` files in one pull request; `tools/gen_tekton.py` writes the
  pin into the PipelineRuns and every `image:` line in `tasks/`. mock
  still bootstraps from `config/buildroot-image`, so RPMs and cache keys
  do not depend on the step image. Runtime installs used to refetch the
  Fedora metadata on every call (minutes and ~100 MB each, several per
  build) onto the node's root disk.
- Regenerate the PipelineRun files from `config/konflux-cohort.txt`
  rather than hand-editing individual runs; keep each file under
  ~512 KB.
- Rollback is removing `.tekton/` (or disabling the PaC triggers):
  GitHub CI publishing is untouched throughout dual-run.
