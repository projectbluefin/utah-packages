"""Refusal and drift paths of tools/gen_tekton.py.

tests/test_konflux_tekton.py runs `gen_tekton.py --check` against the
committed cohort, which only ever exercises the in-sync answer. These tests
build a throwaway repository root so the cohort checks and the --check drift
report run too: a generator that stopped reporting drift, or that accepted a
duplicate or missing package, would otherwise pass the suite unnoticed.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "gen_tekton.py"

spec = importlib.util.spec_from_file_location("gen_tekton", SCRIPT)
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)

PIN = "quay.io/example/konflux-tools@sha256:" + "0" * 64


class FakeRoot:
    """A minimal repository root: packages, a cohort, a step-image pin."""

    def __init__(self, cohort: str, packages: list[str]):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name)
        for name in packages:
            (self.path / "packages" / name).mkdir(parents=True)
        config = self.path / "config"
        config.mkdir()
        (config / "konflux-cohort.txt").write_text(cohort)
        (config / "konflux-tools-image").write_text(PIN + "\n")
        (self.path / ".tekton" / "tasks").mkdir(parents=True)
        self._patch = mock.patch.object(gen, "ROOT", self.path)

    @property
    def cohort(self) -> Path:
        return self.path / "config" / "konflux-cohort.txt"

    def __enter__(self) -> "FakeRoot":
        self._patch.start()
        return self

    def __exit__(self, *exc) -> None:
        self._patch.stop()
        self._tmp.cleanup()


def run_main(*argv: str) -> tuple[int, str]:
    err = io.StringIO()
    with mock.patch.object(sys, "argv", ["gen_tekton.py", *argv]), \
            contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(err):
        code = gen.main()
    return code, err.getvalue()


class LoadCohortTests(unittest.TestCase):
    def test_blank_lines_and_comments_split_shards(self):
        with FakeRoot("# shard one\nalpha\nbeta\n\ngamma\n",
                      ["alpha", "beta", "gamma"]) as root:
            self.assertEqual(gen.load_cohort(root.cohort),
                             [["alpha", "beta"], ["gamma"]])

    def test_empty_cohort_is_refused(self):
        with FakeRoot("# nothing here\n\n", []) as root:
            with self.assertRaisesRegex(ValueError, "cohort is empty"):
                gen.load_cohort(root.cohort)

    def test_oversized_shard_is_refused(self):
        names = [f"pkg{i}" for i in range(gen.MAX_PER_FILE + 1)]
        with FakeRoot("\n".join(names) + "\n", names) as root:
            with self.assertRaisesRegex(ValueError, f"max {gen.MAX_PER_FILE}"):
                gen.load_cohort(root.cohort)

    def test_full_shard_is_accepted(self):
        names = [f"pkg{i}" for i in range(gen.MAX_PER_FILE)]
        with FakeRoot("\n".join(names) + "\n", names) as root:
            self.assertEqual(gen.load_cohort(root.cohort), [names])

    def test_package_listed_in_two_shards_is_refused(self):
        with FakeRoot("alpha\n\nbeta\nalpha\n", ["alpha", "beta"]) as root:
            with self.assertRaisesRegex(ValueError, "duplicate package alpha"):
                gen.load_cohort(root.cohort)

    def test_package_without_a_recipe_is_refused(self):
        with FakeRoot("alpha\nghost\n", ["alpha"]) as root:
            with self.assertRaisesRegex(ValueError, "package ghost not found"):
                gen.load_cohort(root.cohort)


class DriftCheckTests(unittest.TestCase):
    def test_check_reports_missing_and_edited_files_without_writing(self):
        with FakeRoot("alpha\n\nbeta\n", ["alpha", "beta"]) as root:
            tekton = root.path / ".tekton"
            (tekton / "rpms-on-push.yaml").write_text("hand edited\n")
            code, err = run_main("--check")
            self.assertEqual(code, 1)
            self.assertIn("stale generated Konflux files", err)
            self.assertIn(".tekton/rpms-on-push.yaml", err)
            self.assertIn(".tekton/rpms-on-push-2.yaml", err)
            self.assertEqual((tekton / "rpms-on-push.yaml").read_text(),
                             "hand edited\n")
            self.assertFalse((tekton / "rpms-on-push-2.yaml").exists())

    def test_check_reports_a_leftover_shard_without_deleting_it(self):
        with FakeRoot("alpha\n", ["alpha"]) as root:
            self.assertEqual(run_main()[0], 0)
            leftover = root.path / ".tekton" / "rpms-on-pull-request.yaml"
            leftover.write_text("retired\n")
            code, err = run_main("--check")
            self.assertEqual(code, 1)
            self.assertIn(".tekton/rpms-on-pull-request.yaml", err)
            self.assertTrue(leftover.exists())

    def test_write_mode_regenerates_and_removes_leftovers(self):
        with FakeRoot("alpha\n\nbeta\n", ["alpha", "beta"]) as root:
            tekton = root.path / ".tekton"
            (tekton / "rpms-on-push.yaml").write_text("hand edited\n")
            leftover = tekton / "rpms-on-push-3.yaml"
            leftover.write_text("dropped shard\n")
            task = tekton / "tasks" / "build.yaml"
            task.write_text("steps:\n  - name: build\n    image: quay.io/old/image:latest\n")
            self.assertEqual(run_main()[0], 0)
            self.assertFalse(leftover.exists())
            self.assertIn(PIN, (tekton / "rpms-on-push-2.yaml").read_text())
            self.assertNotIn("hand edited", (tekton / "rpms-on-push.yaml").read_text())
            self.assertEqual(task.read_text(), f"steps:\n  - name: build\n    image: {PIN}\n")
            self.assertEqual(run_main("--check"), (0, ""))


if __name__ == "__main__":
    unittest.main()
