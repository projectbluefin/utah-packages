#!/usr/bin/env python3
"""Surface Konflux build failures as Hive-ready, deduped GitHub issues.

Upgrades the prototype filer from ``tuna-os/ci#37`` for ``projectbluefin/utah-packages``
(issue #1543, design in #1538):

- Enriched Hive-ready issue body: spec path (``packages/<pkg>/<pkg>.spec``),
  failure class, PipelineRun metadata, real pod log excerpt from the CronJob
  snapshot, acceptance criteria (Konflux green, ``just check``/``just test``,
  and ``AGENTS.md`` skill update), and ``/test <pkg>`` retrigger guidance for
  the production package PR.
- Strict label routing: ``konflux`` + ``build-failure`` + ``approved-direction``
  for the ``build`` class only; ambiguous classes (``lock``, ``oom``) route to
  ``needs-human`` and never self-grant ``approved-direction``.
- Guardrails:
  - Only real build failures (``build``, ``lock``, ``oom``) are filed;
    ``infra`` (exit 255, evictions, DiskPressure), ``fetch``/clone, ``push``,
    and ``other`` are skipped.
  - Per-run volume cap (default 10).
  - Concurrent claimed/in-flight ``konflux`` issue cap (default 3) so Hive is
    not flooded across CronJob ticks.
  - Repeat-after-fix reopen via HTML marker comment (``<!-- konflux-repeat: N -->``);
    the 2nd repeat escalates to ``needs-human`` and removes ``approved-direction``.
  - Per-PipelineRun dedupe marker (``<!-- konflux-run: <name> -->``) prevents
    duplicate comments or reopening an issue on an already-recorded run.
  - Auto-close when the component's latest run succeeds; running/pending runs
    do not flap existing issues.
  - Dry-run is the default; ``--apply`` is required to mutate GitHub.

Merge authority stays with normal Hive trust tiers and human review; this tool
never merges PRs, grants ``lgtm``/``approved``, or publishes artifacts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_REPO = "projectbluefin/utah-packages"
DEFAULT_NAMESPACE = "default-tenant"
DEFAULT_CLUSTER = "karnataka"
TRACKING_ISSUE = "#1481"

KONFLUX_LABEL = "konflux"
BUILD_FAILURE_LABEL = "build-failure"
APPROVED_DIRECTION_LABEL = "approved-direction"
NEEDS_HUMAN_LABEL = "needs-human"

FILEABLE_CLASSES = frozenset({"build", "lock", "oom"})
AUTO_APPROVED_CLASSES = frozenset({"build"})
AMBIGUOUS_CLASSES = frozenset({"lock", "oom"})

CAP_DEFAULT = 10
MAX_CLAIMED_DEFAULT = 3
REPEAT_ESCALATION_THRESHOLD = 2
AUTO_CLOSE_MAX_SKEW_SECONDS = 30
AUTO_CLOSE_NEGATIVE_SKEW_SECONDS = 5
MAX_LOG_EXCERPT_CHARS = 3000
MAX_COMMENT_EXCERPT_CHARS = 2000

CLAIMED_LABELS = frozenset(
    {
        "stage/020-claimed",
        "stage/030-pr-in-progress",
        "hive/in-progress",
    }
)
CLAIMED_LABEL_PREFIX = "hive/claimed-by-"

LABEL_SPECS: tuple[tuple[str, str, str], ...] = (
    (KONFLUX_LABEL, "5319e7", "Konflux build infrastructure"),
    (BUILD_FAILURE_LABEL, "d73a4a", "Package build failure on Konflux"),
    (APPROVED_DIRECTION_LABEL, "0e8a16", "Direction pre-approved for automated fixes"),
    (NEEDS_HUMAN_LABEL, "fbca04", "Requires human triage or decision"),
)

_OOM_RE = re.compile(
    r"(?<![a-z0-9])(?:oom(?:[\s_-]?killed)?|out[\s_-]of[\s_-]memory)(?![a-z0-9])"
)
_INFRA_RE = re.compile(
    r"(?<![a-z0-9])(?:disk[\s_-]?pressure|evict(?:ed|ion)?|unknown|node[\s_-]?pressure|killed)(?![a-z0-9])"
)
_EXIT_255_RE = re.compile(
    r"(?:\b(?:exit(?:ed)?(?:\s+with)?(?:\s+(?:code|status))?|code|status)\s*255\b|\bexit255\b)"
)
_LOCK_RE = re.compile(r"(?<![a-z0-9])lock(?:ed|s|file)?(?![a-z0-9])")
_EXIT_30_RE = re.compile(
    r"(?:\bexit(?:ed)?(?:\s+with)?(?:\s+(?:code|status))?\s*30\b|\bexit30\b)"
)
_FETCH_RE = re.compile(
    r"(?<![a-z0-9])(?:(?:pre)?fetch(?:ed|ing)?|clon(?:e[ds]?|ing))(?![a-z0-9])"
)
_PUSH_RE = re.compile(r"(?<![a-z0-9])push(?:ed|ing)?(?![a-z0-9])")
_BUILD_RE = re.compile(r"(?<![a-z0-9])(?:rpm|re)?build(?:s|ing|er|ah)?(?![a-z0-9])")
_EXIT_1_RE = re.compile(
    r"(?:\bexit(?:ed)?(?:\s+with)?(?:\s+(?:code|status))?\s*1\b|\bexit1\b)"
)
_REPEAT_MARKER_RE = re.compile(r"<!--\s*konflux-repeat:\s*(\d+)\s*-->")
_RESOLVED_MARKER_RE = re.compile(r"<!--\s*konflux-resolved:\s*\S+\s*-->")
_BACKTICK_RUN_RE = re.compile(r"`+")


def marker(pkg: str, cls: str) -> str:
    """Return the issue-body dedupe marker for a package and failure class."""
    return f"<!-- konflux-failure: {pkg}:{cls} -->"


def run_marker(run_name: str) -> str:
    """Return the HTML marker recording a specific PipelineRun name."""
    return f"<!-- konflux-run: {run_name} -->"


def repeat_marker(count: int) -> str:
    """Return the HTML marker recording the Nth repeat failure after a close."""
    return f"<!-- konflux-repeat: {count} -->"


def resolved_marker(run_name: str) -> str:
    """Return the HTML marker recording the PipelineRun that auto-closed an issue."""
    return f"<!-- konflux-resolved: {run_name} -->"


def classify(cause: str | None) -> str:
    """Classify a Konflux failure cause into a filing bucket."""
    c = (cause or "").lower()
    if _OOM_RE.search(c):
        return "oom"
    if _INFRA_RE.search(c) or _EXIT_255_RE.search(c):
        return "infra"
    if _EXIT_30_RE.search(c) or _LOCK_RE.search(c):
        return "lock"
    if _FETCH_RE.search(c):
        return "fetch"
    if _PUSH_RE.search(c):
        return "push"
    if _BUILD_RE.search(c) or _EXIT_1_RE.search(c):
        return "build"
    return "other"


def labels_for_failure(cls: str, *, repeat_count: int = 0) -> list[str]:
    """Return labels for a failure class and repeat count.

    ``approved-direction`` is granted strictly for ``build`` failures below the
    repeat escalation threshold. Ambiguous classes (``lock``, ``oom``) and
    2nd+ repeats always route to ``needs-human`` instead.
    """
    if repeat_count >= REPEAT_ESCALATION_THRESHOLD:
        return [KONFLUX_LABEL, BUILD_FAILURE_LABEL, NEEDS_HUMAN_LABEL]
    if cls in AUTO_APPROVED_CLASSES:
        return [KONFLUX_LABEL, BUILD_FAILURE_LABEL, APPROVED_DIRECTION_LABEL]
    return [KONFLUX_LABEL, BUILD_FAILURE_LABEL, NEEDS_HUMAN_LABEL]


def spec_path_for(pkg: str, repo_root: Path | None = None) -> str:
    """Resolve ``packages/<pkg>/<pkg>.spec`` (or single spec in ``packages/<pkg>``)."""
    if not pkg or "/" in pkg or "\\" in pkg or pkg in {".", ".."}:
        raise ValueError(f"invalid package name: {pkg!r}")
    canonical = f"packages/{pkg}/{pkg}.spec"
    if repo_root is not None:
        pkg_dir = repo_root / "packages" / pkg
        if (pkg_dir / f"{pkg}.spec").is_file():
            return canonical
        if pkg_dir.is_dir():
            specs = sorted(pkg_dir.glob("*.spec"))
            if len(specs) == 1:
                return f"packages/{pkg}/{specs[0].name}"
    return canonical


def extract_log_excerpt(
    run: dict[str, Any], *, max_chars: int = MAX_LOG_EXCERPT_CHARS
) -> tuple[str, bool]:
    """Extract a bounded tail log excerpt from a snapshot run entry.

    Returns ``(excerpt, has_real_log)``. Prefers real pod log fields captured by
    the CronJob snapshot (``log_excerpt``, ``pod_log``, ``logs``) and falls back
    to the Tekton status ``cause`` when no pod log is present.
    """
    raw: Any = None
    for key in ("log_excerpt", "pod_log", "logs"):
        val = run.get(key)
        if val is not None:
            raw = val
            break

    if isinstance(raw, list):
        text = "\n".join(str(line) for line in raw).strip()
    elif raw is not None:
        text = str(raw).strip()
    else:
        text = ""

    if text:
        if len(text) > max_chars:
            tail = text[-max_chars:]
            newline = tail.find("\n")
            if 0 < newline < min(120, max_chars // 4):
                tail = tail[newline + 1 :]
            return tail, True
        return text, True

    fallback = str(run.get("cause") or "(no log excerpt captured)").strip()
    if not fallback:
        fallback = "(no log excerpt captured)"
    return fallback[-max_chars:], False


def _code_fence(text: str) -> str:
    """Return a backtick fence guaranteed not to collide with content."""
    longest = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(text)), default=0)
    return "`" * max(3, longest + 1)


def _issue_label_names(issue: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for label in issue.get("labels") or []:
        if isinstance(label, str):
            names.add(label)
        elif isinstance(label, dict) and label.get("name"):
            names.add(str(label["name"]))
    return names


def _parse_iso_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 UTC/offset timestamp string, or return None if invalid."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _issue_comments(issue: dict[str, Any]) -> list[tuple[str, str | None]]:
    """Return ``(body, createdAt)`` pairs for each comment on ``issue``."""
    items: list[tuple[str, str | None]] = []
    for comment in issue.get("comments") or []:
        if isinstance(comment, str):
            items.append((comment, None))
        elif isinstance(comment, dict) and comment.get("body") is not None:
            created = comment.get("createdAt")
            items.append(
                (str(comment["body"]), str(created) if created is not None else None)
            )
    return items


def _issue_comment_bodies(issue: dict[str, Any]) -> list[str]:
    return [body for body, _ in _issue_comments(issue)]


def is_claimed_issue(issue: dict[str, Any]) -> bool:
    """Return True when an issue carries an active Hive claim label."""
    labels = _issue_label_names(issue)
    return any(
        name in CLAIMED_LABELS or name.startswith(CLAIMED_LABEL_PREFIX)
        for name in labels
    )


def is_open_claimable_konflux_issue(issue: dict[str, Any]) -> bool:
    """Return True for an open, unclaimed Konflux failure issue awaiting Hive claim."""
    if str(issue.get("state") or "OPEN").upper() != "OPEN":
        return False
    labels = _issue_label_names(issue)
    if is_claimed_issue(issue):
        return False
    return (
        KONFLUX_LABEL in labels
        and BUILD_FAILURE_LABEL in labels
        and APPROVED_DIRECTION_LABEL in labels
        and NEEDS_HUMAN_LABEL not in labels
    )


def count_in_flight_konflux_issues(
    issues: Sequence[dict[str, Any]],
) -> tuple[int, int]:
    """Count open Konflux issues that are claimed or queued for Hive claim.

    Returns ``(claimed_count, queued_claimable_count)``. Counting both avoids
    exceeding ``max_claimed`` across rapid CronJob ticks before Hive's claim
    sweep picks up freshly filed issues.
    """
    claimed = 0
    queued = 0
    for issue in issues:
        if str(issue.get("state") or "OPEN").upper() != "OPEN":
            continue
        labels = _issue_label_names(issue)
        if KONFLUX_LABEL not in labels:
            continue
        if is_claimed_issue(issue):
            claimed += 1
        elif is_open_claimable_konflux_issue(issue):
            queued += 1
    return claimed, queued


def count_prior_repeats(closed_issues: Sequence[dict[str, Any]]) -> int:
    """Count prior repeat-after-fix occurrences across closed matching issues."""
    if not closed_issues:
        return 0
    newest = max(closed_issues, key=lambda item: int(item.get("number") or 0))
    marker_hits = 0
    max_num = 0
    for body in _issue_comment_bodies(newest):
        for match in _REPEAT_MARKER_RE.finditer(body):
            marker_hits += 1
            max_num = max(max_num, int(match.group(1)))
    repeats_in_newest = max(marker_hits, max_num)
    extra_closed = max(0, len(closed_issues) - 1)
    return repeats_in_newest + extra_closed


def issue_has_run(issue: dict[str, Any], run_name: str) -> bool:
    """Return True if ``run_name`` was already recorded on ``issue``."""
    if not run_name:
        return False
    rm = run_marker(run_name)
    legacy_tokens = (f"PipelineRun: `{run_name}`", f"PipelineRun `{run_name}`")
    texts = [str(issue.get("body") or ""), *_issue_comment_bodies(issue)]
    for text in texts:
        if rm in text or any(tok in text for tok in legacy_tokens):
            return True
    return False


def issue_was_auto_closed(issue: dict[str, Any]) -> bool:
    """Return True only when the issue's latest close came from filer auto-close.

    Requires ``stateReason`` not to be ``NOT_PLANNED``, a trailing
    ``<!-- konflux-resolved: <run> -->`` comment with no subsequent
    ``<!-- konflux-repeat: N -->`` reopen comment after it, and that comment's
    ``createdAt`` timestamp to match the issue's ``closedAt`` timestamp within
    the ``gh issue close --comment`` window (so a manual reopen and manual
    close after an earlier auto-close does not still count as auto-closed).
    """
    if str(issue.get("stateReason") or "").upper() == "NOT_PLANNED":
        return False
    closed_at = _parse_iso_timestamp(issue.get("closedAt"))
    if closed_at is None:
        return False
    last_resolved_idx = -1
    last_resolved_created_at: str | None = None
    last_repeat_idx = -1
    for idx, (body, created_at) in enumerate(_issue_comments(issue)):
        if _RESOLVED_MARKER_RE.search(body):
            last_resolved_idx = idx
            last_resolved_created_at = created_at
        if _REPEAT_MARKER_RE.search(body):
            last_repeat_idx = idx
    if last_resolved_idx < 0 or last_resolved_idx <= last_repeat_idx:
        return False
    resolved_at = _parse_iso_timestamp(last_resolved_created_at)
    if resolved_at is None:
        return False
    delta = (closed_at - resolved_at).total_seconds()
    return -AUTO_CLOSE_NEGATIVE_SKEW_SECONDS <= delta <= AUTO_CLOSE_MAX_SKEW_SECONDS


def latest_per_component(snap: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return the latest PipelineRun per component (by ``started_at``)."""
    latest: dict[str, dict[str, Any]] = {}
    for run in snap.get("pipelineruns") or []:
        component = run["component"]
        if component not in latest or (run.get("started_at") or "") >= (
            latest[component].get("started_at") or ""
        ):
            latest[component] = run
    return latest


