"""The tracking issue for generate sources behind Fedora (#1716)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools.generated_behind import (
    compare, decide, dakota_versions, fedora_version, main, nvr_version, previous_state, version_key,
)

LOCKS = {
    "hplip": {"version": "3.26.6", "generate": {}},
    "gpm": {"version": "1.20.7", "generate": {}},
    "tealdeer": {"version": "1.8.1", "generate": {}},
    "kanata": {"version": "1.12.0", "generate": {}},
    "snap": {"version": "0^%{gitdate}git%{shortcommit}", "generate": {}},
    "plain": {"version": "1.0", "url": "https://x"},
}
FEDORA = {"hplip": "3.26.10", "gpm": "1.20.7", "snap": "2.0"}


def lookup(name):
    if name == "broken":
        raise OSError("down")
    return FEDORA.get(name)


class Response:
    def __init__(self, document):
        self.document = document

    def __enter__(self):
        return io.StringIO(json.dumps(self.document))

    def __exit__(self, *args):
        return False


class CompareTests(unittest.TestCase):
    def test_states(self):
        got = compare(LOCKS, {"tealdeer": "1.9.1"}, lookup)
        self.assertEqual(got["hplip"]["state"], "behind")
        self.assertEqual(got["hplip"]["newest"], "3.26.10")
        self.assertEqual(got["gpm"]["state"], "current")
        self.assertEqual((got["tealdeer"]["state"], got["tealdeer"]["source"]), ("behind", "Dakota"))
        self.assertEqual(got["kanata"]["state"], "uncovered")
        self.assertEqual(got["snap"]["state"], "uncovered")
        self.assertNotIn("plain", got)

    def test_numeric_not_text_order(self):
        self.assertGreater(version_key("3.26.10"), version_key("3.26.6"))

    def test_failed_lookup_is_not_current(self):
        got = compare({"broken": {"version": "1", "generate": {}}}, {}, lookup)
        self.assertEqual(got["broken"]["state"], "failed")

    def test_nvr(self):
        self.assertEqual(nvr_version("hplip-3.26.10-1.fc44", "hplip"), "3.26.10")
        self.assertIsNone(nvr_version("other-1-1.fc44", "hplip"))

    def test_fedora_version_takes_newest(self):
        document = {"updates": [
            {"builds": [{"nvr": "hplip-3.26.6-2.fc44"}]},
            {"builds": [{"nvr": "hplip-3.26.10-1.fc44"}, {"nvr": "hplip-libs-9-1.fc44"}]},
        ]}
        self.assertEqual(fedora_version("hplip", lambda *a, **k: Response(document)), "3.26.10")
        self.assertIsNone(fedora_version("none", lambda *a, **k: Response({"updates": []})))

    def test_dakota_drops_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "d.tsv"
            path.write_text("element\tname\tin_image\tsources\tversion\n"
                            "a.bst\tgood\tyes\tremote\t1.9.1\n"
                            "b.bst\thash\tyes\tanitya\t" + "f" * 64 + "\n"
                            "c.bst\tout\tno\tremote\t2.0\n")
            self.assertEqual(dakota_versions(path), {"good": "1.9.1"})


class DecideTests(unittest.TestCase):
    def test_actions(self):
        self.assertEqual(decide([], [], False, False), "none")
        self.assertEqual(decide(["a"], [], False, False), "open")
        self.assertEqual(decide(["a"], ["a"], False, True), "update")
        self.assertEqual(decide(["a", "b"], ["a"], False, True), "comment")
        self.assertEqual(decide([], ["a"], False, True), "close")

    def test_failed_lookup_never_closes(self):
        self.assertEqual(decide([], ["a"], True, True), "none")
        self.assertEqual(decide(["a"], ["a"], True, True), "none")
        self.assertEqual(decide(["a", "b"], ["a"], True, True), "comment")


class MainTests(unittest.TestCase):
    def test_main_writes_body(self):
        import tools.generated_behind as module
        original = module.fedora_version
        module.fedora_version = lookup
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config = root / "c.json"
                config.write_text(json.dumps({"schema": 1, "packages": [
                    {"name": "hplip", "version": "3.26.6", "filename": "h", "sha512": "0" * 128,
                     "generate": {"script": "s", "input": "i", "method": "m"}}]}))
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    module.main(["--config", str(config), "--dakota", str(root / "none"),
                                 "--run-url", "https://run", "--output", str(root / "body.md")])
                self.assertEqual(out.getvalue().strip(), "open")
                body = (root / "body.md").read_text()
                self.assertIn("| hplip | 3.26.6 | 3.26.10 | Fedora 44 |", body)
                self.assertEqual(previous_state(body), ["hplip"])
        finally:
            module.fedora_version = original


if __name__ == "__main__":
    unittest.main()
