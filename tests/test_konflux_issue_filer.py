"""Tests for tools/konflux_issue_filer.py (issue #1543)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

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
    labels: list[str] | None = None,
    run_name: str = "old-run",
    comments: list[str] | None = None,
    legacy_run_line: bool = False,
) -> dict:
    if legacy_run_line:
        body = (
            f"{filer.marker(pkg, cls)}\n\n"
            f"- PipelineRun: `{run_name}` (namespace `default-tenant`, karnataka)\n"
        )
    else:
        body = f"{filer.marker(pkg, cls)}\n{filer.run_marker(run_name)}\nbody"
    return {
        "number": number,
        "state": state,
        "title": f"Konflux build failure: {pkg} ({cls})",
        "body": body,
        "labels": [{"name": label} for label in (labels or [])],
        "comments": [{"body": body_text} for body_text in (comments or [])],
    }


def test_classify_all_buckets():
    assert filer.classify("build failed exit 1") == "build"
    assert filer.classify("build exit1") == "build"
    assert filer.classify("lock resolve exit 30") == "lock"
    assert filer.classify("lock exit30") == "lock"
    assert filer.classify("OOMKilled") == "oom"
    assert filer.classify("evicted DiskPressure") == "infra"
    assert filer.classify("exit 255 unknown") == "infra"
    assert filer.classify("build exit 255") == "infra"
    assert filer.classify("node-pressure killed") == "infra"
    assert filer.classify("fetch-source exit 1") == "fetch"
    assert filer.classify("git clone failed") == "fetch"
    assert filer.classify("push exit 1") == "push"
    assert filer.classify("exit 125 unexpected") == "other"
    assert filer.classify(None) == "other"


def test_labels_for_failure_never_self_grants_on_ambiguous_or_second_repeat():
    assert filer.labels_for_failure("build") == [
        "konflux",
        "build-failure",
        "approved-direction",
    ]
    assert filer.labels_for_failure("build", repeat_count=1) == [
        "konflux",
        "build-failure",
        "approved-direction",
    ]
    assert filer.labels_for_failure("build", repeat_count=2) == [
        "konflux",
        "build-failure",
        "needs-human",
    ]
    assert filer.labels_for_failure("lock") == [
        "konflux",
        "build-failure",
        "needs-human",
    ]
    assert filer.labels_for_failure("oom") == [
        "konflux",
        "build-failure",
        "needs-human",
    ]
    assert "approved-direction" not in filer.labels_for_failure("lock")
    assert "approved-direction" not in filer.labels_for_failure("oom")


def test_spec_path_resolution_and_validation(tmp_path: Path):
    assert filer.spec_path_for("containerd", repo_root=ROOT) == "packages/containerd/containerd.spec"
    assert (
        filer.spec_path_for("malcontent-bootstrap", repo_root=ROOT)
        == "packages/malcontent-bootstrap/malcontent.spec"
    )
    assert filer.spec_path_for("nonexistent-pkg", repo_root=tmp_path) == (
        "packages/nonexistent-pkg/nonexistent-pkg.spec"
    )
    assert filer.spec_path_for("appstream", repo_root=None) == "packages/appstream/appstream.spec"
    for bad in ("", "../etc", "a/b", "a\\b", "."):
        with pytest.raises(ValueError):
            filer.spec_path_for(bad)


def test_extract_log_excerpt_prefers_real_logs_and_bounds_tail():
    long_log = "\n".join(f"line-{i:04d} compiler diagnostic" for i in range(400))
    excerpt, has_real = filer.extract_log_excerpt(
        {"log_excerpt": long_log, "cause": "build exit1"}, max_chars=200
    )
    assert has_real is True
    assert len(excerpt) <= 200
    assert "line-0399" in excerpt

    excerpt_list, has_real_list = filer.extract_log_excerpt(
        {"logs": ["first", "second error"]}, max_chars=200
    )
    assert has_real_list is True
    assert excerpt_list == "first\nsecond error"

    excerpt_pod, has_real_pod = filer.extract_log_excerpt(
        {"pod_log": "rpmbuild: error: test failed"}, max_chars=200
    )
    assert has_real_pod is True
    assert excerpt_pod == "rpmbuild: error: test failed"

    fallback, has_real_fb = filer.extract_log_excerpt(
        {"log_excerpt": "   ", "cause": "build exit1"}
    )
    assert has_real_fb is False
    assert fallback == "build exit1"

    empty_fb, has_real_empty = filer.extract_log_excerpt({})
    assert has_real_empty is False
    assert empty_fb == "(no log excerpt captured)"


def test_issue_body_contains_hive_ready_fields_and_safe_fence():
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
    assert filer.marker("containerd", "build") in body
    assert filer.run_marker("containerd-on-pr-9x2") in body
    assert "`packages/containerd/containerd.spec`" in body
    assert "Pod log excerpt captured from CronJob snapshot (2026-12-18T18:43:00Z):" in body
    assert "````" in body
    assert "FAIL: TestRuntimeWithNonEmptyMaxEnvProcs" in body
    assert "`just check` and `just test` pass" in body
    assert "AGENTS.md" in body
    assert ".agents/skills/build-failure-triage/SKILL.md" in body
    assert "/test containerd" in body
    assert "projectbluefin/utah-packages" in body
    assert "hanthor/utah-packages#1" not in body
    assert "auto-closes when `containerd` next succeeds on Konflux" in body
    assert "normal Hive trust tiers" in body

    lock_failure = {
        "package": "appstream",
        "class": "lock",
        "run": make_run("appstream", "Failed", "lock exit30", pr_url="https://github.com/projectbluefin/utah-packages/pull/1542"),
    }
    lock_body = filer.issue_body(lock_failure, repo_root=ROOT)
    assert "`needs-human`" in lock_body
    assert "No pod log excerpt was captured" in lock_body
    assert "comment `/test appstream` on https://github.com/projectbluefin/utah-packages/pull/1542." in lock_body


def test_plan_filters_real_failures_and_routes_labels():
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
    assert list(by_pkg) == ["appstream", "containerd", "webkitgtk"]
    assert by_pkg["containerd"]["labels"] == ["konflux", "build-failure", "approved-direction"]
    assert by_pkg["appstream"]["labels"] == ["konflux", "build-failure", "needs-human"]
    assert by_pkg["webkitgtk"]["labels"] == ["konflux", "build-failure", "needs-human"]
    assert [item["package"] for item in planned["to_close"]] == ["bash"]
    assert {item["package"] for item in planned["skipped"]} == {"fastfetch", "cdparanoia"}


def test_plan_latest_wins_cap_and_max_claimed():
    # Latest run wins (git recovered); 15 lock failures exercise cap=10 without hitting max_claimed.
    lock_snap = {
        "pipelineruns": [
            make_run("git", "Failed", "build exit1", started="2026-12-18T10:00:00Z"),
            make_run("git", "Succeeded", "", started="2026-12-18T18:00:00Z"),
        ]
        + [make_run(f"pkg-{i:02d}", "Failed", "lock exit30") for i in range(15)]
    }
    planned = filer.plan(lock_snap, cap=10, max_claimed=3)
    assert len(planned["to_create"]) == 10
    assert [item["package"] for item in planned["to_close"]] == ["git"]
    assert len(planned["skipped"]) == 5
    assert all(item["reason"] == "over-cap" for item in planned["skipped"])

    # Build failures respect max_claimed across already-claimed and open queued-claimable issues.
    existing = [
        {
            "number": 1543,
            "state": "OPEN",
            "body": "tracking issue",
            "labels": [{"name": "konflux"}, {"name": "stage/020-claimed"}, {"name": "hive/claimed-by-human"}],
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
    assert planned_builds["in_flight"] == {
        "claimed": 1,
        "queued_claimable": 1,
        "projected_claimable": 3,
        "max_claimed": 3,
    }
    # 1 claimable slot left -> alpha admitted, beta deferred by max-claimed, gamma (needs-human) admitted.
    assert [item["package"] for item in planned_builds["to_create"]] == ["alpha", "gamma"]
    assert planned_builds["skipped"] == [
        {"package": "beta", "class": "build", "reason": "max-claimed"}
    ]


def test_plan_dedupes_open_issues_and_handles_repeat_reopen_and_escalation():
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
        # Closed issue with 0 prior repeats -> 1st repeat reopens with approved-direction.
        make_issue(
            1560,
            "first-repeat",
            "build",
            state="CLOSED",
            labels=["konflux", "build-failure", "approved-direction"],
            run_name="first-repeat-run-1",
        ),
        # Closed issue with 1 prior repeat marker -> 2nd repeat escalates to needs-human & removes approved-direction.
        make_issue(
            1561,
            "second-repeat",
            "build",
            state="CLOSED",
            labels=["konflux", "build-failure", "approved-direction"],
            run_name="second-repeat-run-1",
            comments=[f"{filer.repeat_marker(1)}\n{filer.run_marker('second-repeat-run-2')}\nfailed"],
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

    assert [u["package"] for u in planned["unchanged"]] == ["appstream", "manual-close"]
    assert [(c["package"], c["issue_number"]) for c in planned["to_comment"]] == [
        ("containerd", 1539)
    ]
    assert [(c["package"], c["issue_number"]) for c in planned["to_close"]] == [
        ("recovered", 1563)
    ]

    reopens = {r["package"]: r for r in planned["to_reopen"]}
    assert set(reopens) == {"first-repeat", "second-repeat"}
    assert reopens["first-repeat"]["repeat_count"] == 1
    assert reopens["first-repeat"]["escalated"] is False
    assert reopens["first-repeat"]["labels"] == ["konflux", "build-failure", "approved-direction"]
    assert reopens["first-repeat"]["remove_labels"] == []

    assert reopens["second-repeat"]["repeat_count"] == 2
    assert reopens["second-repeat"]["escalated"] is True
    assert reopens["second-repeat"]["labels"] == ["konflux", "build-failure", "needs-human"]
    assert reopens["second-repeat"]["remove_labels"] == ["approved-direction"]


def test_reopen_respects_cap_and_max_claimed():
    existing = [
        make_issue(10, "a", "build", state="CLOSED", labels=["konflux", "build-failure"], run_name="a-1"),
        make_issue(11, "b", "build", state="CLOSED", labels=["konflux", "build-failure"], run_name="b-1"),
    ]
    snap = {
        "pipelineruns": [
            make_run("a", "Failed", "build exit1", name="a-2"),
            make_run("b", "Failed", "build exit1", name="b-2"),
        ]
    }
    cap_limited = filer.plan(snap, cap=1, max_claimed=5, existing_issues=existing)
    assert [r["package"] for r in cap_limited["to_reopen"]] == ["a"]
    assert cap_limited["skipped"] == [{"package": "b", "class": "build", "reason": "over-cap"}]

    claim_limited = filer.plan(snap, cap=10, max_claimed=1, existing_issues=existing)
    assert [r["package"] for r in claim_limited["to_reopen"]] == ["a"]
    assert claim_limited["skipped"] == [{"package": "b", "class": "build", "reason": "max-claimed"}]


def test_apply_executes_gh_commands_for_create_reopen_escalate_comment_close():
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
            labels=["konflux", "build-failure", "approved-direction"],
            run_name="esc-1",
            comments=[f"{filer.repeat_marker(1)}\n{filer.run_marker('esc-2')}"],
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

    assert result["filed"] == ["https://github.com/projectbluefin/utah-packages/issues/203"]
    assert result["reopened"] == [201]
    assert result["escalated"] == [201]
    assert result["updated"] == [200]
    assert result["closed"] == [202]

    # Missing labels (approved-direction, needs-human) were created.
    created_labels = [c[2] for c in calls if c[:2] == ("label", "create")]
    assert created_labels == ["approved-direction", "needs-human"]

    # Escalated reopen removed approved-direction and added needs-human.
    edit_calls = [c for c in calls if c[:2] == ("issue", "edit")]
    assert len(edit_calls) == 1
    assert "--remove-label" in edit_calls[0]
    assert "approved-direction" in edit_calls[0]
    assert "needs-human" in edit_calls[0][edit_calls[0].index("--add-label") + 1]

    # Auto-close posted resolved marker.
    close_calls = [c for c in calls if c[:2] == ("issue", "close")]
    assert len(close_calls) == 1
    assert filer.resolved_marker("done-2") in close_calls[0][-1]


def test_cli_dry_run_and_json_and_validation(tmp_path: Path):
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
    assert "DRY-RUN" in proc.stdout
    assert "CREATE Konflux build failure: containerd (build)" in proc.stdout
    assert "labels=['konflux', 'build-failure', 'approved-direction']" in proc.stdout
    assert "packages/containerd/containerd.spec" in proc.stdout
    assert "TestRuntimeWithNonEmptyMaxEnvProcs" in proc.stdout
    assert "CREATE Konflux build failure: appstream (lock)" in proc.stdout
    assert "labels=['konflux', 'build-failure', 'needs-human']" in proc.stdout
    assert "Would auto-close for succeeded: ['bash']" in proc.stdout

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
    assert len(data["to_create"]) == 2
    assert "packages/containerd/containerd.spec" in data["to_create"][1]["body"]

    # Missing snapshot fails cleanly.
    env = {k: v for k, v in os.environ.items() if k != "KONFLUX_STATUS_FILE"}
    proc_missing = subprocess.run(
        [sys.executable, str(ROOT / "tools/konflux_issue_filer.py")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc_missing.returncode != 0
    assert "KONFLUX_STATUS_FILE" in proc_missing.stderr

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
    assert proc_bad_cap.returncode != 0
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
    assert proc_bad_max.returncode != 0


def test_format_dry_run_renders_reopen_comment_and_empty_create():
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
            labels=["konflux", "build-failure", "approved-direction"],
            run_name="reopen-1",
            comments=[f"{filer.repeat_marker(1)}\n{filer.run_marker('reopen-1b')}"],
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
    assert "Would create: (none)" in text
    assert "REOPEN+ESCALATE #301" in text
    assert "Escalating to `needs-human`" in text
    assert "COMMENT #300" in text
    assert "done-pkg (#302)" in text


def test_main_live_state_and_apply_with_fake_gh_on_path(tmp_path: Path):
    snap_file = tmp_path / "snapshot.json"
    snap_file.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-18T19:45:00Z",
                "pipelineruns": [
                    make_run("containerd", "Failed", "build exit1", name="containerd-pr-99", log_excerpt="fail")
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
    assert "CREATE Konflux build failure: containerd (build)" in proc_live.stdout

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
    assert applied["filed"] == ["https://github.com/projectbluefin/utah-packages/issues/999"]


def test_helper_edge_cases_and_in_process_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    assert filer.count_prior_repeats([]) == 0
    assert filer.issue_has_run({"body": "x", "comments": []}, "") is False
    assert filer.extract_log_excerpt({"cause": "   "}) == ("(no log excerpt captured)", False)
    assert filer.is_claimed_issue({"labels": ["konflux", "hive/claimed-by-scanner"]}) is True
    assert filer.is_open_claimable_konflux_issue({"state": "CLOSED", "labels": ["konflux"]}) is False
    assert (
        filer.is_open_claimable_konflux_issue(
            {"state": "OPEN", "labels": ["konflux", "build-failure", "approved-direction", "stage/020-claimed"]}
        )
        is False
    )
    assert filer.count_in_flight_konflux_issues([{"state": "OPEN", "labels": ["other"]}]) == (0, 0)
    assert filer.issue_has_run({"body": "", "comments": [filer.run_marker("r-1")]}, "r-1") is True

    snap_file = tmp_path / "snap.json"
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
    assert filer.main(["--snapshot", str(snap_file)]) == 0
    out = capsys.readouterr().out
    assert "CREATE Konflux build failure: containerd (build)" in out
    assert filer.main(["--snapshot", str(snap_file), "--json"]) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["to_create"][0]["title"] == "Konflux build failure: containerd (build)"