def issue_title(failure: dict[str, Any]) -> str:
    """Return the standardized Konflux failure issue title."""
    return f"Konflux build failure: {failure['package']} ({failure['class']})"


def issue_body(
    failure: dict[str, Any],
    *,
    repo: str = DEFAULT_REPO,
    repo_root: Path | None = None,
    retrigger_target: str | None = None,
    snapshot_generated_at: str | None = None,
) -> str:
    """Render a Hive-ready issue body for a Konflux build failure."""
    pkg = failure["package"]
    cls = failure["class"]
    run = failure["run"]
    run_name = str(run.get("name") or "unknown")
    namespace = str(run.get("namespace") or os.environ.get("KONFLUX_NAMESPACE", DEFAULT_NAMESPACE))
    cluster = str(run.get("cluster") or os.environ.get("KONFLUX_CLUSTER", DEFAULT_CLUSTER))
    spec_path = failure.get("spec_path") or spec_path_for(pkg, repo_root=repo_root)
    excerpt, has_real_log = extract_log_excerpt(run, max_chars=MAX_LOG_EXCERPT_CHARS)
    fence = _code_fence(excerpt)

    if cls in AUTO_APPROVED_CLASSES:
        routing_note = (
            f"pre-approved package build failure (`{APPROVED_DIRECTION_LABEL}`); "
            "ready for Hive claim"
        )
    else:
        routing_note = (
            f"ambiguous class (`{NEEDS_HUMAN_LABEL}`); may be infra or cluster "
            "pressure — confirm from pod logs before approving a recipe change"
        )

    if has_real_log:
        snap_suffix = f" ({snapshot_generated_at})" if snapshot_generated_at else ""
        log_intro = f"Pod log excerpt captured from CronJob snapshot{snap_suffix}:"
    else:
        log_intro = (
            "No pod log excerpt was captured in the CronJob snapshot "
            "(showing Tekton status cause instead):"
        )

    target = run.get("pr_url") or retrigger_target
    if target:
        retrigger_line = f"comment `/test {pkg}` on {target}."
    else:
        retrigger_line = (
            f"comment `/test {pkg}` on the package PR in `{repo}` once "
            "Pipelines-as-Code watches this repository (until then, verification "
            "is auto-close on the next green Konflux cohort)."
        )

    return f"""{marker(pkg, cls)}
{run_marker(run_name)}

Konflux failed to build **{pkg}** (failure class: `{cls}`).
Filed automatically from the Konflux CronJob status snapshot; infra and transient failures (`infra`, `fetch`, `push`) are not filed.
Tracking: {TRACKING_ISSUE}.

### Build context

- Spec: `{spec_path}`
- Failure class: `{cls}` — {routing_note}
- PipelineRun: `{run_name}` (namespace `{namespace}`, {cluster})
- Started: {run.get('started_at') or 'n/a'} | Finished: {run.get('finished_at') or 'n/a'}
- Cause: {run.get('cause') or 'n/a'}

### Log excerpt

{log_intro}

{fence}
{excerpt}
{fence}

### Acceptance criteria

- [ ] `{pkg}` builds green on Konflux (verified via `/test {pkg}` on the package PR once Pipelines-as-Code watches `{repo}`, or auto-closed on the next green Konflux cohort).
- [ ] `just check` and `just test` pass locally and in CI.
- [ ] Update the relevant skill file per `AGENTS.md` (load `.agents/skills/build-failure-triage/SKILL.md` while triaging and ship the skill update in the same PR).
- [ ] Fix PR references this issue, uses a Conventional Commits title, and carries the required commit trailers per `AGENTS.md` (merge follows normal Hive trust tiers).

### Retrigger & auto-close

- Retrigger: {retrigger_line}
- Auto-close: this issue auto-closes when `{pkg}` next succeeds on Konflux.
"""


