"""The alert issue for scheduled workflows that fail on main (#1755)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
RUN = "https://github.example/run/1"
NAME = "Bump upstream source locks"


def triggers(workflow: dict) -> dict:
    # PyYAML reads the bare `on:` key as the boolean True.
    return workflow.get("on", workflow.get(True))


def alert() -> dict:
    return yaml.safe_load((WORKFLOWS / "ci-alert.yml").read_text())


class CiAlertContractTests(unittest.TestCase):
    def test_every_watched_name_is_a_scheduled_workflow(self) -> None:
        # workflow_run matches by name, so a renamed workflow silently drops out.
        scheduled = [
            workflow["name"]
            for workflow in (yaml.safe_load(path.read_text()) for path in sorted(WORKFLOWS.glob("*.yml")))
            if "schedule" in triggers(workflow)
        ]
        watched = triggers(alert())["workflow_run"]["workflows"]
        self.assertIn(NAME, watched)
        for name in watched:
            self.assertEqual(scheduled.count(name), 1, name)

    def test_it_can_only_write_issues_and_checks_out_nothing(self) -> None:
        workflow = alert()
        self.assertEqual(workflow["permissions"], {})
        self.assertEqual(list(workflow["jobs"]), ["alert"])
        job = workflow["jobs"]["alert"]
        self.assertEqual(job["permissions"], {"contents": "read", "issues": "write"})
        for step in job["steps"]:
            self.assertNotIn("actions/checkout", step.get("uses", ""))


class CiAlertStepTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        gh = self.root / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['CALLS'], 'a') as calls:\n"
            "    calls.write(json.dumps(args) + '\\n')\n"
            "if args[:2] == ['issue', 'view']:\n"
            "    print(os.environ['STATE'])\n"
        )
        gh.chmod(0o755)
        self.script = alert()["jobs"]["alert"]["steps"][-1]["run"]

    def run_step(self, conclusion: str, existing: str = "", state: str = "") -> list[list[str]]:
        """Run the step and return the gh calls that change an issue."""
        calls = self.root / "calls.jsonl"
        calls.write_text("")
        env = {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}", "CALLS": str(calls),
               "NAME": NAME, "CONCLUSION": conclusion, "RUN_URL": RUN, "EXISTING": existing, "STATE": state}
        result = subprocess.run(["bash", "-c", self.script], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        made = [json.loads(line) for line in calls.read_text().splitlines()]
        return [call for call in made if call[:2] != ["issue", "view"]]

    def test_a_first_failure_opens_the_issue_the_lookup_searches_for(self) -> None:
        title = alert()["jobs"]["alert"]["steps"][0]["with"]["title"]
        title = title.replace("${{ github.event.workflow_run.name }}", NAME)
        self.assertEqual(
            self.run_step("failure"),
            [["issue", "create", "--title", title, "--body", f"Failed run: {RUN}"]],
        )

    def test_a_repeat_failure_comments_on_the_open_issue(self) -> None:
        self.assertEqual(
            self.run_step("timed_out", existing="7", state="OPEN"),
            [["issue", "comment", "7", "--body", f"Failed run: {RUN}"]],
        )

    def test_a_new_failure_reopens_the_closed_issue(self) -> None:
        self.assertEqual(
            self.run_step("failure", existing="7", state="CLOSED"),
            [["issue", "reopen", "7"], ["issue", "comment", "7", "--body", f"Failed run: {RUN}"]],
        )

    def test_success_closes_the_open_issue(self) -> None:
        self.assertEqual(
            self.run_step("success", existing="7", state="OPEN"),
            [["issue", "close", "7", "--comment", f"{NAME} is green again: {RUN}"]],
        )

    def test_success_with_nothing_open_changes_nothing(self) -> None:
        self.assertEqual(self.run_step("success"), [])
        self.assertEqual(self.run_step("success", existing="7", state="CLOSED"), [])


if __name__ == "__main__":
    unittest.main()
