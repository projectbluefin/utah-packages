---
name: konflux-issue-filer
description: >-
  File, dedupe, reopen, escalate, and auto-close Hive-ready Konflux build
  failure issues from CronJob status snapshots without flooding Hive or
  self-granting approval on ambiguous failures.
metadata:
  type: procedure
---

# Konflux Issue Filer

`tools/konflux_issue_filer.py` turns a Konflux CronJob status snapshot
(`KONFLUX_STATUS_FILE` JSON schema) into Hive-ready GitHub issues in
`projectbluefin/utah-packages` (issue #1543, design in #1538, upgraded from the
`tuna-os/ci#37` reference prototype).

## Failure classes and label routing

Only real package build failures are filed (`FILEABLE_CLASSES = {"build", "lock", "oom"}`).
Transient and infrastructure failures (`infra` such as exit 255 / DiskPressure /
evictions, `fetch`/clone, `push`, and `other`) are always skipped.

| Class | Labels applied | Rationale |
| --- | --- | --- |
| `build` (initial or 1st repeat) | `konflux`, `build-failure`, `approved-direction` | Fixing a red package build needs no direction debate; Hive can claim it immediately. |
| `lock`, `oom` | `konflux`, `build-failure`, `needs-human` | Ambiguous — may be Hummingbird CDN, mirror, or cluster memory pressure. Never self-grant `approved-direction` until pod logs confirm a recipe bug. |
| Any class on 2nd+ repeat after fix | `konflux`, `build-failure`, `needs-human` (and removes `approved-direction`) | Repeated failures after previous closes mean automated retries are not holding; escalate to a human. |

## Enriched Hive-ready body

Every filed issue carries:

- HTML dedupe markers `<!-- konflux-failure: <pkg>:<class> -->` (preserving
  compatibility with issues #1538–#1540) and `<!-- konflux-run: <name> -->`.
- The resolved spec path (`packages/<pkg>/<pkg>.spec`, with single-spec
  fallback for exceptions like `packages/malcontent-bootstrap/malcontent.spec`).
- PipelineRun metadata (`name`, `namespace`, `cluster`, timestamps, `cause`).
- The tail log excerpt (up to 3000 chars) from the CronJob snapshot's
  `log_excerpt` (or `pod_log`/`logs`), falling back to `cause` with an explicit
  note when no pod log was captured. Backtick fences scale dynamically so log
  content containing triple backticks cannot break Markdown rendering.
- Acceptance criteria: Konflux green, `just check` and `just test`, skill
  update per [`AGENTS.md`](../../AGENTS.md) with
  [`.agents/skills/build-failure-triage/SKILL.md`](../../.agents/skills/build-failure-triage/SKILL.md),
  Conventional Commits title and required trailers, and merge via normal Hive
  trust tiers.
- Retrigger instruction (`/test <pkg>` on the production package PR once
  Pipelines-as-Code watches `projectbluefin/utah-packages`) and auto-close note.

## Guardrails

- **Dry-run default:** Running without `--apply` never mutates GitHub. Pass
  `--live-state` (read-only) or `--existing-issues <file>` to preview dedupe,
  reopen, escalation, and concurrency decisions before applying.
- **Volume cap (`--cap`, default 10):** Bounds new creates plus reopens per run.
  Overflow is recorded in `skipped` with `reason: "over-cap"`.
- **Concurrent claimed cap (`--max-claimed`, default 3):** Counts open `konflux`
  issues that carry an active claim label (`stage/020-claimed`,
  `stage/030-pr-in-progress`, `hive/in-progress`, or `hive/claimed-by-*`) **plus**
  already-open unclaimed `konflux` + `build-failure` + `approved-direction`
  issues waiting for Hive's next sweep. Counting both prevents CronJob ticks
  faster than Hive's ~16-minute claim window from queueing more than 3
  concurrent claimable issues. `needs-human` issues are parked on humans and do
  not consume Hive claim slots.
- **Per-run idempotency:** Existing open issues receive a "Still failing"
  comment only when the PipelineRun name changes (checked against both
  `<!-- konflux-run: ... -->` and the legacy `PipelineRun:` line). Closed
  issues are never reopened on an already-recorded PipelineRun.
- **Repeat-after-fix lifecycle:** A new failure matching a closed issue reopens
  it with `<!-- konflux-repeat: N -->` **only** when the latest close came from
  the filer's own auto-close (`<!-- konflux-resolved: <run> -->` present after
  any prior `<!-- konflux-repeat: N -->`, `stateReason != NOT_PLANNED`, and the
  resolved-marker comment's `createdAt` matches `closedAt` within the
  `gh issue close --comment` window). Issues closed manually by a maintainer
  (including a manual reopen + manual close after an earlier auto-close, or
  closing as not planned) are skipped and never reopened. Repeat #1 keeps
  `approved-direction` for `build` only when the closed issue still carries
  `approved-direction` (and not `needs-human`); if a maintainer stripped
  `approved-direction`, reopening routes to `needs-human` instead of
  re-granting it. Repeat #2 or higher always escalates to `needs-human` and
  removes `approved-direction`.
- **Auto-close and no-flap:** Latest run per component (by `started_at`) wins.
  `Succeeded` closes all open failure issues for that component with
  `<!-- konflux-resolved: <run> -->`; `Running`/`Pending` runs do nothing.
- **No merge or publish authority:** The filer never merges PRs, adds `lgtm`,
  or publishes to GHCR. Merge stays governed by normal Hive trust tiers.

## Verification

```sh
python3 tools/konflux_issue_filer.py --snapshot /path/to/snapshot.json
python3 tools/konflux_issue_filer.py --snapshot /path/to/snapshot.json --live-state
python3 -m unittest tests/test_konflux_issue_filer.py -v
python3 -m pytest tests/test_konflux_issue_filer.py -q
```

Tests in `tests/` must stay stdlib-only (`unittest`, no `pytest` import) because
`rebuild-rpms.yml` (`Canary (read-only)` `prepare` jobs) runs
`python3 -m unittest discover -s tests -v` without installing `pytest`.