def still_failing_comment(failure: dict[str, Any]) -> str:
    """Render an update comment when an already-open issue fails on a new run."""
    run = failure["run"]
    run_name = str(run.get("name") or "unknown")
    excerpt, _ = extract_log_excerpt(run, max_chars=MAX_COMMENT_EXCERPT_CHARS)
    fence = _code_fence(excerpt)
    return (
        f"{run_marker(run_name)}\n\n"
        f"Still failing: PipelineRun `{run_name}` finished {run.get('finished_at') or 'n/a'}.\n\n"
        f"{fence}\n{excerpt}\n{fence}\n"
    )


def reopen_comment(
    failure: dict[str, Any],
    *,
    repeat_count: int,
    escalated: bool,
    approval_withheld: bool = False,
    repo_root: Path | None = None,
    snapshot_generated_at: str | None = None,
) -> str:
    """Render a reopen comment with repeat marker and optional escalation note."""
    pkg = failure["package"]
    cls = failure["class"]
    run = failure["run"]
    run_name = str(run.get("name") or "unknown")
    namespace = str(run.get("namespace") or os.environ.get("KONFLUX_NAMESPACE", DEFAULT_NAMESPACE))
    cluster = str(run.get("cluster") or os.environ.get("KONFLUX_CLUSTER", DEFAULT_CLUSTER))
    spec_path = failure.get("spec_path") or spec_path_for(pkg, repo_root=repo_root)
    excerpt, has_real_log = extract_log_excerpt(run, max_chars=MAX_COMMENT_EXCERPT_CHARS)
    fence = _code_fence(excerpt)

    escalation_line = ""
    if escalated:
        escalation_line = (
            f"\nEscalating to `{NEEDS_HUMAN_LABEL}` and removing `{APPROVED_DIRECTION_LABEL}` "
            f"(repeat #{repeat_count} >= {REPEAT_ESCALATION_THRESHOLD}); human triage required.\n"
        )
    elif approval_withheld:
        escalation_line = (
            f"\nRouting to `{NEEDS_HUMAN_LABEL}` without re-adding `{APPROVED_DIRECTION_LABEL}` "
            "because the closed issue did not retain `approved-direction`.\n"
        )

    snap_note = f" (snapshot {snapshot_generated_at})" if (has_real_log and snapshot_generated_at) else ""
    return (
        f"{repeat_marker(repeat_count)}\n"
        f"{run_marker(run_name)}\n\n"
        f"Repeat failure #{repeat_count} after previous close/fix: **{pkg}** failed again "
        f"on Konflux (class: `{cls}`).{escalation_line}\n"
        f"- Spec: `{spec_path}`\n"
        f"- PipelineRun: `{run_name}` (namespace `{namespace}`, {cluster})\n"
        f"- Started: {run.get('started_at') or 'n/a'} | Finished: {run.get('finished_at') or 'n/a'}\n"
        f"- Cause: {run.get('cause') or 'n/a'}\n\n"
        f"Log excerpt{snap_note}:\n\n"
        f"{fence}\n{excerpt}\n{fence}\n"
    )


