#!/usr/bin/env python3
"""A passing maintainer-run Canary refreshes the fork pull request's own failed Canary once."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools import fork_canary

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "canary-fork-on-approve.yml"

PROOF = "2026-12-01T12:00:00Z"


def run(id=1, status="completed", conclusion="failure", created="2026-12-01T10:00:00Z",
        started="2026-12-01T10:00:00Z", updated="2026-12-01T10:30:00Z"):
    return {"id": id, "status": status, "conclusion": conclusion, "created_at": created,
            "run_started_at": started, "updated_at": updated}


class RefreshTests(unittest.TestCase):
    def test_a_failure_before_the_proof_is_rerun(self):
        self.assertEqual(fork_canary.refresh_run([run()], PROOF)[0], "1")

    def test_the_newest_run_decides(self):
        runs = [run(1), run(2, created="2026-12-01T11:00:00Z", conclusion="success")]
        self.assertIsNone(fork_canary.refresh_run(runs, PROOF)[0])

    def test_a_green_run_is_left_alone(self):
        self.assertIsNone(fork_canary.refresh_run([run(conclusion="success")], PROOF)[0])

    def test_a_run_attempt_started_after_the_proof_is_not_rerun_again(self):
        again = run(started="2026-12-01T12:05:00Z", updated="2026-12-01T12:10:00Z")
        self.assertIsNone(fork_canary.refresh_run([again], PROOF)[0])

    def test_a_failure_after_the_proof_is_left_alone(self):
        self.assertIsNone(fork_canary.refresh_run([run(updated="2026-12-01T12:30:00Z")], PROOF)[0])

    def test_nothing_to_do_without_a_proof_or_a_run(self):
        self.assertIsNone(fork_canary.refresh_run([run()], "")[0])
        self.assertIsNone(fork_canary.refresh_run([], PROOF)[0])

    def test_a_running_run_is_left_alone(self):
        self.assertIsNone(fork_canary.refresh_run([run(status="in_progress", conclusion=None)], PROOF)[0])

    def test_a_cancelled_run_is_left_alone(self):
        # Only a failure is re-run; a cancelled run was stopped on purpose.
        run_id, why = fork_canary.refresh_run([run(conclusion="cancelled")], PROOF)
        self.assertIsNone(run_id)
        self.assertIn("cancelled, not a failure", why)


class RefreshCommandTests(unittest.TestCase):
    """The workflow reads `rerun=<id>` from stdout; anything else must not start a re-run."""

    def refresh(self, runs, proof_at=PROOF):
        with tempfile.TemporaryDirectory() as tmp:
            runs_json = Path(tmp) / "pr-runs.json"
            runs_json.write_text(json.dumps(runs))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                status = fork_canary.main(["refresh", "--runs-json", str(runs_json), "--proof-at", proof_at])
        return status, out.getvalue().splitlines()

    def test_a_failure_before_the_proof_prints_the_run_to_rerun(self):
        self.assertEqual(self.refresh([run(id=4242)]), (0, ["rerun=4242"]))

    def test_nothing_to_rerun_prints_a_skip_and_no_rerun_line(self):
        status, lines = self.refresh([run(conclusion="success")])
        self.assertEqual(status, 0)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("skip: "), lines)
        self.assertFalse(any(line.startswith("rerun=") for line in lines))

    def test_no_proof_prints_a_skip(self):
        self.assertEqual(self.refresh([run()], proof_at=""),
                         (0, ["skip: no passing maintainer-run Canary to refresh from"]))

    def test_the_runs_json_and_proof_are_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            fork_canary.main(["refresh", "--proof-at", PROOF])
        self.assertNotEqual(raised.exception.code, 0)


class WorkflowTests(unittest.TestCase):
    def test_the_scheduler_refreshes_instead_of_skipping_on_a_proof(self):
        text = WORKFLOW.read_text()
        self.assertIn("tools/fork_canary.py refresh", text)
        self.assertIn('gh run rerun "$rerun" -R "$REPOSITORY" --failed', text)
        self.assertIn("event=pull_request&head_sha=${head}", text)

    def test_a_refused_rerun_does_not_stop_the_loop(self):
        text = WORKFLOW.read_text()
        self.assertRegex(
            text,
            r'gh run rerun "\$rerun" -R "\$REPOSITORY" --failed \\\n\s+\|\| echo "::warning title=fork canary::could not re-run',
        )

    def test_the_refresh_runs_before_the_already_dispatched_skip(self):
        # A dispatched canary-fork-pr.yml whose copy step failed (#1304) is in
        # started.txt; the refresh must still reach that head.
        text = WORKFLOW.read_text()
        self.assertLess(text.index("tools/fork_canary.py refresh"), text.index("started.txt; then"))

    def test_a_maintainer_run_in_any_state_still_stops_a_dispatch(self):
        # Only a passing run counts as proof; a failed or running one must still
        # skip, so the scheduler neither retries nor duplicates it.
        text = WORKFLOW.read_text()
        any_state = ("canary.yml/runs?event=workflow_dispatch&branch=canary/pr-${pr}"
                     "&head_sha=${head}&per_page=1")
        self.assertIn(any_state, text)
        self.assertLess(text.index(any_state), text.index("gh workflow run canary-fork-pr.yml"))


if __name__ == "__main__":
    unittest.main()
