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
  waiting period; the cutover waits only on keyless signing and the GHCR
  promotion path (see `docs/skills/konflux-dual-run.md`).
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
| `tasks/build-rpm-package.yaml` | Push-to-main Task: fetch+verify source, hermetic mock build, oras push to the internal registry, optional cache publish |
| `config/konflux-cohort.txt` | Cohort membership and shard layout (source package names, max 100 runs per file) |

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
shared inputs: `packages/<name>/**`, `tools/**`, `config/**`,
`.tekton/**`. A `tools/`, `config/`, or `.tekton/` change therefore
rebuilds the whole cohort — that is intentional, and the content-hash
cache makes unchanged packages cheap — except that `tools/` and
`.tekton/` are part of the cache key, so such a change misses the cache
for every package. Push runs do not cancel in progress.

## Operating notes

- The push-to-main build step is privileged (mock chroot), scoped to the
  tenant namespace — the same posture as `docker run --privileged` in
  `.github/workflows/build-stage.yml`. Host isolation acceptance is a
  maintainer decision recorded on #1481, not implied by this config.
- Step images pin the buildroot from `config/buildroot-image`; refresh
  the pins in `tasks/` and regenerate `rpms-*.yaml` when that pin moves.
- Regenerate the PipelineRun files from `config/konflux-cohort.txt`
  rather than hand-editing individual runs; keep each file under
  ~512 KB.
- Rollback is removing `.tekton/` (or disabling the PaC triggers):
  GitHub CI publishing is untouched throughout dual-run.
