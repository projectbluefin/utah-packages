"""The pre-commit YAML hooks must accept the multi-document files in the tree."""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MULTIPLE_DOCUMENT_ARGS = {"--allow-multiple-documents", "--unsafe"}


class CurlRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
        self.hook = next(hook for repo in config["repos"] for hook in repo["hooks"]
                         if hook["id"] == "no-single-try-curl")
        self.pattern = re.compile(self.hook["entry"])

    def test_retry_must_apply_to_the_download(self) -> None:
        for line in ("curl -fsSL $url", "if ! curl $url; then", "data=$(curl $url)",
                     "curl --retry 0 $url", "curl $url # --retry 5", "curl $url | other --retry 3",
                     "run: curl -fsSL https://x -o y", 'data="$(curl $url)"', "timeout 30 curl $url",
                     "sudo -E curl $url", "until curl $url; do", 'echo "# start"; curl $url',
                     "curl https://x", "curl \\"):
            self.assertRegex(line, self.pattern)
        for line in ("curl -fsSL --retry 5 $url", "curl --retry=3 $url",
                     "# curl $url", "git/curl diagnostics", 'r"|RPC failed; curl 56"',
                     "curl --retry 2 $url | tar xf -", 'data="$(curl --retry 3 $url)"',
                     'data="$(curl $url --retry 3)"', "true # then curl $url"):
            self.assertNotRegex(line, self.pattern)

    def test_tracked_downloads_retry(self) -> None:
        # CI runs pytest even when pre-commit is unavailable.
        paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT, text=True)
        for path in paths.split("\0"):
            if re.search(self.hook["files"], path):
                for number, line in enumerate((ROOT / path).read_text().splitlines(), 1):
                    self.assertNotRegex(line, self.pattern, f"{path}:{number}")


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
