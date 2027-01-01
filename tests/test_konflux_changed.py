"""Konflux may skip a package only when its published build is proven current."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import factory_state, konflux_changed


def labels(**state) -> dict:
    return {factory_state.LABEL: json.dumps(state)}


class KonfluxChangedTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for path, text in {
            "packages/demo/demo.spec": "Name: demo\n",
            "config/buildroot-image": "example.invalid/root@sha256:1\n",
            "config/hummingbird.repo": "[hummingbird]\n",
        }.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text)
        self.entries = {"demo": {"name": "demo", "version": "1"},
                        "other": {"name": "other", "version": "1"}}
        locks = patch.object(konflux_changed, "source_locks", lambda root: self.entries)
        locks.start()
        self.addCleanup(locks.stop)
        self.published = self.digest()

    def digest(self) -> str:
        return factory_state.input_digest(
            self.root, self.entries["demo"], factory_state.shared_digest(self.root))

    def builds(self, package="demo", **state) -> bool:
        state = state or {"inputs": {"demo": self.published}}
        return konflux_changed.must_build(package, labels(**state), self.root)[0]

    def test_an_unchanged_package_is_skipped(self):
        self.assertFalse(self.builds())

    def test_another_packages_version_update_does_not_build_this_one(self):
        self.entries["other"]["version"] = "2"
        self.assertFalse(self.builds())

    def test_a_change_to_any_recorded_input_builds(self):
        for path in ("packages/demo/demo.spec", "packages/demo/new.patch",
                     "config/buildroot-image", "config/hummingbird.repo"):
            with self.subTest(path=path):
                file = self.root / path
                before = file.read_text() if file.exists() else None
                file.write_text("changed\n")
                self.assertTrue(self.builds())
                file.unlink() if before is None else file.write_text(before)
        self.assertFalse(self.builds())
        self.entries["demo"]["version"] = "2"
        self.assertTrue(self.builds())

    def test_a_failed_or_withheld_package_builds(self):
        inputs = {"demo": self.published}
        self.assertTrue(self.builds(inputs=inputs, failed={"demo": self.published}))
        self.assertTrue(self.builds(inputs=inputs, withheld={"demo": self.published}))
        self.assertTrue(self.builds(inputs={}, failed={"demo": self.published}))

    def test_an_unknown_state_builds(self):
        self.assertTrue(self.builds(inputs={"other": "0"}))
        self.assertTrue(self.builds("missing"))
        self.assertTrue(konflux_changed.must_build("demo", {}, self.root)[0])

    def run_main(self, *argv, fetch) -> tuple[int, str]:
        with patch.object(subprocess, "run", side_effect=fetch), \
                patch.object(konflux_changed.time, "sleep"), \
                patch.object(konflux_changed, "ROOT", self.root), \
                patch.object(konflux_changed.must_build, "__defaults__", (self.root,)), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            return konflux_changed.main(list(argv)), out.getvalue()

    def config(self, state: dict) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], 0, json.dumps({"config": {"Labels": labels(**state)}}))

    def test_the_result_has_no_newline(self):
        # Tekton would keep it, and "false\n" would never equal "false".
        current = self.config({"inputs": {"demo": self.published}})
        self.assertEqual(self.run_main("demo", fetch=[current]), (0, "false"))
        self.assertEqual(self.run_main("demo", fetch=[self.config({"inputs": {}})]), (0, "true"))

    def test_a_registry_that_recovers_still_skips(self):
        down = subprocess.CalledProcessError(1, "oras", stderr="503")
        current = self.config({"inputs": {"demo": self.published}})
        self.assertEqual(self.run_main("demo", fetch=[down, current]), (0, "false"))

    def test_an_unreadable_registry_builds(self):
        for error in (subprocess.CalledProcessError(1, "oras", stderr="503"),
                      subprocess.TimeoutExpired("oras", 60), FileNotFoundError("oras")):
            with self.subTest(error=error):
                self.assertEqual(self.run_main("demo", fetch=[error] * 3), (0, "true"))
        broken = subprocess.CompletedProcess([], 0, "not json")
        self.assertEqual(self.run_main("demo", fetch=[broken] * 3), (0, "true"))


if __name__ == "__main__":
    unittest.main()
