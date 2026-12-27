"""The pre-commit YAML hooks must accept the multi-document files in the tree."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MULTIPLE_DOCUMENT_ARGS = {"--allow-multiple-documents", "--unsafe"}


class PreCommitYamlTests(unittest.TestCase):
    def test_generated_tekton_files_reach_only_a_multi_document_hook(self) -> None:
        config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
        hooks = [hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "check-yaml"]
        files = sorted((ROOT / ".tekton").glob("rpms-on-push*.yaml"))
        self.assertTrue(files)
        for file in files:
            path = file.relative_to(ROOT).as_posix()
            with self.subTest(path=path):
                selected = [
                    hook for hook in hooks
                    if re.search(hook.get("files", ""), path) and not re.search(hook.get("exclude", "^$"), path)
                ]
                self.assertEqual(len(selected), 1)
                self.assertTrue(MULTIPLE_DOCUMENT_ARGS & set(selected[0].get("args", [])))


if __name__ == "__main__":
    unittest.main()
