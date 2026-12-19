#!/usr/bin/env python3
"""The build-root refresh commit is credited to the bot that opens its PR.

Without an explicit author the create-pull-request action credits the commit
to whoever started the run, and the hive then treats the bot's branch as
carrying a person's work (#1557).
"""

from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "refresh-buildroot.yml"
AUTHOR = "mergeraptor[bot] <267480593+mergeraptor[bot]@users.noreply.github.com>"


class BuildrootPullRequestAuthor(unittest.TestCase):
    def test_commit_author_is_the_bot_that_opens_the_pull_request(self):
        text = WORKFLOW.read_text()
        self.assertEqual(text.count("peter-evans/create-pull-request@"), 1)
        authors = re.findall(r"^\s+author: '([^']+)'\s*$", text, re.M)
        self.assertEqual(authors, [AUTHOR])


if __name__ == "__main__":
    unittest.main()
