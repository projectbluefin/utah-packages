#!/usr/bin/env python3
"""glycin names its own loaders by path in the build and the test step."""

from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent
PATCH = ROOT / "packages" / "glycin" / "0005-build-loaders-by-path.patch"
BY_PATH = "'path+file://' + meson.project_source_root() / 'glycin-loaders' / loader"


class GlycinLoaderTestArgs(unittest.TestCase):
    def test_build_and_test_steps_both_name_loaders_by_path(self):
        added = [
            line for line in PATCH.read_text().splitlines()
            if line.startswith("+") and BY_PATH in line
        ]
        self.assertEqual(len(added), 2, "build and test steps must both use the path")
        self.assertTrue(any("test_args +=" in line for line in added))


if __name__ == "__main__":
    unittest.main()
