# Konflux dual-run (Phase 1)

Pipelines-as-Code configuration for building this repository on the
self-hosted Konflux instance, in **dual-run** with GitHub CI (#1481).

## Contract

- **GitHub CI stays the authoritative publisher.** Nothing in `.tekton/`
  publishes to GHCR or any public registry, and no `.github/` workflow
  is changed by this configuration.
- Konflux builds the same packages for real and pushes RPM bundles only
  to the **internal registry** (`{{ registry }}/default-tenant/…`).
  The content-hash build cache is the in-cluster zot registry only;
  there is no GHCR cache fallback in dual-run.
- Promotion to GHCR is Phase 2, gated on dual-run evidence (success
  rate vs GitHub on the same commits, one clean cohort, cache-warm
  cohort, signing verification). It is not enabled by merging this.

## Layout

| File | Contents |
| --- | --- |
| `rpms-on-pull-request{,-2,-3,-4}.yaml` | One PipelineRun per package, `pull_request` event |
| `rpms-on-push{,-2,-3,-4}.yaml` | The same cohort, `push` to `main` |
| `tasks/build-rpm-package.yaml` | Shared Task: fetch+verify source, hermetic mock build, oras push to the internal registry |

The cohort is the 400-package trial set minus `icu`, which was removed
upstream in #1217 (399 packages). Files are split ~100 PipelineRuns
each because Pipelines-as-Code only reads roughly the first 512 KB of
a file; a single file silently dropped most of the cohort in the trial.

Every PipelineRun triggers on-path-change for its own package plus the
shared inputs: `packages/<name>/**`, `tools/**`, `config/**`,
`.tekton/**`. A `tools/`, `config/`, or `.tekton/` change therefore
rebuilds the whole cohort — that is intentional, and the content-hash
cache makes unchanged packages cheap. PR runs cancel in progress;
push runs do not.

## Operating notes

- Single package: comment `/test <package>-on-pull-request` on a PR
  (one per comment).
- The build step is privileged (mock chroot), scoped to the tenant
  namespace — the same posture as `docker run --privileged` in
  `.github/workflows/build-stage.yml`. Host isolation acceptance is a
  maintainer decision recorded on #1481, not implied by this config.
- Step images pin the buildroot from `config/buildroot-image`; refresh
  the pins in `tasks/` and `rpms-*.yaml` when that pin moves.
- Regenerate the PipelineRun files from the cohort list rather than
  hand-editing individual runs; keep each file under ~512 KB.
- Rollback is removing `.tekton/` (or disabling the PaC triggers):
  GitHub CI publishing is untouched throughout dual-run.
