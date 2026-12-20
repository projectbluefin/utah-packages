# Konflux dual-run (Phase 1)

Pipelines-as-Code configuration for building this repository on the
self-hosted Konflux instance, in **dual-run** with GitHub CI (#1481).

## Contract

- **GitHub CI stays the authoritative publisher.** Nothing in `.tekton/`
  publishes to GHCR or any public registry, and no `.github/` workflow
  is changed by this configuration.
- Push-to-main runs build the same packages for real and push RPM bundles
  only to the **internal registry** (`{{ registry }}/default-tenant/…`).
  The content-hash build cache is the in-cluster zot registry only;
  there is no GHCR cache fallback in dual-run.
- **Pull-request runs are isolated.** They are unprivileged, carry no
  registry secret, use no shared cache PVC, and never write the shared
  zot cache or main-branch tags (`<pkg>--main`). The PR task builds with
  the container lane inside the per-run source workspace and publishes
  nothing.
- Cache entries are keyed on `tools/` and `.tekton/` as well as the
  recipe, build root, resolved root and disttag, so a tooling or pipeline
  change cannot hit an RPM built by different tooling.
- Promotion to GHCR is Phase 2, gated on dual-run evidence (success
  rate vs GitHub on the same commits, one clean cohort, cache-warm
  cohort, signing verification). It is not enabled by merging this.

## Layout

| File | Contents |
| --- | --- |
| `rpms-on-pull-request{,-2,-3,-4}.yaml` | One unprivileged, no-publish PipelineRun per package, `pull_request` event |
| `rpms-on-push{,-2,-3,-4}.yaml` | The same cohort, `push` to `main`, internal-registry output and cache publish enabled |
| `tasks/build-rpm-package.yaml` | Push-to-main Task: fetch+verify source, hermetic mock build, oras push to the internal registry, optional cache publish |
| `tasks/build-rpm-package-pr.yaml` | Pull-request Task: fetch+verify source and unprivileged container-lane build into the per-run workspace; no secret, no registry push, no cache |
| `config/konflux-cohort.txt` | Cohort membership and shard layout (source package names, max 100 runs per file) |

The cohort is the 400-package trial set minus `icu`, which was removed
upstream in #1217 (399 packages). Files are split at most 100
PipelineRuns each because Pipelines-as-Code only reads roughly the first
512 KB of a file; a single file silently dropped most of the cohort in
the trial. Regenerate both event sets with:

```sh
python3 tools/gen_tekton.py
python3 tools/gen_tekton.py --check   # CI drift check
```

Every PipelineRun triggers on-path-change for its own package plus the
shared inputs: `packages/<name>/**`, `tools/**`, `config/**`,
`.tekton/**`. A `tools/`, `config/`, or `.tekton/` change therefore
rebuilds the whole cohort — that is intentional, and the content-hash
cache makes unchanged packages cheap. PR runs cancel in progress;
push runs do not.

## Operating notes

- Single package: comment `/test <package>-on-pull-request` on a PR
  (one per comment).
- The push-to-main build step is privileged (mock chroot), scoped to the
  tenant namespace — the same posture as `docker run --privileged` in
  `.github/workflows/build-stage.yml`. Host isolation acceptance is a
  maintainer decision recorded on #1481, not implied by this config. PR
  runs use the unprivileged `build-rpm-package-pr` task and never mount
  the registry secret or shared cache.
- Step images pin the buildroot from `config/buildroot-image`; refresh
  the pins in `tasks/` and regenerate `rpms-*.yaml` when that pin moves.
- Regenerate the PipelineRun files from `config/konflux-cohort.txt`
  rather than hand-editing individual runs; keep each file under
  ~512 KB.
- Rollback is removing `.tekton/` (or disabling the PaC triggers):
  GitHub CI publishing is untouched throughout dual-run.
