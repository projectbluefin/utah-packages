---
name: konflux-dual-run
description: >-
  Contract for the self-hosted Konflux Pipelines-as-Code configuration in
  .tekton/: dual-run scope, internal-registry-only outputs, cohort file
  splitting, and the Phase 2 promotion gate. Load before changing .tekton/.
metadata:
  type: reference
---

# Konflux dual-run contract

`.tekton/` builds this repository on self-hosted Konflux **in dual-run**
with GitHub CI (#1481). The full operator notes live in
[`.tekton/README.md`](../../.tekton/README.md); this contract records the
invariants a change must not break silently.

- **GitHub CI is the authoritative publisher during dual-run.** Konflux
  output goes only to the internal registry; the content-hash cache is
  the in-cluster zot registry only. Adding a GHCR (or any public)
  publish/cache path to `.tekton/` is the Phase 2 cutover, not a
  drive-by change, and needs the Phase 2 gate evidence on #1481.
- **One PipelineRun per package, for both `pull_request` and `push`.**
  Triggers are on-path-change: `packages/<name>/**`, `tools/**`,
  `config/**`, `.tekton/**`. Dropping the shared paths makes Konflux
  silently skip rebuilds GitHub CI performs, which invalidates the
  dual-run comparison.
- **Keep each `rpms-*.yaml` file under ~512 KB.** Pipelines-as-Code
  reads only roughly the first 512 KB of a file; the trial's single
  1.3 MB file silently never triggered 234 of 400 packages. Split into
  more files as the cohort grows instead of growing a file.
- **Cohort membership is explicit.** The dual-run cohort is the trial
  set minus packages removed upstream (`icu`, #1217). Adding a package
  means adding both its pull-request and push PipelineRuns; removing
  one means removing both. Regenerate rather than hand-editing runs.
- **Step image pins mirror `config/buildroot-image`.** Refresh the pins
  in `.tekton/tasks/` and `.tekton/rpms-*.yaml` when
  `refresh-buildroot.yml` moves that pin, or Konflux builds with a
  different buildroot than GitHub CI and the comparison is void.
- **The build step is privileged** (mock chroot), tenant-namespace
  scoped. Widening that scope is a maintainer isolation decision, not
  a config tweak.
