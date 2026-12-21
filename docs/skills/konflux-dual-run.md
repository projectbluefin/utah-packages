---
name: konflux-dual-run
description: >-
  Contract for the self-hosted Konflux Pipelines-as-Code configuration in
  .tekton/: dual-run scope, PR cache isolation, internal-registry-only
  outputs, cohort file splitting, and the Phase 2 promotion gate. Load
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
  This decision supersedes the Phase 2 evidence gate still described in
  `.tekton/README.md`; update that text with the next change that touches
  `.tekton/` anyway.
- **Touching `.tekton/**` rebuilds the whole cohort** on that PR and again
  on its push to `main`. Keep documentation about Konflux in `docs/`, not
  in `.tekton/README.md`, unless the change needs to touch `.tekton/`
  anyway.
- **Pull-request runs are isolated from everything shared (#1565).** A PR
  PipelineRun uses `.tekton/tasks/build-rpm-package-pr.yaml`: no privileged
  step, no registry secret, no registry push, no shared cache PVC, and no
  zot cache read or write. PR builds stay in the per-run source workspace.
  `tasks/build-rpm-package.yaml` defaults `CACHE_PUBLISH` to `0`; only the
  push PipelineRuns pass `CACHE_PUBLISH=1`. Never give a PR PipelineRun the
  push task, the registry secret, `privileged: true`, or a shared cache
  workspace, and never point its output at `<pkg>--main`.
- **One PipelineRun per package, for both `pull_request` and `push`.**
  Triggers are on-path-change: `packages/<name>/**`, `tools/**`,
  `config/**`, `.tekton/**`. Dropping the shared paths makes Konflux
  silently skip rebuilds GitHub CI performs, which invalidates the
  dual-run comparison.
- **Keep each `rpms-*.yaml` file under ~512 KB.** Pipelines-as-Code
  reads only roughly the first 512 KB of a file; the trial's single
  1.3 MB file silently never triggered 234 of 400 packages. Split into
  more files as the cohort grows instead of growing a file.
- **The cohort is explicit and generated.** Edit
  `config/konflux-cohort.txt` (blank lines separate shards, at most 100
  packages each) and run `python3 tools/gen_tekton.py`; never hand-edit a
  generated PipelineRun. `python3 tools/gen_tekton.py --check` is the
  drift gate.
- **Cache keys include tooling and pipeline inputs.** `tools/` and
  `.tekton/` hash into `tools/package_cache_key.py` schema 3, so a tooling
  or pipeline change rebuilds rather than reusing a cache entry built by
  different tooling.
- **Step image pins mirror `config/buildroot-image`.** Refresh the pins
  in `.tekton/tasks/` and regenerate `.tekton/rpms-*.yaml` when
  `refresh-buildroot.yml` moves that pin, or Konflux builds with a
  different buildroot than GitHub CI and the comparison is void.
- **The push-to-main build step is privileged** (mock chroot),
  tenant-namespace scoped. Widening that scope is a maintainer isolation
  decision, not a config tweak.