def auto_close_comment(pkg: str, run: dict[str, Any]) -> str:
    """Render the auto-close comment when a component succeeds on Konflux."""
    run_name = str(run.get("name") or "unknown")
    return (
        f"{resolved_marker(run_name)}\n\n"
        f"`{pkg}` succeeded on Konflux (PipelineRun `{run_name}`); auto-closing. "
        "If it fails again after a fix, this issue will reopen via marker comment "
        f"(and a 2nd repeat escalates to `{NEEDS_HUMAN_LABEL}`)."
    )


def plan(
    snap: dict[str, Any],
    *,
    cap: int = CAP_DEFAULT,
    max_claimed: int | None = MAX_CLAIMED_DEFAULT,
    existing_issues: Sequence[dict[str, Any]] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compute filing, reopen, update, close, and skip actions with no I/O.

    When ``existing_issues`` is ``None`` (offline dry-run), every fileable
    failure is planned as a ``create`` subject to ``cap`` and ``max_claimed``,
    and every succeeded component is listed in ``to_close``.

    When ``existing_issues`` is provided, existing open/closed issues matching
    ``<!-- konflux-failure: <pkg>:<class> -->`` drive dedupe, per-run
    idempotency, repeat-after-fix reopening, 2nd-repeat escalation to
    ``needs-human``, and concurrent claimed/in-flight ``konflux`` capping.
    """
    issues = list(existing_issues) if existing_issues is not None else []
    claimed_count, queued_count = count_in_flight_konflux_issues(issues)
    in_flight_claimable = claimed_count + queued_count

    open_by_marker: dict[str, list[dict[str, Any]]] = {}
    closed_by_marker: dict[str, list[dict[str, Any]]] = {}
    for issue in issues:
        body = str(issue.get("body") or "")
        state = str(issue.get("state") or "OPEN").upper()
        target = open_by_marker if state == "OPEN" else closed_by_marker
        for m in re.finditer(r"<!--\s*konflux-failure:\s*([^\s:]+):([^\s]+)\s*-->", body):
            key = f"{m.group(1)}:{m.group(2)}"
            target.setdefault(key, []).append(issue)

    to_create: list[dict[str, Any]] = []
    to_reopen: list[dict[str, Any]] = []
    to_comment: list[dict[str, Any]] = []
    to_close: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    admitted_count = 0

    for pkg, run in sorted(latest_per_component(snap).items()):
        reason = run.get("reason")
        if reason == "Succeeded":
            if existing_issues is None:
                to_close.append({"package": pkg, "run": run})
            else:
                for cls in sorted(FILEABLE_CLASSES):
                    for issue in open_by_marker.get(f"{pkg}:{cls}", []):
                        to_close.append(
                            {
                                "package": pkg,
                                "class": cls,
                                "issue_number": issue["number"],
                                "run": run,
                            }
                        )
            continue

        if reason != "Failed":
            continue

        cls = classify(run.get("cause"))
        if cls not in FILEABLE_CLASSES:
            skipped.append({"package": pkg, "class": cls, "reason": "non-fileable"})
            continue

        spec_path = spec_path_for(pkg, repo_root=repo_root)
        run_name = str(run.get("name") or "")
        key = f"{pkg}:{cls}"

        open_matches = open_by_marker.get(key, [])
        if open_matches:
            newest_open = max(open_matches, key=lambda item: int(item.get("number") or 0))
            if issue_has_run(newest_open, run_name):
                unchanged.append(
                    {
                        "package": pkg,
                        "class": cls,
                        "issue_number": newest_open["number"],
                        "reason": "run-already-recorded",
                    }
                )
            else:
                to_comment.append(
                    {
                        "action": "comment",
                        "package": pkg,
                        "class": cls,
                        "spec_path": spec_path,
                        "issue_number": newest_open["number"],
                        "run": run,
                    }
                )
            continue

        closed_matches = closed_by_marker.get(key, [])
        if closed_matches:
            newest_closed = max(closed_matches, key=lambda item: int(item.get("number") or 0))
            if issue_has_run(newest_closed, run_name):
                unchanged.append(
                    {
                        "package": pkg,
                        "class": cls,
                        "issue_number": newest_closed["number"],
                        "reason": "closed-run-already-recorded",
                    }
                )
                continue

            if not issue_was_auto_closed(newest_closed):
                skip_reason = (
                    "closed-not-planned"
                    if str(newest_closed.get("stateReason") or "").upper() == "NOT_PLANNED"
                    else "closed-without-resolved-marker"
                )
                skipped.append(
                    {
                        "package": pkg,
                        "class": cls,
                        "issue_number": newest_closed["number"],
                        "reason": skip_reason,
                    }
                )
                continue

            existing_labels = _issue_label_names(newest_closed)
            repeat_count = count_prior_repeats(closed_matches) + 1
            escalated = repeat_count >= REPEAT_ESCALATION_THRESHOLD
            labels = labels_for_failure(cls, repeat_count=repeat_count)
            approval_withheld = False
            if APPROVED_DIRECTION_LABEL in labels and (
                NEEDS_HUMAN_LABEL in existing_labels
                or APPROVED_DIRECTION_LABEL not in existing_labels
            ):
                labels = [KONFLUX_LABEL, BUILD_FAILURE_LABEL, NEEDS_HUMAN_LABEL]
                approval_withheld = True
            claimable = APPROVED_DIRECTION_LABEL in labels and NEEDS_HUMAN_LABEL not in labels

            if admitted_count >= cap:
                skipped.append({"package": pkg, "class": cls, "reason": "over-cap"})
                continue
            if claimable and max_claimed is not None and in_flight_claimable >= max_claimed:
                skipped.append({"package": pkg, "class": cls, "reason": "max-claimed"})
                continue

            remove_labels = (
                [APPROVED_DIRECTION_LABEL]
                if (escalated or approval_withheld) and APPROVED_DIRECTION_LABEL in existing_labels
                else []
            )
            to_reopen.append(
                {
                    "action": "reopen",
                    "package": pkg,
                    "class": cls,
                    "spec_path": spec_path,
                    "issue_number": newest_closed["number"],
                    "repeat_count": repeat_count,
                    "escalated": escalated,
                    "approval_withheld": approval_withheld,
                    "labels": labels,
                    "remove_labels": remove_labels,
                    "run": run,
                }
            )
            admitted_count += 1
            if claimable:
                in_flight_claimable += 1
            continue

        labels = labels_for_failure(cls, repeat_count=0)
        claimable = APPROVED_DIRECTION_LABEL in labels and NEEDS_HUMAN_LABEL not in labels

        if admitted_count >= cap:
            skipped.append({"package": pkg, "class": cls, "reason": "over-cap"})
            continue
        if claimable and max_claimed is not None and in_flight_claimable >= max_claimed:
            skipped.append({"package": pkg, "class": cls, "reason": "max-claimed"})
            continue

        to_create.append(
            {
                "action": "create",
                "package": pkg,
                "class": cls,
                "spec_path": spec_path,
                "labels": labels,
                "run": run,
            }
        )
        admitted_count += 1
        if claimable:
            in_flight_claimable += 1

    return {
        "to_create": to_create,
        "to_reopen": to_reopen,
        "to_comment": to_comment,
        "to_close": to_close,
        "unchanged": unchanged,
        "skipped": skipped,
        "in_flight": {
            "claimed": claimed_count,
            "queued_claimable": queued_count,
            "projected_claimable": in_flight_claimable,
            "max_claimed": max_claimed,
        },
    }


def gh(*args: str) -> str:
    """Invoke the GitHub CLI and return stdout."""
    return subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def fetch_konflux_issues(repo: str, *, limit: int = 500) -> list[dict[str, Any]]:
    """Fetch open and closed issues labelled ``konflux`` in one ``gh`` call."""
    out = gh(
        "issue",
        "list",
        "-R",
        repo,
        "--state",
        "all",
        "--label",
        KONFLUX_LABEL,
        "--limit",
        str(limit),
        "--json",
        "number,state,stateReason,closedAt,title,body,labels,comments",
    )
    return json.loads(out)


def ensure_labels(repo: str) -> None:
    """Ensure all Konflux filer labels exist in ``repo``."""
    existing = {
        item["name"]
        for item in json.loads(
            gh("label", "list", "-R", repo, "--limit", "200", "--json", "name")
        )
    }
    for name, color, desc in LABEL_SPECS:
        if name not in existing:
            gh("label", "create", name, "-R", repo, "--color", color, "--description", desc)


def apply(
    snap: dict[str, Any],
    *,
    repo: str = DEFAULT_REPO,
    cap: int = CAP_DEFAULT,
    max_claimed: int | None = MAX_CLAIMED_DEFAULT,
    repo_root: Path | None = ROOT,
    retrigger_target: str | None = None,
) -> dict[str, Any]:
    """Apply the planned GitHub mutations (create, reopen, comment, close)."""
    ensure_labels(repo)
    existing = fetch_konflux_issues(repo)
    planned = plan(
        snap,
        cap=cap,
        max_claimed=max_claimed,
        existing_issues=existing,
        repo_root=repo_root,
    )
    generated_at = snap.get("generated_at")

    filed: list[str] = []
    reopened: list[int] = []
    escalated: list[int] = []
    updated: list[int] = []
    closed: list[int] = []

    for item in planned["to_create"]:
        url = gh(
            "issue",
            "create",
            "-R",
            repo,
            "--title",
            issue_title(item),
            "--body",
            issue_body(
                item,
                repo=repo,
                repo_root=repo_root,
                retrigger_target=retrigger_target,
                snapshot_generated_at=generated_at,
            ),
            "--label",
            ",".join(item["labels"]),
        ).strip()
        filed.append(url)

    for item in planned["to_reopen"]:
        num = int(item["issue_number"])
        gh("issue", "reopen", str(num), "-R", repo)
        gh(
            "issue",
            "comment",
            str(num),
            "-R",
            repo,
            "--body",
            reopen_comment(
                item,
                repeat_count=item["repeat_count"],
                escalated=item["escalated"],
                approval_withheld=item.get("approval_withheld", False),
                repo_root=repo_root,
                snapshot_generated_at=generated_at,
            ),
        )
        edit_args = ["issue", "edit", str(num), "-R", repo, "--add-label", ",".join(item["labels"])]
        for label in item["remove_labels"]:
            edit_args.extend(["--remove-label", label])
        gh(*edit_args)
        reopened.append(num)
        if item["escalated"]:
            escalated.append(num)

    for item in planned["to_comment"]:
        num = int(item["issue_number"])
        gh(
            "issue",
            "comment",
            str(num),
            "-R",
            repo,
            "--body",
            still_failing_comment(item),
        )
        updated.append(num)

    for item in planned["to_close"]:
        num = int(item["issue_number"])
        gh(
            "issue",
            "close",
            str(num),
            "-R",
            repo,
            "--comment",
            auto_close_comment(item["package"], item["run"]),
        )
        closed.append(num)

    return {
        "filed": filed,
        "reopened": reopened,
        "escalated": escalated,
        "updated": updated,
        "closed": closed,
        "unchanged": planned["unchanged"],
        "skipped": planned["skipped"],
        "in_flight": planned["in_flight"],
    }


def format_dry_run(
    planned: dict[str, Any],
    *,
    repo: str = DEFAULT_REPO,
    repo_root: Path | None = ROOT,
    retrigger_target: str | None = None,
    snapshot_generated_at: str | None = None,
) -> str:
    """Render a human-readable dry-run report showing enriched issue bodies."""
    lines: list[str] = []
    in_flight = planned["in_flight"]
    lines.append(
        "DRY-RUN "
        f"(claimed={in_flight['claimed']}, queued_claimable={in_flight['queued_claimable']}, "
        f"projected_claimable={in_flight['projected_claimable']}, "
        f"max_claimed={in_flight['max_claimed']}):"
    )

    if planned["to_create"]:
        lines.append("\nWould create:")
        for item in planned["to_create"]:
            body = issue_body(
                item,
                repo=repo,
                repo_root=repo_root,
                retrigger_target=retrigger_target,
                snapshot_generated_at=snapshot_generated_at,
            )
            lines.append(f"\n=== CREATE {issue_title(item)} labels={item['labels']}\n{body}")
    else:
        lines.append("\nWould create: (none)")

    if planned["to_reopen"]:
        lines.append("\nWould reopen:")
        for item in planned["to_reopen"]:
            tag = "REOPEN+ESCALATE" if item["escalated"] else "REOPEN"
            comment = reopen_comment(
                item,
                repeat_count=item["repeat_count"],
                escalated=item["escalated"],
                approval_withheld=item.get("approval_withheld", False),
                repo_root=repo_root,
                snapshot_generated_at=snapshot_generated_at,
            )
            lines.append(
                f"\n=== {tag} #{item['issue_number']} {issue_title(item)} "
                f"repeat={item['repeat_count']} add_labels={item['labels']} "
                f"remove_labels={item['remove_labels']}\n{comment}"
            )

    if planned["to_comment"]:
        lines.append("\nWould comment on open issues:")
        for item in planned["to_comment"]:
            lines.append(
                f"\n=== COMMENT #{item['issue_number']} ({item['package']}:{item['class']})\n"
                f"{still_failing_comment(item)}"
            )

    close_summary = [
        f"{item['package']} (#{item['issue_number']})"
        if "issue_number" in item
        else item["package"]
        for item in planned["to_close"]
    ]
    lines.append(f"\nWould auto-close for succeeded: {close_summary}")
    if planned["unchanged"]:
        lines.append(f"Unchanged (already recorded): {planned['unchanged']}")
    lines.append(
        f"Skipped (infra/transient/over-cap/max-claimed/manual-close): {planned['skipped']}"
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot",
        default=os.environ.get("KONFLUX_STATUS_FILE"),
        help="Path to Konflux status snapshot JSON (or set KONFLUX_STATUS_FILE).",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("KONFLUX_ISSUE_REPO", DEFAULT_REPO),
        help=f"Target GitHub repository (default: {DEFAULT_REPO}).",
    )
    parser.add_argument(
        "--cap",
        type=int,
        default=CAP_DEFAULT,
        help=f"Maximum new/reopened issues per run (default: {CAP_DEFAULT}).",
    )
    parser.add_argument(
        "--max-claimed",
        type=int,
        default=MAX_CLAIMED_DEFAULT,
        help=(
            "Maximum concurrent claimed/in-flight claimable konflux issues "
            f"(default: {MAX_CLAIMED_DEFAULT})."
        ),
    )
    parser.add_argument(
        "--retrigger-target",
        default=os.environ.get("KONFLUX_RETRIGGER_TARGET"),
        help="Optional PR reference override for /test <pkg> instructions.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Actually create, reopen, comment on, and close GitHub issues.",
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned actions without mutating GitHub (default).",
    )
    parser.add_argument(
        "--live-state",
        action="store_true",
        help="In dry-run mode, read existing konflux issues from GitHub (read-only).",
    )
    parser.add_argument(
        "--existing-issues",
        help="Optional JSON file of existing GitHub issues for offline dry-run preview.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit dry-run plan as JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.snapshot:
        sys.exit("need --snapshot or KONFLUX_STATUS_FILE")
    if args.cap < 0:
        sys.exit("--cap must be >= 0")
    if args.max_claimed < 0:
        sys.exit("--max-claimed must be >= 0")

    snap = json.loads(Path(args.snapshot).read_text())
    repo_root = ROOT if (ROOT / "packages").is_dir() else None

    if args.apply:
        result = apply(
            snap,
            repo=args.repo,
            cap=args.cap,
            max_claimed=args.max_claimed,
            repo_root=repo_root,
            retrigger_target=args.retrigger_target,
        )
        print(json.dumps(result, indent=2))
        return 0

    existing: list[dict[str, Any]] | None = None
    if args.existing_issues:
        existing = json.loads(Path(args.existing_issues).read_text())
    elif args.live_state:
        existing = fetch_konflux_issues(args.repo)

    planned = plan(
        snap,
        cap=args.cap,
        max_claimed=args.max_claimed,
        existing_issues=existing,
        repo_root=repo_root,
    )
    if args.json:
        generated_at = snap.get("generated_at")
        rendered = {
            **planned,
            "to_create": [
                {
                    **item,
                    "title": issue_title(item),
                    "body": issue_body(
                        item,
                        repo=args.repo,
                        repo_root=repo_root,
                        retrigger_target=args.retrigger_target,
                        snapshot_generated_at=generated_at,
                    ),
                }
                for item in planned["to_create"]
            ],
            "to_reopen": [
                {
                    **item,
                    "comment": reopen_comment(
                        item,
                        repeat_count=item["repeat_count"],
                        escalated=item["escalated"],
                        approval_withheld=item.get("approval_withheld", False),
                        repo_root=repo_root,
                        snapshot_generated_at=generated_at,
                    ),
                }
                for item in planned["to_reopen"]
            ],
            "to_comment": [
                {
                    **item,
                    "comment": still_failing_comment(item),
                }
                for item in planned["to_comment"]
            ],
        }
        print(json.dumps(rendered, indent=2))
    else:
        print(
            format_dry_run(
                planned,
                repo=args.repo,
                repo_root=repo_root,
                retrigger_target=args.retrigger_target,
                snapshot_generated_at=snap.get("generated_at"),
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
