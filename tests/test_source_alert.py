"""The tracking issue for downloads that do not match their lock (#1604)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools.source_alert import main, previous_findings

URL = "https://github.example/run/1"
MISMATCH = {
    "package": "changed", "result": "accepted", "resolved_url": "https://mirror.example/a",
    "mismatches": [{"url": "https://up.example/a", "expected": "e" * 128, "actual": "a" * 128}],
}
REJECTED = {"package": "broken", "result": "rejected", "error": "404 from `@somebody`\n# heading"}
GOOD = {"package": "fine", "result": "accepted"}


class SourceAlertTests(unittest.TestCase):
    def run_tool(self, *reports: dict, complete: bool = True, previous: str | None = None) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "reports").mkdir()
            for report in reports:
                (root / "reports" / f"{report['package']}.json").write_text(json.dumps(report))
            if complete:
                (root / "reports" / "unavailable.json").write_text("[]")
            (root / "locks.json").write_text(
                json.dumps({"packages": [{"name": name} for name in ("broken", "changed", "fine")]})
            )
            argv = ["--reports", str(root / "reports"), "--config", str(root / "locks.json"),
                    "--run-url", URL, "--output", str(root / "body.md")]
            if previous is not None:
                (root / "previous.md").write_text(previous)
                argv += ["--previous", str(root / "previous.md")]
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                self.assertEqual(main(argv), 0)
            return printed.getvalue().strip(), (root / "body.md").read_text()

    def test_opens_an_issue_that_names_both_digests_and_the_backup(self) -> None:
        action, body = self.run_tool(MISMATCH, GOOD)
        self.assertEqual(action, "open")
        for text in ("**changed**", "a" * 128, "e" * 128, "https://mirror.example/a", URL):
            self.assertIn(text, body)
        self.assertNotIn("fine", body)
        self.assertEqual(previous_findings(body), {"rejected": [], "mismatched": ["changed"]})

    def test_does_nothing_when_every_source_is_good(self) -> None:
        self.assertEqual(self.run_tool(GOOD)[0], "none")

    def test_comments_only_when_the_list_changes(self) -> None:
        _, body = self.run_tool(MISMATCH)
        self.assertEqual(self.run_tool(MISMATCH, previous=body)[0], "update")
        self.assertEqual(self.run_tool(MISMATCH, REJECTED, previous=body)[0], "comment")

    def test_closes_only_after_a_complete_clean_run(self) -> None:
        _, body = self.run_tool(MISMATCH)
        clean = {"package": "changed", "result": "accepted"}
        self.assertEqual(self.run_tool(GOOD, clean, previous=body)[0], "close")
        self.assertEqual(self.run_tool(GOOD, clean, complete=False, previous=body)[0], "none")

    def test_a_package_whose_hosts_are_down_stays_listed(self) -> None:
        """Nobody saw its bytes, so the issue must not close (review of #1606)."""
        _, body = self.run_tool(MISMATCH)
        down = {"package": "changed", "result": "unavailable", "error": "timed out"}
        action, body = self.run_tool(GOOD, down, previous=body)
        self.assertEqual(action, "update")
        self.assertEqual(previous_findings(body)["mismatched"], ["changed"])

    def test_a_package_that_left_the_lock_is_dropped(self) -> None:
        _, body = self.run_tool(MISMATCH)
        self.assertEqual(self.run_tool(GOOD, previous=body.replace("changed", "removed"))[0], "close")

    def test_a_stopped_run_keeps_what_it_did_not_reach(self) -> None:
        _, body = self.run_tool(MISMATCH)
        action, body = self.run_tool(REJECTED, complete=False, previous=body)
        self.assertEqual(action, "comment")
        self.assertIn("stopped early", body)
        self.assertEqual(previous_findings(body), {"rejected": ["broken"], "mismatched": ["changed"]})

    def test_a_stopped_run_still_opens_an_issue(self) -> None:
        """A possible tampered upstream must not wait for a run that finishes (#1604)."""
        action, body = self.run_tool(MISMATCH, complete=False)
        self.assertEqual(action, "open")
        self.assertIn("stopped early", body)
        self.assertEqual(previous_findings(body), {"rejected": [], "mismatched": ["changed"]})

    def test_a_mismatch_without_a_usable_backup_is_listed_only_as_rejected(self) -> None:
        """No backup was used, so the issue must not say that builds are safe."""
        action, body = self.run_tool(dict(REJECTED, mismatches=MISMATCH["mismatches"]))
        self.assertEqual(action, "open")
        self.assertNotIn("Built from a backup", body)
        self.assertEqual(previous_findings(body), {"rejected": ["broken"], "mismatched": []})

    def test_a_host_wide_failure_still_fits_in_an_issue(self) -> None:
        many = [dict(REJECTED, package=f"package-{n}", error="x" * 600) for n in range(200)]
        _, body = self.run_tool(*many)
        self.assertLess(len(body), 65_536)
        self.assertIn("**package-199**", body)

    def test_upstream_text_cannot_add_markup(self) -> None:
        _, body = self.run_tool(REJECTED)
        self.assertIn("`404 from '@somebody' # heading`", body)
        self.assertNotIn("\n# heading", body)
