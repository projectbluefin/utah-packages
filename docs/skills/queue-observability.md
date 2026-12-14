---
name: queue-observability
description: Measure CI queue wait for issue #304, keep armed PRs current for unattended landing, and respect the boundary of runner-saturation policy.
metadata:
  type: procedure
---

# CI queue-observability

Issue #304 tracks chronic CI runner saturation on the factory. Most of the
mitigations it lists are **maintainer decisions** this repository cannot make
alone: a merge queue or batch window on `main` (#1), a priority lane for
fix-forward rebuilds (#2), dedicated runners for long-pole C++ builds like
`webkitgtk` (#3), staggering the rebuild/bump/verify crons (#4), and capping
`update-branch` churn (#5). Do not open a PR trying to implement those — they
are policy/infra decisions, and per `AGENTS.md` autonomy repairs known failures
but does not manufacture approval.

`tools/queue_wait.py` + `.github/workflows/queue-observability.yml` implement
mitigation #6, queue-time observability. The separately authorized
`update-armed-prs.yml` freshness job below keeps native auto-merge moving;
it does not introduce a merge queue or decide runner-saturation policy.

## The metric

"Queue wait" is the earliest actual job `started_at` minus the run attempt's
`run_started_at` (falling back to `created_at` when the run record carries none) — the
wall-clock time a run sat pending before its first job ran. That is the
saturation #304 is about. The numbers come from the GitHub Actions API
(`GET .../actions/workflows/{id}/runs` and `.../runs/{id}/jobs`), never from
anything a workflow prints.

The report also carries a **per-job** view (`per_job`): each started job's own
`started_at` minus its `created_at` (when the job was queued), with overall
p50/p90/max and a `by_runner_pool` breakdown keyed by the job's sorted
`runs-on` labels (falling back to its runner group, then `unknown`). Runner ids
are ephemeral on hosted runners, so pools — not runners — are the unit. The
step summary (rendered by `tools/queue_wait.py --render-summary`) prints the
per-job percentiles and names the pool with the longest single wait.

**Coverage boundary:** the daily job measures `rebuild-rpms.yml` runs that were
triggered directly (schedule, dispatch, push). Canary calls `rebuild-rpms.yml`
via `workflow_call`, and the Actions API attributes those runs to `canary.yml`,
so canary-driven rebuilds are not in the report. Pass `--workflow canary.yml`
too if they need measuring.

Semantics worth pinning (they are unit-tested in `tests/test_queue_wait.py`):

- Only jobs that actually ran count. GitHub can populate `started_at` and
  `created_at` even for skipped jobs; filter `conclusion=skipped` explicitly
  from both run and per-job measurements. Missing timestamps remain gaps.
- A run that never started a job (cancelled before start, or whose jobs could
  not be read) is a **measurement gap** reported as `wait_seconds: null`, never
  a zero wait. `runs_observed` counts it; `runs_measured` does not.
- A partial rerun can return jobs from an earlier attempt. Ignore jobs that
  started before the current attempt when measuring the run; if none remain,
  the run is a gap. A job whose creation time is later than its start is also
  a gap, not evidence of a fast queue.
- Percentiles use linear interpolation (numpy `linear`), so p50/p90 mean the
  same as any dashboard.

## Boundary of autonomy

- The job is **read-only**: `permissions: actions: read`. It lists runs and
  jobs and changes nothing about scheduling.
- The **metric is always produced** (`reports/queue-wait.json`). The **alert
  threshold is 1800s p50** (30 min), the value the maintainer ruling on #304
  chose; the workflow uses it whenever the `QUEUE_WAIT_THRESHOLD` repo variable
  is unset, and the variable still overrides it. Do not change the default
  without a new maintainer ruling. The ruling also settled the mitigation: the
  merge queue (`merge_group` on `canary.yml` and `validate.yml`) is primary and
  there is no priority lane; revisit only if p90 keeps growing. #304 closes
  after two weeks of daily reports under the threshold. `tests/test_queue_wait.py`
  pins the default. The tool exits 1 when p50 exceeds the threshold, which is
  how the daily job alerts — it goes red. Each API call retries 500/502/503/504 and
  connection errors three times (2s, 4s, 8s back-off) so one GitHub blip does
  not lose the daily report; 401, 403, 404 and rate limits are never retried.
  Any Actions API failure that survives that (auth, permissions, rate limit,
  5xx) or a missing token exits 2, so it is never mistaken for the alert.
- Splitting long poles, priority lanes and merge-queue batching are out of scope
  for a contributable PR. When a task asks for one of those, the shippable part
  is the measurement that would prove it works; the policy change stays a
  maintainer decision.

## Per-package runner overrides: plumbing only (#1207 step 5)

`build-stage.yml` can place a package on a non-default runner: a `runner`
label plus a required `runner_reason` in `config/upstream-sources.json`
(shape-validated in `tools/package_inventory.py` like `build_lane`; no
allowlist, because no larger-runner label has been confirmed), carried by
the plan job's matrix `include` into the build job's `runs-on`. The canary
reaches it through `rebuild-rpms.yml`; SRPM-only and import workflows are
unaffected, because they do not build binary packages.

**No package sets `runner`.** Assigning one spends paid larger-runner
minutes, so it waits on the maintainer confirming the spend and the exact
label (asked of @hanthor on #1207, 2026-12-13; option A preferred by
Danathar, option C — accept the long rebuilds — still open). Unset means
`ubuntu-24.04`, exactly as before. Do not assign a package, or name a
label, without that confirmation. The build job's display name is pinned
to `build (<package>)` because `tools/canary.py` parses build job names;
a matrix `include` would otherwise rename jobs to include the runner.

## Unattended landing with strict freshness

Arm GitHub's **native auto-merge** on a PR to land it unattended: Hive, a
Renovate rule with platform automerge enabled, or a maintainer can do this.
Merely opening a PR does not arm it. Required checks, reviews and the strict
up-to-date rule still apply; this automation does not bypass or relax them.

`.github/workflows/update-armed-prs.yml` runs on every push to `main`, manual
dispatch on `main`, and at minutes 17 and 47 each hour. It paginates open PRs
targeting `main` and requests a **merge update**, never a rebase, only when
native auto-merge is armed and `mergeStateStatus` is `BEHIND`. It skips drafts,
`hold`, `do-not-merge` and `do-not-merge/*` labels, conflicted (`DIRTY`) PRs
and other merge states. The fallback schedule catches auto-merge armed after
the last push and mergeability still `UNKNOWN` when a push run inspected it.
A newer run cancels its predecessor in a repository-wide concurrency group.

Updates use a mergeraptor App installation token, not `GITHUB_TOKEN`: App
updates trigger PR CI, whereas `GITHUB_TOKEN` updates suppress that event.
The organization must expose `MERGERAPTOR_APP_ID` and
`MERGERAPTOR_PRIVATE_KEY` to this repository and install the App with contents
and pull-request write access. The workflow requests only those permissions,
explicitly scopes the token to this repository (no organization-wide
`owner`), leaves the job's `GITHUB_TOKEN` permissions empty, and lets the
pinned token action revoke the token afterward. Only trusted main triggers
can mint it; there is **no checkout or execution of PR code**, and PR metadata
is handled as data by inline code, not interpolated into a shell command.

The update API receives the observed head SHA, so an intervening author push
rejects the stale request. One PR's update failure, including a fork that
disallows maintainer edits, is recorded in the job summary without blocking
other PRs. Discovery/authentication failure still fails the job. Conflicts,
fork access and persistent update failures need the author or Hive to resolve;
this job neither resolves conflicts nor arms auto-merge or merges a PR.
Strict freshness stays on. Behavioral coverage lives in
`tests/test_update_armed_prs.py`, which executes the workflow body against a
fake API client without using live credentials.

## Trusted producer handoff to required PR checks

`refresh-buildroot.yml` creates and updates `chore/buildroot-mirror` with the
same repository-scoped mergeraptor App, requesting only contents and
pull-request write access. Its job accepts only this organization's default
`main` ref, including for manual dispatch: a dispatch on another ref must
skip before checkout, mirror publication or credential minting. Checkout is
of trusted main only, never a fork or PR head, with persisted Git credentials
disabled. The pinned token action revokes its token at job completion.
The PR commit is restricted to `config/buildroot-image` and
`config/buildroot-lock.json`; publishing the mirror still uses the workflow's
separate package-write `GITHUB_TOKEN`.

App-authenticated PR creation and updates hand off to the normal
`pull_request` workflows. This is required for the real **Canary**, **Unit
tests** and **Runtime contract** checks, not merely a successful workflow
whose job happens to be called `validate`.

`import-rawhide-package.yml` opens its `import/rawhide-<package>` PR the same
way: its `propose` job runs only on this organization's `main`, its workflow
token only reads, and the mergeraptor App token (contents and pull-request
write) opens the PR, so the normal checks run on its exact head and the hive
sees a trusted bot author. Neither caller dispatches `bot-pr-validate.yml` any
more. The listener still exists with its exact-head, same-repository,
bot-author trust checks; it performs static validation, not equivalent
runtime acceptance. While it exists, keep both the
Python trust guard and the failure-report shell guard restricted to
`import/rawhide-*`; `chore/buildroot-mirror` belongs to the App-created PR
path and must be rejected even with otherwise matching bot PR metadata.
Cover both guards in `tests/test_bot_pr_trust.py` when changing this boundary.
Do not fabricate required statuses, weaken checks, grant auto-merge
permissions or remove a hold to compensate for missing PR events.

For a publication-free smoke check, inspect the workflow with `actionlint`
and run `tests/test_buildroot_sharing.py` and `tests/test_bot_pr_trust.py`.
Do not dispatch refresh merely to test this handoff: it publishes an image
and may update a PR. On the next authorized scheduled refresh, inspect the
exact resulting head's normal PR workflow jobs and required contexts;
`action_required` with no jobs is not successful acceptance. Current-base
freshness and Canary's real runtime verdict remain prerequisites for landing.

## Validating a change here

- `just check` (factory contract + workflow quoting + runtime contract + tests)
  and `just test` before every commit.
- `actionlint` on any workflow touched — CI runs it.
- Action references stay SHA-pinned; floating tags fail pre-commit.
