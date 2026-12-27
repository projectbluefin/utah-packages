#!/usr/bin/env python3
"""config-packages.md lists the systemd-presets subpackage in its table."""

from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "skills" / "config-packages.md"


class ConfigPackageDocs(unittest.TestCase):
    def test_adopted_table_lists_the_systemd_presets_subpackage(self):
        rows = [
            line for line in DOC.read_text().splitlines()
            if line.startswith("| `bluefin/systemd-presets` |")
        ]
        self.assertEqual(len(rows), 1, "no systemd-presets row in the Adopted table")
        self.assertIn("`dakota-config-systemd-presets`", rows[0])
        self.assertIn("80-bootc.preset", rows[0])
        self.assertIn("80-cups-lpd.preset", rows[0])


if __name__ == "__main__":
    unittest.main()
