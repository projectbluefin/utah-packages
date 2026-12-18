"""Tests for tools/konflux_issue_filer.py (issue #1543)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import konflux_issue_filer as filer


def make_run(
    pkg: str,
    reason: str,
    cause: str = "",
    *,
    started: str = "2026-12-18T18:00:00Z",
    finished: str = "2026-12-18T18:10:00Z",
    name: str | None = None,
    log_excerpt: str | None = None,
    namespace: str | None = None,
    cluster: str | None = None,
    pr_url: str | None = None,
) -> dict:
    entry: dict = {
        "name": name or f"{pkg}-run-1",
        "component": pkg,
        "reason": reason,
        "cause": cause,
        "started_at": started,
        "finished_at": finished,
    }
    if log_excerpt is not None:
        entry["log_excerpt"] = log_excerpt
    if namespace is not None:
        entry["namespace"] = namespace
    if cluster is not None:
        entry["cluster"] = cluster
    if pr_url is not None:
        entry["pr_url"] = pr_url
    return entry


def make_issue(
    number: int,
    pkg: str,
    cls: str,
    *,
    state: str = "OPEN",
    state_reason: str = "",
    closed_at: str | None = None,
    labels: list[str] | None = None,
    run_name: str = "old-run",
    comments: list[str | dict] | None = None,
    legacy_run_line: bool = False,
) -> dict:
    if legacy_run_line:
        body = (
            f"{filer.marker(pkg, cls)}\n\n"
            f"- PipelineRun: `{run_name}` (namespace `default-tenant`, karnataka)\n"
        )
    else:
        body = f"{filer.marker(pkg, cls)}\n{filer.run_marker(run_name)}\nbody"
    effective_closed_at = (
        closed_at
        if closed_at is not None
        else ("2026-12-18T18:30:01Z" if state.upper() == "CLOSED" else None)
    )
    rendered_comments = [
        item
        if isinstance(item, dict)
        else {"body": item, "createdAt": "2026-12-18T18:30:00Z"}
        for item in (comments or [])
    ]
    return {
        "number": number,
        "state": state,
        "stateReason": state_reason,
        "closedAt": effective_closed_at,
        "title": f"Konflux build failure: {pkg} ({cls})",
        "body": body,
        "labels": [{"name": label} for label in (labels or [])],
        "comments": rendered_comments,
    }


class KonfluxIssueFilerTests(unittest.TestCase):
    def test_classify_all_buckets(self) -> None:
        self.assertEqual(filer.classify("build failed exit 1"), "build")
        self.assertEqual(filer.classify("build exit1"), "build")
        self.assertEqual(filer.classify("exit code 1"), "build")
        self.assertEqual(filer.classify("buildah failed"), "build")
        self.assertEqual(filer.classify("buildah-remote-oci-ta failed"), "build")
        self.assertEqual(filer.classify("builds failed"), "build")
        self.assertEqual(filer.classify("lock resolve exit 30"), "lock")
        self.assertEqual(filer.classify("lock exit30"), "lock")
        self.assertEqual(filer.classify("exit code 30"), "lock")
        self.assertEqual(filer.classify("exited with code 30"), "lock")
        self.assertEqual(filer.classify("exit status 30"), "lock")
        self.assertEqual(filer.classify("OOMKilled"), "oom")
        self.assertEqual(filer.classify("out of memory"), "oom")
        self.assertEqual(filer.classify("evicted DiskPressure"), "infra")
        self.assertEqual(filer.classify("exit 255 unknown"), "infra")
        self.assertEqual(filer.classify("build exit 255"), "infra")
        self.assertEqual(filer.classify("build exited with code 255"), "infra")
        self.assertEqual(filer.classify("node-pressure killed"), "infra")
        self.assertEqual(filer.classify("fetch-source exit 1"), "fetch")
        self.assertEqual(filer.classify("prefetch-dependencies failed"), "fetch")
        self.assertEqual(filer.classify("git clone failed"), "fetch")
        self.assertEqual(filer.classify("push exit 1"), "push")
        self.assertEqual(filer.classify("buildah push failed"), "push")
        self.assertEqual(filer.classify("exit 125 unexpected"), "other")
        self.assertEqual(filer.classify("exit 300 unexpected"), "other")
        self.assertEqual(filer.classify(None), "other")

    def test_classify_avoids_substring_false_positives(self) -> None:
        self.assertEqual(filer.classify("task build-container was blocked"), "build")
        self.assertEqual(filer.classify("step clock skew"), "other")
        self.assertEqual(filer.classify("bloom filter build failed"), "build")
        self.assertEqual(filer.classify("fastfetch build failed"), "build")

    def test_labels_for_failure_never_self_grants_on_ambiguous_or_second_repeat(self) -> None:
        self.assertEqual(
            filer.labels_for_failure("build"),
            ["konflux", "build-failure", "approved-direction"],
        )
        self.assertEqual(
            filer.labels_for_failure("build", repeat_count=1),
            ["konflux", "build-failure", "approved-direction"],
        )
        self.assertEqual(
            filer.labels_for_failure("build", repeat_count=2),
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertEqual(
            filer.labels_for_failure("lock"),
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertEqual(
            filer.labels_for_failure("oom"),
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertNotIn("approved-direction", filer.labels_for_failure("lock"))
        self.assertNotIn("approved-direction", filer.labels_for_failure("oom"))

    def test_spec_path_resolution_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            self.assertEqual(
                filer.spec_path_for("containerd", repo_root=ROOT),
                "packages/containerd/containerd.spec",
            )
            self.assertEqual(
                filer.spec_path_for("malcontent-bootstrap", repo_root=ROOT),
                "packages/malcontent-bootstrap/malcontent.spec",
            )
            self.assertEqual(
                filer.spec_path_for("nonexistent-pkg", repo_root=tmp_path),
                "packages/nonexistent-pkg/nonexistent-pkg.spec",
            )
            self.assertEqual(
                filer.spec_path_for("appstream", repo_root=None),
                "packages/appstream/appstream.spec",
            )
            for bad in ("", "../etc", "a/b", "a\\b", "."):
                with self.assertRaises(ValueError):
                    filer.spec_path_for(bad)

    def test_extract_log_excerpt_prefers_real_logs_and_bounds_tail(self) -> None:
        long_log = "\n".join(f"line-{i:04d} compiler diagnostic" for i in range(400))
        excerpt, has_real = filer.extract_log_excerpt(
            {"log_excerpt": long_log, "cause": "build exit1"}, max_chars=200
        )
        self.assertTrue(has_real)
        self.assertLessEqual(len(excerpt), 200)
        self.assertIn("line-0399", excerpt)

        excerpt_list, has_real_list = filer.extract_log_excerpt(
            {"logs": ["first", "second error"]}, max_chars=200
        )
        self.assertTrue(has_real_list)
        self.assertEqual(excerpt_list, "first\nsecond error")

        excerpt_pod, has_real_pod = filer.extract_log_excerpt(
            {"pod_log": "rpmbuild: error: test failed"}, max_chars=200
        )
        self.assertTrue(has_real_pod)
        self.assertEqual(excerpt_pod, "rpmbuild: error: test failed")

        fallback, has_real_fb = filer.extract_log_excerpt(
            {"log_excerpt": "   ", "cause": "build exit1"}
        )
        self.assertFalse(has_real_fb)
        self.assertEqual(fallback, "build exit1")

        empty_fb, has_real_empty = filer.extract_log_excerpt({})
        self.assertFalse(has_real_empty)
        self.assertEqual(empty_fb, "(no log excerpt captured)")

    def test_issue_body_contains_hive_ready_fields_and_safe_fence(self) -> None:
        run = make_run(
            "containerd",
            "Failed",
            "build exit1",
            name="containerd-on-pr-9x2",
            log_excerpt="```nested```\nFAIL: TestRuntimeWithNonEmptyMaxEnvProcs\nexit status 1",
        )
        failure = {"package": "containerd", "class": "build", "run": run}
        body = filer.issue_body(
            failure,
            repo_root=ROOT,
            snapshot_generated_at="2026-12-18T18:43:00Z",
        )
        self.assertIn(filer.marker("containerd", "build"), body)
        self.assertIn(filer.run_marker("containerd-on-pr-9x2"), body)
        self.assertIn("`packages/containerd/containerd.spec`", body)
        self.assertIn(
            "Pod log excerpt captured from CronJob snapshot (2026-12-18T18:43:00Z):",
            body,
        )
        self.assertIn("````", body)
        self.assertIn("FAIL: TestRuntimeWithNonEmptyMaxEnvProcs", body)
        self.assertIn("`just check` and `just test` pass", body)
        self.assertIn("AGENTS.md", body)
        self.assertIn(".agents/skills/build-failure-triage/SKILL.md", body)
        self.assertIn("/test containerd", body)
        self.assertIn("projectbluefin/utah-packages", body)
        self.assertNotIn("hanthor/utah-packages#1", body)
        self.assertIn("auto-closes when `containerd` next succeeds on Konflux", body)
        self.assertIn("normal Hive trust tiers", body)

        lock_failure = {
            "package": "appstream",
            "class": "lock",
            "run": make_run(
                "appstream",
                "Failed",
                "lock exit30",
                pr_url="https://github.com/projectbluefin/utah-packages/pull/1542",
            ),
        }
        lock_body = filer.issue_body(lock_failure, repo_root=ROOT)
        self.assertIn("`needs-human`", lock_body)
        self.assertIn("No pod log excerpt was captured", lock_body)
        self.assertIn(
            "comment `/test appstream` on https://github.com/projectbluefin/utah-packages/pull/1542.",
            lock_body,
        )

    def test_plan_filters_real_failures_and_routes_labels(self) -> None:
        snap = {
            "pipelineruns": [
                make_run("appstream", "Failed", "lock exit30"),
                make_run("containerd", "Failed", "build exit1"),
                make_run("webkitgtk", "Failed", "OOMKilled"),
                make_run("fastfetch", "Failed", "fetch-source exit1"),
                make_run("cdparanoia", "Failed", "build exit 255"),
                make_run("bash", "Succeeded"),
                make_run("gnome-shell", "Running"),
            ]
        }
        planned = filer.plan(snap, repo_root=ROOT)
        by_pkg = {item["package"]: item for item in planned["to_create"]}
        self.assertEqual(list(by_pkg), ["appstream", "containerd", "webkitgtk"])
        self.assertEqual(
            by_pkg["containerd"]["labels"],
            ["konflux", "build-failure", "approved-direction"],
        )
        self.assertEqual(
            by_pkg["appstream"]["labels"],
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertEqual(
            by_pkg["webkitgtk"]["labels"],
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertEqual([item["package"] for item in planned["to_close"]], ["bash"])
        self.assertEqual(
            {item["package"] for item in planned["skipped"]},
            {"fastfetch", "cdparanoia"},
        )

    def test_plan_latest_wins_cap_and_max_claimed(self) -> None:
        # Latest run wins (git recovered); 15 lock failures exercise cap=10 without hitting max_claimed.
        lock_snap = {
            "pipelineruns": [
                make_run("git", "Failed", "build exit1", started="2026-12-18T10:00:00Z"),
                make_run("git", "Succeeded", "", started="2026-12-18T18:00:00Z"),
            ]
            + [make_run(f"pkg-{i:02d}", "Failed", "lock exit30") for i in range(15)]
        }
        planned = filer.plan(lock_snap, cap=10, max_claimed=3)
        self.assertEqual(len(planned["to_create"]), 10)
        self.assertEqual([item["package"] for item in planned["to_close"]], ["git"])
        self.assertEqual(len(planned["skipped"]), 5)
        self.assertTrue(all(item["reason"] == "over-cap" for item in planned["skipped"]))

        # Build failures respect max_claimed across already-claimed and open queued-claimable issues.
        existing = [
            {
                "number": 1543,
                "state": "OPEN",
                "body": "tracking issue",
                "labels": [
                    {"name": "konflux"},
                    {"name": "stage/020-claimed"},
                    {"name": "hive/claimed-by-human"},
                ],
                "comments": [],
            },
            make_issue(
                1550,
                "other-pkg",
                "build",
                state="OPEN",
                labels=["konflux", "build-failure", "approved-direction"],
            ),
        ]
        build_snap = {
            "pipelineruns": [
                make_run("alpha", "Failed", "build exit1"),
                make_run("beta", "Failed", "build exit1"),
                make_run("gamma", "Failed", "lock exit30"),
            ]
        }
        planned_builds = filer.plan(build_snap, cap=10, max_claimed=3, existing_issues=existing)
        self.assertEqual(
            planned_builds["in_flight"],
            {
                "claimed": 1,
                "queued_claimable": 1,
                "projected_claimable": 3,
                "max_claimed": 3,
            },
        )
        # 1 claimable slot left -> alpha admitted, beta deferred by max-claimed, gamma (needs-human) admitted.
        self.assertEqual([item["package"] for item in planned_builds["to_create"]], ["alpha", "gamma"])
        self.assertEqual(
            planned_builds["skipped"],
            [{"package": "beta", "class": "build", "reason": "max-claimed"}],
        )

    def test_plan_dedupes_open_issues_and_handles_repeat_reopen_and_escalation(self) -> None:
        existing = [
            # Open issue that already recorded legacy PipelineRun -> unchanged (no comment spam).
            make_issue(
                1538,
                "appstream",
                "lock",
                state="OPEN",
                labels=["konflux", "build-failure", "needs-human"],
                run_name="appstream-run-1",
                legacy_run_line=True,
            ),
            # Open issue with older run -> comment on new run.
            make_issue(
                1539,
                "containerd",
                "build",
                state="OPEN",
                labels=["konflux", "build-failure", "approved-direction", "hive/claimed-by-human"],
                run_name="containerd-run-1",
            ),
            # Auto-closed issue with 0 prior repeats -> 1st repeat reopens with approved-direction.
            make_issue(
                1560,
                "first-repeat",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="first-repeat-run-1",
                comments=[filer.resolved_marker("first-repeat-green-1")],
            ),
            # Auto-closed issue with 1 prior repeat marker -> 2nd repeat escalates to needs-human & removes approved-direction.
            make_issue(
                1561,
                "second-repeat",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="second-repeat-run-1",
                comments=[
                    filer.resolved_marker("second-repeat-green-1"),
                    f"{filer.repeat_marker(1)}\n{filer.run_marker('second-repeat-run-2')}\nfailed",
                    filer.resolved_marker("second-repeat-green-2"),
                ],
            ),
            # Closed issue whose run matches the snapshot -> unchanged (do not fight manual close).
            make_issue(
                1562,
                "manual-close",
                "build",
                state="CLOSED",
                labels=["konflux", "build-failure"],
                run_name="manual-close-run-1",
            ),
            # Open issue whose component now succeeded -> auto-close.
            make_issue(
                1563,
                "recovered",
                "build",
                state="OPEN",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="recovered-run-1",
            ),
        ]
        snap = {
            "pipelineruns": [
                make_run("appstream", "Failed", "lock exit30", name="appstream-run-1"),
                make_run("containerd", "Failed", "build exit1", name="containerd-run-2", log_excerpt="boom"),
                make_run("first-repeat", "Failed", "build exit1", name="first-repeat-run-2", log_excerpt="again"),
                make_run("second-repeat", "Failed", "build exit1", name="second-repeat-run-3", log_excerpt="again2"),
                make_run("manual-close", "Failed", "build exit1", name="manual-close-run-1"),
                make_run("recovered", "Succeeded", "", name="recovered-run-2"),
            ]
        }
        planned = filer.plan(snap, cap=10, max_claimed=5, existing_issues=existing)

        self.assertEqual([u["package"] for u in planned["unchanged"]], ["appstream", "manual-close"])
        self.assertEqual(
            [(c["package"], c["issue_number"]) for c in planned["to_comment"]],
            [("containerd", 1539)],
        )
        self.assertEqual(
            [(c["package"], c["issue_number"]) for c in planned["to_close"]],
            [("recovered", 1563)],
        )

        reopens = {r["package"]: r for r in planned["to_reopen"]}
        self.assertEqual(set(reopens), {"first-repeat", "second-repeat"})
        self.assertEqual(reopens["first-repeat"]["repeat_count"], 1)
        self.assertFalse(reopens["first-repeat"]["escalated"])
        self.assertEqual(
            reopens["first-repeat"]["labels"],
            ["konflux", "build-failure", "approved-direction"],
        )
        self.assertEqual(reopens["first-repeat"]["remove_labels"], [])

        self.assertEqual(reopens["second-repeat"]["repeat_count"], 2)
        self.assertTrue(reopens["second-repeat"]["escalated"])
        self.assertEqual(
            reopens["second-repeat"]["labels"],
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertEqual(reopens["second-repeat"]["remove_labels"], ["approved-direction"])

    def test_reopen_respects_cap_and_max_claimed(self) -> None:
        existing = [
            make_issue(
                10,
                "a",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="a-1",
                comments=[filer.resolved_marker("a-green-1")],
            ),
            make_issue(
                11,
                "b",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="b-1",
                comments=[filer.resolved_marker("b-green-1")],
            ),
        ]
        snap = {
            "pipelineruns": [
                make_run("a", "Failed", "build exit1", name="a-2"),
                make_run("b", "Failed", "build exit1", name="b-2"),
            ]
        }
        cap_limited = filer.plan(snap, cap=1, max_claimed=5, existing_issues=existing)
        self.assertEqual([r["package"] for r in cap_limited["to_reopen"]], ["a"])
        self.assertEqual(
            cap_limited["skipped"],
            [{"package": "b", "class": "build", "reason": "over-cap"}],
        )

        claim_limited = filer.plan(snap, cap=10, max_claimed=1, existing_issues=existing)
        self.assertEqual([r["package"] for r in claim_limited["to_reopen"]], ["a"])
        self.assertEqual(
            claim_limited["skipped"],
            [{"package": "b", "class": "build", "reason": "max-claimed"}],
        )

    def test_reopen_respects_manual_close_not_planned_and_stripped_approval(self) -> None:
        existing = [
            # Closed by a maintainer without filer auto-close marker -> do not reopen.
            make_issue(
                400,
                "human-closed",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="hc-1",
                comments=["Closing manually after discussion."],
            ),
            # Closed as NOT_PLANNED even if an older resolved marker exists -> do not reopen.
            make_issue(
                401,
                "wontfix-pkg",
                "build",
                state="CLOSED",
                state_reason="NOT_PLANNED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="wf-1",
                comments=[filer.resolved_marker("wf-green-1")],
            ),
            # Auto-closed once, reopened on repeat #1, then closed manually without a new resolved marker -> do not reopen.
            make_issue(
                402,
                "closed-after-repeat",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="car-1",
                comments=[
                    filer.resolved_marker("car-green-1"),
                    f"{filer.repeat_marker(1)}\n{filer.run_marker('car-2')}",
                    "Maintainer closed this manually.",
                ],
            ),
            # Auto-closed once, manually reopened (no repeat marker), then manually closed later -> do not reopen.
            make_issue(
                405,
                "manual-reopen-close",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                closed_at="2026-12-18T19:00:00Z",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="mrc-1",
                comments=[
                    {
                        "body": filer.resolved_marker("mrc-green-1"),
                        "createdAt": "2026-12-18T18:00:00Z",
                    }
                ],
            ),
            # Auto-closed after maintainer stripped approved-direction -> reopen as needs-human, never re-grant approved-direction.
            make_issue(
                403,
                "stripped-approval",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure"],
                run_name="sa-1",
                comments=[filer.resolved_marker("sa-green-1")],
            ),
            # Auto-closed with needs-human added alongside approved-direction -> reopen as needs-human and strip approved-direction.
            make_issue(
                404,
                "human-held",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction", "needs-human"],
                run_name="hh-1",
                comments=[filer.resolved_marker("hh-green-1")],
            ),
        ]
        snap = {
            "pipelineruns": [
                make_run("human-closed", "Failed", "build exit1", name="hc-2"),
                make_run("wontfix-pkg", "Failed", "build exit1", name="wf-2"),
                make_run("closed-after-repeat", "Failed", "build exit1", name="car-3"),
                make_run("manual-reopen-close", "Failed", "build exit1", name="mrc-2"),
                make_run("stripped-approval", "Failed", "build exit1", name="sa-2"),
                make_run("human-held", "Failed", "build exit1", name="hh-2"),
            ]
        }
        planned = filer.plan(snap, cap=10, max_claimed=5, existing_issues=existing)

        self.assertEqual(planned["to_create"], [])
        self.assertEqual(
            planned["skipped"],
            [
                {
                    "package": "closed-after-repeat",
                    "class": "build",
                    "issue_number": 402,
                    "reason": "closed-without-resolved-marker",
                },
                {
                    "package": "human-closed",
                    "class": "build",
                    "issue_number": 400,
                    "reason": "closed-without-resolved-marker",
                },
                {
                    "package": "manual-reopen-close",
                    "class": "build",
                    "issue_number": 405,
                    "reason": "closed-without-resolved-marker",
                },
                {
                    "package": "wontfix-pkg",
                    "class": "build",
                    "issue_number": 401,
                    "reason": "closed-not-planned",
                },
            ],
        )

        reopens = {r["package"]: r for r in planned["to_reopen"]}
        self.assertEqual(set(reopens), {"stripped-approval", "human-held"})
        self.assertEqual(
            reopens["stripped-approval"]["labels"],
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertTrue(reopens["stripped-approval"]["approval_withheld"])
        self.assertFalse(reopens["stripped-approval"]["escalated"])
        self.assertEqual(reopens["stripped-approval"]["remove_labels"], [])
        comment = filer.reopen_comment(
            reopens["stripped-approval"],
            repeat_count=reopens["stripped-approval"]["repeat_count"],
            escalated=reopens["stripped-approval"]["escalated"],
            approval_withheld=reopens["stripped-approval"]["approval_withheld"],
        )
        self.assertIn("without re-adding `approved-direction`", comment)

        self.assertEqual(
            reopens["human-held"]["labels"],
            ["konflux", "build-failure", "needs-human"],
        )
        self.assertTrue(reopens["human-held"]["approval_withheld"])
        self.assertEqual(reopens["human-held"]["remove_labels"], ["approved-direction"])

    def test_apply_executes_gh_commands_for_create_reopen_escalate_comment_close(self) -> None:
        existing = [
            make_issue(
                200,
                "open-pkg",
                "build",
                state="OPEN",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="open-1",
            ),
            make_issue(
                201,
                "reopen-esc",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="esc-1",
                comments=[
                    filer.resolved_marker("esc-green-1"),
                    f"{filer.repeat_marker(1)}\n{filer.run_marker('esc-2')}",
                    filer.resolved_marker("esc-green-2"),
                ],
            ),
            make_issue(
                202,
                "done-pkg",
                "build",
                state="OPEN",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="done-1",
            ),
        ]
        snap = {
            "generated_at": "2026-12-18T19:00:00Z",
            "pipelineruns": [
                make_run("new-pkg", "Failed", "build exit1", name="new-1", log_excerpt="cc1: error"),
                make_run("open-pkg", "Failed", "build exit1", name="open-2", log_excerpt="still broken"),
                make_run("reopen-esc", "Failed", "build exit1", name="esc-3", log_excerpt="broke again"),
                make_run("done-pkg", "Succeeded", "", name="done-2"),
            ],
        }

        calls: list[tuple[str, ...]] = []

        def fake_gh(*args: str) -> str:
            calls.append(args)
            if args[:2] == ("label", "list"):
                return json.dumps([{"name": "konflux"}, {"name": "build-failure"}])
            if args[:2] == ("issue", "list"):
                return json.dumps(existing)
            if args[:2] == ("issue", "create"):
                return "https://github.com/projectbluefin/utah-packages/issues/203\n"
            return ""

        with mock.patch.object(filer, "gh", side_effect=fake_gh):
            result = filer.apply(snap, repo="projectbluefin/utah-packages", cap=10, max_claimed=5)

        self.assertEqual(result["filed"], ["https://github.com/projectbluefin/utah-packages/issues/203"])
        self.assertEqual(result["reopened"], [201])
        self.assertEqual(result["escalated"], [201])
        self.assertEqual(result["updated"], [200])
        self.assertEqual(result["closed"], [202])

        # Issue list fetches stateReason and closedAt for auto-close verification.
        list_calls = [c for c in calls if c[:2] == ("issue", "list")]
        self.assertEqual(len(list_calls), 1)
        json_fields = list_calls[0][list_calls[0].index("--json") + 1].split(",")
        self.assertIn("stateReason", json_fields)
        self.assertIn("closedAt", json_fields)

        # Missing labels (approved-direction, needs-human) were created.
        created_labels = [c[2] for c in calls if c[:2] == ("label", "create")]
        self.assertEqual(created_labels, ["approved-direction", "needs-human"])

        # Escalated reopen removed approved-direction and added needs-human.
        edit_calls = [c for c in calls if c[:2] == ("issue", "edit")]
        self.assertEqual(len(edit_calls), 1)
        self.assertIn("--remove-label", edit_calls[0])
        self.assertIn("approved-direction", edit_calls[0])
        self.assertIn("needs-human", edit_calls[0][edit_calls[0].index("--add-label") + 1])

        # Auto-close posted resolved marker.
        close_calls = [c for c in calls if c[:2] == ("issue", "close")]
        self.assertEqual(len(close_calls), 1)
        self.assertIn(filer.resolved_marker("done-2"), close_calls[0][-1])

    def test_cli_dry_run_and_json_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            snap_file = tmp_path / "snapshot.json"
            existing_file = tmp_path / "existing.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "generated_at": "2026-12-18T19:30:00Z",
                        "pipelineruns": [
                            make_run(
                                "containerd",
                                "Failed",
                                "build exit1",
                                name="containerd-pr-55",
                                log_excerpt="--- FAIL: TestRuntimeWithNonEmptyMaxEnvProcs (0.00s)",
                            ),
                            make_run(
                                "appstream",
                                "Failed",
                                "lock exit30",
                                name="appstream-pr-55",
                                log_excerpt="Error: nothing provides pkgconfig(libxmlb)",
                            ),
                            make_run("fastfetch", "Failed", "fetch-source exit1"),
                            make_run("bash", "Succeeded", ""),
                        ],
                    }
                )
            )
            existing_file.write_text(
                json.dumps(
                    [
                        make_issue(
                            1590,
                            "reopen-pkg",
                            "build",
                            state="CLOSED",
                            labels=["konflux", "build-failure", "approved-direction"],
                            run_name="reopen-old",
                        )
                    ]
                )
            )

            # Default dry-run prints enriched Hive-ready body.
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools/konflux_issue_filer.py"), "--snapshot", str(snap_file)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("DRY-RUN", proc.stdout)
            self.assertIn("CREATE Konflux build failure: containerd (build)", proc.stdout)
            self.assertIn("labels=['konflux', 'build-failure', 'approved-direction']", proc.stdout)
            self.assertIn("packages/containerd/containerd.spec", proc.stdout)
            self.assertIn("TestRuntimeWithNonEmptyMaxEnvProcs", proc.stdout)
            self.assertIn("CREATE Konflux build failure: appstream (lock)", proc.stdout)
            self.assertIn("labels=['konflux', 'build-failure', 'needs-human']", proc.stdout)
            self.assertIn("Would auto-close for succeeded: ['bash']", proc.stdout)

            # --json dry-run emits machine-readable plan with rendered body.
            proc_json = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/konflux_issue_filer.py"),
                    "--snapshot",
                    str(snap_file),
                    "--existing-issues",
                    str(existing_file),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(proc_json.stdout)
            self.assertEqual(len(data["to_create"]), 2)
            self.assertIn("packages/containerd/containerd.spec", data["to_create"][1]["body"])

            # Missing snapshot fails cleanly.
            env = {k: v for k, v in os.environ.items() if k != "KONFLUX_STATUS_FILE"}
            proc_missing = subprocess.run(
                [sys.executable, str(ROOT / "tools/konflux_issue_filer.py")],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(proc_missing.returncode, 0)
            self.assertIn("KONFLUX_STATUS_FILE", proc_missing.stderr)

            # Negative --cap / --max-claimed rejected.
            proc_bad_cap = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/konflux_issue_filer.py"),
                    "--snapshot",
                    str(snap_file),
                    "--cap",
                    "-1",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc_bad_cap.returncode, 0)
            proc_bad_max = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/konflux_issue_filer.py"),
                    "--snapshot",
                    str(snap_file),
                    "--max-claimed",
                    "-1",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc_bad_max.returncode, 0)

    def test_format_dry_run_renders_reopen_comment_and_empty_create(self) -> None:
        snap = {
            "generated_at": "2026-12-18T19:40:00Z",
            "pipelineruns": [
                make_run("open-pkg", "Failed", "build exit1", name="open-2", log_excerpt="err"),
                make_run("reopen-pkg", "Failed", "build exit1", name="reopen-2", log_excerpt="err2"),
                make_run("done-pkg", "Succeeded", "", name="done-2"),
            ],
        }
        existing = [
            make_issue(
                300,
                "open-pkg",
                "build",
                state="OPEN",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="open-1",
            ),
            make_issue(
                301,
                "reopen-pkg",
                "build",
                state="CLOSED",
                state_reason="COMPLETED",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="reopen-1",
                comments=[
                    filer.resolved_marker("reopen-green-1"),
                    f"{filer.repeat_marker(1)}\n{filer.run_marker('reopen-1b')}",
                    filer.resolved_marker("reopen-green-2"),
                ],
            ),
            make_issue(
                302,
                "done-pkg",
                "build",
                state="OPEN",
                labels=["konflux", "build-failure", "approved-direction"],
                run_name="done-1",
            ),
        ]
        planned = filer.plan(snap, existing_issues=existing)
        text = filer.format_dry_run(planned, snapshot_generated_at="2026-12-18T19:40:00Z")
        self.assertIn("Would create: (none)", text)
        self.assertIn("REOPEN+ESCALATE #301", text)
        self.assertIn("Escalating to `needs-human`", text)
        self.assertIn("COMMENT #300", text)
        self.assertIn("done-pkg (#302)", text)

    def test_main_live_state_and_apply_with_fake_gh_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            snap_file = tmp_path / "snapshot.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "generated_at": "2026-12-18T19:45:00Z",
                        "pipelineruns": [
                            make_run(
                                "containerd",
                                "Failed",
                                "build exit1",
                                name="containerd-pr-99",
                                log_excerpt="fail",
                            )
                        ],
                    }
                )
            )
            fake_bin = tmp_path / "bin"
            fake_bin.mkdir()
            fake_gh = fake_bin / "gh"
            fake_gh.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if args[:2] == ['label', 'list']:\n"
                "    print(json.dumps([{'name': n} for n in ('konflux','build-failure','approved-direction','needs-human')]))\n"
                "elif args[:2] == ['issue', 'list']:\n"
                "    print('[]')\n"
                "elif args[:2] == ['issue', 'create']:\n"
                "    print('https://github.com/projectbluefin/utah-packages/issues/999')\n"
                "else:\n"
                "    print('')\n"
            )
            fake_gh.chmod(0o755)
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}"}

            proc_live = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/konflux_issue_filer.py"),
                    "--snapshot",
                    str(snap_file),
                    "--live-state",
                ],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            self.assertIn("CREATE Konflux build failure: containerd (build)", proc_live.stdout)

            proc_apply = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools/konflux_issue_filer.py"),
                    "--snapshot",
                    str(snap_file),
                    "--apply",
                ],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            )
            applied = json.loads(proc_apply.stdout)
            self.assertEqual(
                applied["filed"],
                ["https://github.com/projectbluefin/utah-packages/issues/999"],
            )

    def test_helper_edge_cases_and_in_process_main(self) -> None:
        self.assertEqual(filer.count_prior_repeats([]), 0)
        self.assertFalse(filer.issue_has_run({"body": "x", "comments": []}, ""))
        self.assertEqual(
            filer.extract_log_excerpt({"cause": "   "}),
            ("(no log excerpt captured)", False),
        )
        self.assertTrue(filer.is_claimed_issue({"labels": ["konflux", "hive/claimed-by-scanner"]}))
        self.assertFalse(
            filer.is_open_claimable_konflux_issue({"state": "CLOSED", "labels": ["konflux"]})
        )
        self.assertFalse(
            filer.is_open_claimable_konflux_issue(
                {
                    "state": "OPEN",
                    "labels": ["konflux", "build-failure", "approved-direction", "stage/020-claimed"],
                }
            )
        )
        self.assertEqual(
            filer.count_in_flight_konflux_issues([{"state": "OPEN", "labels": ["other"]}]),
            (0, 0),
        )
        self.assertTrue(
            filer.issue_has_run({"body": "", "comments": [filer.run_marker("r-1")]}, "r-1")
        )
        # issue_was_auto_closed timestamp checks fail closed on missing/invalid/stale timestamps.
        self.assertFalse(
            filer.issue_was_auto_closed(
                {
                    "state": "CLOSED",
                    "stateReason": "COMPLETED",
                    "closedAt": None,
                    "comments": [
                        {"body": filer.resolved_marker("g-1"), "createdAt": "2026-12-18T18:30:00Z"}
                    ],
                }
            )
        )
        self.assertFalse(
            filer.issue_was_auto_closed(
                {
                    "state": "CLOSED",
                    "stateReason": "COMPLETED",
                    "closedAt": "not-a-timestamp",
                    "comments": [
                        {"body": filer.resolved_marker("g-1"), "createdAt": "2026-12-18T18:30:00Z"}
                    ],
                }
            )
        )
        self.assertFalse(
            filer.issue_was_auto_closed(
                {
                    "state": "CLOSED",
                    "stateReason": "COMPLETED",
                    "closedAt": "2026-12-18T18:30:01Z",
                    "comments": [{"body": filer.resolved_marker("g-1")}],
                }
            )
        )
        self.assertFalse(
            filer.issue_was_auto_closed(
                {
                    "state": "CLOSED",
                    "stateReason": "COMPLETED",
                    "closedAt": "2026-12-18T18:31:00Z",
                    "comments": [
                        {"body": filer.resolved_marker("g-1"), "createdAt": "2026-12-18T18:30:00Z"}
                    ],
                }
            )
        )
        self.assertFalse(
            filer.issue_was_auto_closed(
                {
                    "state": "CLOSED",
                    "stateReason": "COMPLETED",
                    "closedAt": "2026-12-18T18:30:00Z",
                    "comments": [
                        {"body": filer.resolved_marker("g-1"), "createdAt": "2026-12-18T18:31:00Z"}
                    ],
                }
            )
        )
        self.assertTrue(
            filer.issue_was_auto_closed(
                {
                    "state": "CLOSED",
                    "stateReason": "COMPLETED",
                    "closedAt": "2026-12-18T18:30:00Z",
                    "comments": [
                        {"body": filer.resolved_marker("g-1"), "createdAt": "2026-12-18T18:30:01Z"}
                    ],
                }
            )
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            snap_file = Path(tmpdir) / "snap.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "generated_at": "2026-12-18T19:45:00Z",
                        "pipelineruns": [
                            make_run("containerd", "Failed", "build exit1", name="c-1", log_excerpt="err")
                        ],
                    }
                )
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = filer.main(["--snapshot", str(snap_file)])
            self.assertEqual(rc, 0)
            self.assertIn("CREATE Konflux build failure: containerd (build)", buf.getvalue())

            buf_json = io.StringIO()
            with contextlib.redirect_stdout(buf_json):
                rc_json = filer.main(["--snapshot", str(snap_file), "--json"])
            self.assertEqual(rc_json, 0)
            json_out = json.loads(buf_json.getvalue())
            self.assertEqual(
                json_out["to_create"][0]["title"],
                "Konflux build failure: containerd (build)",
            )


if __name__ == "__main__":
    unittest.main()
