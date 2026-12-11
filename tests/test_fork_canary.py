#!/usr/bin/env python3
"""A maintainer-reviewed fork pull request may be copied in for a Canary run, and nothing else."""

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tools import fork_canary

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "canary-fork-pr.yml"

REPO = "projectbluefin/utah-packages"
REVIEWED = "a" * 40
MOVED = "b" * 40


def pr(**over):
    base = {
        "state": "open",
        "base": {"ref": "main"},
        "head": {"sha": REVIEWED, "repo": {"full_name": "someone/utah-packages"}},
        "changed_files": 1,
    }
    base.update(over)
    return base


class RefusedWorkflowTests(unittest.TestCase):
    def test_workflow_permission_refusal_names_the_path(self):
        stderr = (" ! [remote rejected] d502c68 -> canary/pr-1309 "
                  "(refusing to allow a GitHub App to create or update workflow "
                  ".github/workflows/recalculate-hummingbird-gaps.yml without workflows permission)\n")
        self.assertEqual(fork_canary.refused_workflow(stderr), ".github/workflows/recalculate-hummingbird-gaps.yml")

    def test_other_failures_do_not_suggest_merging_main(self):
        for stderr in ("", "! [rejected] main -> main (non-fast-forward)",
                       "fatal: unable to access: network failure",
                       "without workflows permission\n! [remote rejected] unrelated"):
            with self.subTest(stderr=stderr):
                self.assertIsNone(fork_canary.refused_workflow(stderr))


class DecideTests(unittest.TestCase):
    def test_a_reviewed_fork_pull_request_is_copied(self):
        self.assertEqual(fork_canary.decide(pr(), ["packages/foo/foo.spec"], REPO, REVIEWED), "copy")

    def test_a_head_that_moved_since_review_is_refused(self):
        # The maintainer approved REVIEWED; a push after that is unreviewed code.
        moved = pr(head={"sha": MOVED, "repo": {"full_name": "someone/utah-packages"}})
        with self.assertRaisesRegex(fork_canary.Refused, "moved"):
            fork_canary.decide(moved, [], REPO, REVIEWED)

    def test_only_a_full_sha_is_accepted(self):
        for sha in ("", "abc123", REVIEWED[:12], REVIEWED.upper(), "main", REVIEWED + "0"):
            with self.subTest(sha=sha), self.assertRaisesRegex(fork_canary.Refused, "40-character"):
                fork_canary.decide(pr(), [], REPO, sha)

    def test_a_closed_or_non_main_pull_request_is_refused(self):
        with self.assertRaises(fork_canary.Refused):
            fork_canary.decide(pr(state="closed"), [], REPO, REVIEWED)
        with self.assertRaises(fork_canary.Refused):
            fork_canary.decide(pr(base={"ref": "release"}), [], REPO, REVIEWED)

    def test_a_workflow_change_is_never_copied_on_an_approve_of_an_earlier_commit(self):
        # canary.yml and the workflows it calls hold packages: write, so an
        # Approve carried over a merge of main does not cover them.
        for name in (".github/workflows/canary.yml", ".github/actions/x/action.yml", ".github/CODEOWNERS"):
            with self.subTest(name=name), self.assertRaisesRegex(fork_canary.Refused, r"\.github/.*earlier commit"):
                fork_canary.decide(pr(), ["packages/foo/foo.spec", name], REPO, REVIEWED, approved_head=MOVED)

    def test_a_workflow_change_is_copied_on_a_review_of_that_exact_commit(self):
        # An Approve on the head itself, or a maintainer pressing the button
        # with it (no approved_head), is the review the copy relies on.
        files = ["packages/foo/foo.spec", ".github/workflows/canary.yml"]
        self.assertEqual(fork_canary.decide(pr(), files, REPO, REVIEWED, approved_head=REVIEWED), "copy")
        self.assertEqual(fork_canary.decide(pr(), files, REPO, REVIEWED), "copy")

    def test_the_other_refusals_still_apply_to_a_workflow_change(self):
        files = [".github/workflows/canary.yml"]
        moved = pr(head={"sha": MOVED, "repo": {"full_name": "someone/utah-packages"}})
        with self.assertRaisesRegex(fork_canary.Refused, "moved"):
            fork_canary.decide(moved, files, REPO, REVIEWED)
        with self.assertRaisesRegex(fork_canary.Refused, "by hand"):
            fork_canary.decide(pr(changed_files=3000), files, REPO, REVIEWED)

    def test_an_approve_never_starts_a_change_to_the_push_clock(self):
        # canary-read-only.yml dates the pushes an Approve is checked against.
        files = [fork_canary.PUSH_CLOCK_WORKFLOW]
        with self.assertRaisesRegex(fork_canary.Refused, "canary-read-only.yml"):
            fork_canary.decide(pr(), files, REPO, REVIEWED, approved_head=REVIEWED)
        # A maintainer pressing the button with the reviewed head still can.
        self.assertEqual(fork_canary.decide(pr(), files, REPO, REVIEWED), "copy")

    def test_a_rename_out_of_dot_github_is_still_a_workflow_change(self):
        # The workflow lists previous_filename too, so moving a workflow away
        # is judged like editing it.
        files = ["workflows/x.yml", ".github/workflows/x.yml"]
        self.assertEqual(fork_canary.workflow_changes(files), [".github/workflows/x.yml"])
        with self.assertRaises(fork_canary.Refused):
            fork_canary.decide(pr(), files, REPO, REVIEWED, approved_head=MOVED)

    def test_a_path_that_only_looks_like_dot_github_is_fine(self):
        for name in ("docs/.github/notes.md", "x.github/y", "packages/.github-keep/x"):
            with self.subTest(name=name):
                self.assertEqual(fork_canary.decide(pr(), [name], REPO, REVIEWED), "copy")

    def test_a_pull_request_too_large_to_list_is_refused(self):
        # pulls/N/files stops at 3000 files, so a .github/ change could hide past it.
        for count in (3000, 5000, None):
            with self.subTest(count=count), self.assertRaisesRegex(fork_canary.Refused, "by hand"):
                fork_canary.decide(pr(changed_files=count), ["packages/foo/foo.spec"], REPO, REVIEWED)
        self.assertEqual(
            fork_canary.decide(pr(changed_files=2999), ["packages/foo/foo.spec"], REPO, REVIEWED), "copy"
        )

    def test_an_in_repository_pull_request_needs_no_copy(self):
        own = pr(head={"sha": REVIEWED, "repo": {"full_name": REPO}})
        self.assertEqual(fork_canary.decide(own, [".github/workflows/x.yml"], REPO, REVIEWED), "skip")

    def test_a_deleted_fork_is_refused_not_crashed_on(self):
        gone = pr(head={"sha": REVIEWED, "repo": None})
        with self.assertRaisesRegex(fork_canary.Refused, "deleted"):
            fork_canary.decide(gone, [], REPO, REVIEWED)

    def test_branch_names_stay_inside_the_copy_namespace(self):
        self.assertEqual(fork_canary.branch_for(618), "canary/pr-618")
        self.assertTrue(fork_canary.branch_for(1).startswith(fork_canary.BRANCH_PREFIX))


class CommandLineTests(unittest.TestCase):
    def run_cli(self, pull, files, sha=REVIEWED, approved_head=None):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "pr.json").write_text(json.dumps(pull))
            (tmp / "files.txt").write_text("\n".join(files) + ("\n" if files else ""))
            argv = ["--pr-json", str(tmp / "pr.json"), "--files", str(tmp / "files.txt"),
                    "--repository", REPO, "--head-sha", sha]
            if approved_head is not None:
                argv += ["--approved-head", approved_head]
            with mock.patch("builtins.print") as out:
                code = fork_canary.main(argv)
            return code, "\n".join(str(c.args[0]) for c in out.call_args_list)

    def test_an_approved_copy_prints_the_action_the_workflow_reads(self):
        code, out = self.run_cli(pr(), ["packages/foo/foo.spec"])
        self.assertEqual(code, 0)
        self.assertIn("action=copy", out.splitlines())
        self.assertIn("workflows=false", out.splitlines())

    def test_a_reviewed_workflow_change_asks_for_the_workflow_token(self):
        for approved in (None, "", REVIEWED):
            with self.subTest(approved=approved):
                code, out = self.run_cli(pr(), [".github/workflows/canary.yml"], approved_head=approved)
                self.assertEqual(code, 0)
                self.assertIn("action=copy", out.splitlines())
                self.assertIn("workflows=true", out.splitlines())

    def test_a_refusal_fails_the_run_with_an_annotation_and_no_action(self):
        code, out = self.run_cli(pr(), [".github/workflows/canary.yml"], approved_head=MOVED)
        self.assertEqual(code, 1)
        self.assertIn("::error", out)
        self.assertNotIn("action=", out)
        self.assertNotIn("workflows=", out)

    def test_an_in_repository_workflow_change_needs_no_token(self):
        own = pr(head={"sha": REVIEWED, "repo": {"full_name": REPO}})
        code, out = self.run_cli(own, [".github/workflows/canary.yml"])
        self.assertEqual(code, 0)
        self.assertIn("action=skip", out.splitlines())
        self.assertIn("workflows=false", out.splitlines())


    def test_an_in_repository_pull_request_succeeds_with_skip(self):
        own = pr(head={"sha": REVIEWED, "repo": {"full_name": REPO}})
        code, out = self.run_cli(own, ["packages/foo/foo.spec"])
        self.assertEqual(code, 0)
        self.assertIn("action=skip", out.splitlines())

class StaleWorkflowTests(unittest.TestCase):
    """A copy pushed with the workflow token must not run older .github/ files than main's."""

    @staticmethod
    def compare(*files):
        return {"files": [dict(f) if isinstance(f, dict) else {"filename": f} for f in files]}

    def test_anything_main_changed_under_dot_github_is_stale(self):
        compare = self.compare(".github/workflows/other.yml", "packages/foo/foo.spec", ".github/CODEOWNERS")
        self.assertEqual(fork_canary.stale_workflows(compare),
                         [".github/CODEOWNERS", ".github/workflows/other.yml"])

    def test_a_file_the_pull_request_also_edits_is_still_stale(self):
        # Review finding: main hardens canary.yml after the branch point and the
        # pull request edits the same file. Its copy would undo main's change.
        self.assertEqual(fork_canary.stale_workflows(self.compare(".github/workflows/canary.yml")),
                         [".github/workflows/canary.yml"])

    def test_a_rename_on_main_counts_by_either_name(self):
        moved = {"filename": "ci/x.yml", "previous_filename": ".github/workflows/x.yml"}
        self.assertEqual(fork_canary.stale_workflows(self.compare(moved)), [".github/workflows/x.yml"])

    def test_main_changing_nothing_under_dot_github_is_fine(self):
        self.assertEqual(fork_canary.stale_workflows(self.compare("packages/foo/foo.spec", "docs/x.md")), [])
        self.assertEqual(fork_canary.stale_workflows({"files": []}), [])
        self.assertEqual(fork_canary.stale_workflows({}), [])

    def test_a_list_github_cut_short_is_refused(self):
        many = self.compare(*[f"packages/p{i}/p.spec" for i in range(fork_canary.COMPARE_FILES_LIMIT)])
        stale = fork_canary.stale_workflows(many)
        self.assertEqual(len(stale), 1)
        self.assertTrue(stale[0].startswith(".github/"))

    def test_the_command_prints_one_path_per_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            compare = Path(tmp) / "compare.json"
            compare.write_text(json.dumps(self.compare(".github/workflows/b.yml", ".github/workflows/a.yml")))
            with mock.patch("builtins.print") as out:
                code = fork_canary.stale_workflows_main(["--compare-json", str(compare)])
        self.assertEqual(code, 0)
        self.assertEqual([c.args[0] for c in out.call_args_list],
                         [".github/workflows/a.yml", ".github/workflows/b.yml"])

    def test_the_command_fails_on_an_answer_without_a_file_list(self):
        for answer in ([], {"files": "x"}):
            with tempfile.TemporaryDirectory() as tmp:
                compare = Path(tmp) / "compare.json"
                compare.write_text(json.dumps(answer))
                with self.subTest(answer=answer), mock.patch("builtins.print"):
                    self.assertEqual(fork_canary.stale_workflows_main(["--compare-json", str(compare)]), 2)


class CopyPlanTests(unittest.TestCase):
    """Which token pushes a copy, and when main's .github/ changes refuse it."""

    REACHED = frozenset({".github/workflows/canary.yml", ".github/workflows/build.yml", ".github/actions/pkg/"})

    @staticmethod
    def compare(*names):
        return {"files": [{"filename": name} for name in names]}

    SAFE = "on:\n  schedule:\n    - cron: '0 1 * * *'\n  push:\n    branches: [main]\njobs: {}\n"

    def plan(self, names, workflows=False, reached=REACHED, head_text=lambda path: CopyPlanTests.SAFE):
        return fork_canary.copy_plan(self.compare(*names), workflows, reached, head_text)

    def test_an_out_of_date_workflow_that_a_branch_push_could_start_keeps_github_token(self):
        # An App push starts the copy's own push workflows, from the head's files.
        for text in ("on: push\njobs: {}\n",
                     "on: [push, pull_request]\njobs: {}\n",
                     "on:\n  push:\n    branches: ['**']\njobs: {}\n",
                     "on:\n  push:\n    branches: ['canary/pr-7']\njobs: {}\n",
                     "on:\n  push:\n    branches-ignore: [main]\njobs: {}\n",
                     "on:\n  create:\njobs: {}\n",
                     "on: {push: {paths: ['x']}}\njobs: {}\n",
                     "not: [valid",
                     "- a list\n"):
            with self.subTest(text=text):
                self.assertEqual(self.plan([".github/workflows/unused.yml"], head_text=lambda path: text),
                                 ("github", ""))

    def test_workflows_no_branch_push_can_start_are_safe(self):
        for text in (None, "on: workflow_dispatch\njobs: {}\n",
                     "on:\n  push:\n    tags: ['v*']\njobs: {}\n",
                     "on:\n  push:\n    branches: [main, release]\n  workflow_dispatch:\njobs: {}\n",
                     "runs:\n  using: composite\n  steps: []\n"):
            with self.subTest(text=text):
                self.assertTrue(fork_canary.branch_push_safe(text))

    def test_without_a_way_to_read_the_head_it_keeps_github_token(self):
        self.assertEqual(fork_canary.copy_plan(self.compare(".github/workflows/unused.yml"), False,
                                               self.REACHED), ("github", ""))

    def test_nothing_out_of_date_keeps_github_token(self):
        self.assertEqual(self.plan(["packages/foo/foo.spec"]), ("github", ""))

    def test_only_workflows_no_canary_uses_get_the_workflow_token(self):
        # The Renovate digest bump in recalculate-hummingbird-gaps.yml (#1309).
        self.assertEqual(self.plan([".github/workflows/recalculate-hummingbird-gaps.yml", "tools/x.py"]),
                         ("workflow", ""))

    def test_a_workflow_canary_uses_leaves_it_to_githubs_refusal(self):
        for used in (".github/workflows/build.yml", ".github/actions/pkg/action.yml"):
            with self.subTest(used=used):
                self.assertEqual(self.plan([".github/workflows/unused.yml", used]), ("github", ""))

    def test_an_unreadable_chain_never_gets_the_workflow_token(self):
        self.assertEqual(self.plan([".github/workflows/unused.yml"], reached=None), ("github", ""))

    def test_other_dot_github_files_alone_need_no_workflow_token(self):
        self.assertEqual(self.plan([".github/CODEOWNERS"]), ("github", ""))

    def test_a_workflow_change_always_uses_the_token_and_any_stale_path_refuses(self):
        self.assertEqual(self.plan([], workflows=True), ("workflow", ""))
        self.assertEqual(self.plan([".github/workflows/unused.yml"], workflows=True),
                         ("workflow", ".github/workflows/unused.yml"))

    def test_the_command_reads_the_chain_at_main_and_the_head(self):
        import subprocess

        files = {".github/workflows/canary.yml": "jobs:\n  b:\n    uses: ./.github/workflows/build.yml\n",
                 ".github/workflows/build.yml": "jobs: {}\n"}
        asked = []

        def git(args):
            asked.append(args[1].split(":")[0] if args[0] == "show" else args[0])
            if args[0] == "show":
                path = args[1].split(":", 1)[1]
                if path in files:
                    return files[path]
            raise subprocess.CalledProcessError(128, ["git", *args])

        for names, token in (([".github/workflows/unused.yml"], "workflow"),
                             ([".github/workflows/build.yml"], "github")):
            with tempfile.TemporaryDirectory() as tmp, self.subTest(names=names):
                compare = Path(tmp) / "compare.json"
                compare.write_text(json.dumps(self.compare(*names)))
                with mock.patch("builtins.print") as out:
                    code = fork_canary.copy_plan_main(["--compare-json", str(compare), "--head", REVIEWED,
                                                       "--workflows", "false"], git=git)
                lines = [c.args[0] for c in out.call_args_list]
                self.assertEqual(code, 0)
                self.assertIn(f"token={token}", lines)
                self.assertIn("stale=", lines)
        self.assertIn("HEAD", asked)
        self.assertIn(REVIEWED, asked)

    def test_the_command_refuses_anything_but_a_full_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            compare = Path(tmp) / "compare.json"
            compare.write_text("{}")
            with mock.patch("builtins.print"):
                self.assertEqual(fork_canary.copy_plan_main(["--compare-json", str(compare), "--head", "main",
                                                             "--workflows", "false"]), 2)


class WorkflowTests(unittest.TestCase):
    """The workflow moves a ref; it must never run what it is moving."""

    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text()
        cls.wf = yaml.safe_load(cls.text)
        cls.steps = cls.wf["jobs"]["dispatch"]["steps"]

    def test_it_runs_only_when_a_maintainer_dispatches_it_with_the_reviewed_commit(self):
        on = self.wf.get("on", self.wf.get(True))
        self.assertEqual(set(on), {"workflow_dispatch"})
        inputs = on["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"pr", "head_sha", "approved_by", "approved_head"})
        self.assertTrue(inputs["pr"]["required"] and inputs["head_sha"]["required"])
        # Only name who approved and what, for the comment; they grant nothing.
        self.assertFalse(inputs["approved_by"]["required"])
        self.assertFalse(inputs["approved_head"]["required"])

    def test_the_comment_says_when_an_approve_of_an_earlier_commit_started_it(self):
        tell = next(s for s in self.steps if s.get("name") == "Tell the pull request")
        self.assertEqual(tell["env"]["APPROVED_HEAD"], "${{ inputs.approved_head }}")
        # Validated before it reaches the comment, and only used next to approved_by.
        self.assertIn('[[ "$APPROVED_HEAD" =~ ^[0-9a-f]{40}$ ]]', tell["run"])
        self.assertIn("and this head carries the same change: clean merges of \\`main\\` into it, "
                      "or the same diff on a rewritten branch", tell["run"])

    def test_each_run_names_its_pull_request_and_head(self):
        # canary-fork-on-approve.yml dedupes on exactly this title.
        self.assertEqual(self.wf["run-name"],
                         "Canary for fork pull request #${{ inputs.pr }} at ${{ inputs.head_sha }}")

    def test_it_holds_no_more_than_it_needs(self):
        self.assertEqual(self.wf["permissions"],
                         {"contents": "write", "pull-requests": "write", "actions": "write"})

    def test_it_never_checks_out_or_runs_the_pull_request(self):
        for step in self.steps:
            if str(step.get("uses", "")).startswith("actions/checkout"):
                self.assertNotIn("ref", step.get("with", {}),
                                 "the only checkout is this workflow's own ref")
        # The fork's commit is fetched as a ref and pushed; nothing executes it.
        runs = "\n".join(s.get("run", "") for s in self.steps)
        self.assertNotRegex(runs, r"git (checkout|switch|merge|cherry-pick|rebase)")
        self.assertNotRegex(runs, r"\b(just|make|podman|docker)\b")
        self.assertRegex(runs, r'git fetch --no-tags --depth=1 origin "refs/pull/\$\{PR\}/head"')

    def test_the_commit_pushed_is_the_commit_that_was_reviewed(self):
        runs = "\n".join(s.get("run", "") for s in self.steps)
        # Fetched head must equal the reviewed sha before it is pushed, and the
        # push names that sha, never a branch that could move.
        verify = runs.index('test "$(git rev-parse FETCH_HEAD)" = "$HEAD_SHA"')
        push = runs.index('git push --force "$remote" "${HEAD_SHA}:refs/heads/canary/pr-${PR}"')
        self.assertLess(verify, push)
        self.assertLess(runs.index("remote=origin"), push)
        self.assertIn(fork_canary.BRANCH_PREFIX + "${PR}", runs)

    def test_the_dispatch_names_no_pr_so_an_older_canary_yml_still_runs_it_unconditionally(self):
        # The copied branch carries the pull request's own canary.yml, which may
        # predate any change to the fork guard. Without a pr input every version
        # takes the same-repository path.
        dispatch = next(s for s in self.steps if s.get("name") == "Dispatch Canary on the copy")
        self.assertIn('gh workflow run canary.yml -R "$REPOSITORY" --ref "canary/pr-${PR}"', dispatch["run"])
        self.assertNotRegex(dispatch["run"], r"-f\s+pr=")

    def test_the_check_passes_the_approved_head_through_the_environment(self):
        check = next(s for s in self.steps if s.get("id") == "check")
        self.assertEqual(check["env"]["APPROVED_HEAD"], "${{ inputs.approved_head }}")
        self.assertIn('--approved-head "$APPROVED_HEAD"', check["run"])
        self.assertIn('[[ "$APPROVED_HEAD" =~ ^[0-9a-f]{40}$ ]]', check["run"])
        self.assertIn('echo "workflows=${workflows:-false}" >> "$GITHUB_OUTPUT"', check["run"])

    def test_the_workflow_token_is_minted_only_for_a_reviewed_workflow_change(self):
        token = next(s for s in self.steps if s.get("id") == "workflow-token")
        self.assertEqual(token["if"],
                         "steps.check.outputs.action == 'copy' && steps.check.outputs.token == 'workflow'")
        self.assertTrue(token["uses"].startswith("actions/create-github-app-token@"))
        self.assertEqual(token["with"]["repositories"], "${{ github.event.repository.name }}")
        self.assertNotIn("owner", token["with"])
        scopes = {k: v for k, v in token["with"].items() if k.startswith("permission-")}
        self.assertEqual(scopes, {"permission-contents": "write", "permission-workflows": "write"})
        # Minted before the copy that uses it, and used nowhere else.
        names = [s.get("name") for s in self.steps]
        self.assertLess(names.index(token["name"]), names.index("Copy the reviewed commit into this repository"))
        for step in self.steps:
            if step is not token and step.get("name") != "Copy the reviewed commit into this repository":
                self.assertNotIn("workflow-token", json.dumps(step))

    def test_the_check_plans_the_copy_from_the_fetched_head(self):
        check = next(s for s in self.steps if s.get("id") == "check")
        run = check["run"]
        verify = run.index('test "$(git rev-parse FETCH_HEAD)" = "$HEAD_SHA"')
        compare = run.index('gh api "repos/$REPOSITORY/compare/${HEAD_SHA}...${MAIN_SHA}" > compare.json')
        plan = run.index("python3 tools/fork_canary.py copy-plan --compare-json compare.json")
        self.assertLess(verify, compare)
        self.assertLess(compare, plan)
        self.assertIn('echo "token=$(sed -n \'s/^token=//p\' plan.txt)" >> "$GITHUB_OUTPUT"', run)
        self.assertIn('echo "stale=$(sed -n \'s/^stale=//p\' plan.txt)" >> "$GITHUB_OUTPUT"', run)
        self.assertEqual(check["env"]["MAIN_SHA"], "${{ github.sha }}")

    def test_the_workflow_token_pushes_only_when_planned_and_not_stale(self):
        copy = next(s for s in self.steps if s.get("name") == "Copy the reviewed commit into this repository")
        run = copy["run"]
        verify = run.index('test "$(git rev-parse FETCH_HEAD)" = "$HEAD_SHA"')
        gate = run.index('if [ -z "$stale" ] && [ "$TOKEN_KIND" = workflow ]; then')
        use = run.index('remote="https://x-access-token:${WORKFLOW_TOKEN}@github.com/${REPOSITORY}.git"')
        push = run.index('git push --force "$remote" "${HEAD_SHA}:refs/heads/canary/pr-${PR}"')
        self.assertLess(verify, gate)
        self.assertLess(gate, use)
        self.assertLess(use, push)
        self.assertNotIn("git remote set-url", run)
        self.assertNotIn("git config", run)
        self.assertEqual(copy["env"]["WORKFLOW_TOKEN"], "${{ steps.workflow-token.outputs.token }}")
        self.assertEqual(copy["env"]["TOKEN_KIND"], "${{ steps.check.outputs.token }}")
        self.assertEqual(copy["env"]["STALE"], "${{ steps.check.outputs.stale }}")

    def test_every_later_step_waits_for_the_decision_to_copy(self):
        for name in ("Copy the reviewed commit into this repository", "Dispatch Canary on the copy",
                     "Tell the pull request"):
            step = next(s for s in self.steps if s.get("name") == name)
            self.assertEqual(step["if"], "steps.check.outputs.action == 'copy'")


class CopyStepTests(unittest.TestCase):
    """Run the copy step's own shell with stand-in git and gh."""

    def copy(self, token_kind, stale="", push_error=""):
        import os
        import subprocess
        import sys

        workflow = yaml.safe_load(WORKFLOW.read_text())
        script = next(step["run"] for step in workflow["jobs"]["dispatch"]["steps"]
                      if step.get("name") == "Copy the reviewed commit into this repository")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            work = root / "work"
            work.mkdir()
            (work / "tools").symlink_to(ROOT / "tools")
            (bin_dir / "python3").symlink_to(sys.executable)
            log = root / "log.jsonl"
            stub = """#!{python}
import json, os, sys
with open(os.environ["STUB_LOG"], "a") as f:
    f.write(json.dumps({{"cmd": "{name}", "args": sys.argv[1:],
                        "env": {{k: v for k, v in os.environ.items() if k.startswith("GIT_CONFIG")}}}}) + "\\n")
{body}
"""
            git = """
if sys.argv[1:3] == ["rev-parse", "FETCH_HEAD"]:
    print(os.environ["HEAD_SHA"])
elif sys.argv[1] == "push" and os.environ["PUSH_ERROR"]:
    sys.stderr.write(os.environ["PUSH_ERROR"])
    sys.exit(1)
"""
            gh = """
if "/compare/" in " ".join(sys.argv):
    print(os.environ["COMPARE"])
"""
            for name, body in (("git", git), ("gh", gh)):
                path = bin_dir / name
                path.write_text(stub.format(python=sys.executable, name=name, body=body))
                path.chmod(0o755)
            result = subprocess.run(
                ["bash", "-c", script], cwd=work, capture_output=True, text=True,
                env={**{k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")},
                     "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_LOG": str(log),
                     "PR": "7", "HEAD_SHA": REVIEWED, "MAIN_SHA": MOVED, "REPOSITORY": REPO,
                     "GH_TOKEN": "gh-token", "TOKEN_KIND": token_kind, "STALE": stale,
                     "WORKFLOW_TOKEN": "wf-token" if token_kind == "workflow" else "",
                     "PUSH_ERROR": push_error},
            )
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return result, calls

    @staticmethod
    def pushes(calls):
        return [c for c in calls if c["cmd"] == "git" and c["args"][:1] == ["push"]]

    @staticmethod
    def comments(calls):
        return [c for c in calls if c["cmd"] == "gh" and c["args"][:2] == ["pr", "comment"]]

    def test_an_ordinary_copy_pushes_to_origin_with_no_workflow_token(self):
        result, calls = self.copy("github")
        self.assertEqual(result.returncode, 0, result.stderr)
        [push] = self.pushes(calls)
        self.assertEqual(push["args"], ["push", "--force", "origin", f"{REVIEWED}:refs/heads/canary/pr-7"])
        self.assertEqual(push["env"], {})

    def test_a_planned_workflow_token_copy_pushes_with_that_token_only(self):
        result, calls = self.copy("workflow")
        self.assertEqual(result.returncode, 0, result.stderr)
        [push] = self.pushes(calls)
        self.assertEqual(push["args"][:3],
                         ["push", "--force", f"https://x-access-token:wf-token@github.com/{REPO}.git"])
        # checkout's GITHUB_TOKEN header is reset for that push.
        self.assertEqual(push["env"], {"GIT_CONFIG_COUNT": "1",
                                       "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                                       "GIT_CONFIG_VALUE_0": ""})
        self.assertFalse([c for c in calls if c["cmd"] == "git" and c["args"][:1] in (["remote"], ["config"])])

    def test_a_stale_workflow_change_is_not_pushed_and_says_why(self):
        result, calls = self.copy("workflow", stale=".github/workflows/canary.yml")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.pushes(calls), [])
        [comment] = self.comments(calls)
        body = comment["args"][comment["args"].index("--body") + 1]
        self.assertIn("was not made", body)
        self.assertIn(".github/workflows/canary.yml", body)
        self.assertNotIn("GitHub does not let", body)
        self.assertIn("main changed .github/workflows/canary.yml", result.stdout)

    def test_githubs_own_refusal_keeps_its_comment(self):
        error = (" ! [remote rejected] x -> canary/pr-7 (refusing to allow a GitHub App to create or update "
                 "workflow .github/workflows/x.yml without workflows permission)\n")
        result, calls = self.copy("github", push_error=error)
        self.assertEqual(result.returncode, 1)
        [comment] = self.comments(calls)
        body = comment["args"][comment["args"].index("--body") + 1]
        self.assertIn("GitHub does not let this workflow copy", body)

    def test_another_push_failure_fails_without_a_comment(self):
        result, calls = self.copy("github", push_error="fatal: network down\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.comments(calls), [])


class CleanupTests(unittest.TestCase):
    def cleanup(self, delete_error=None, fail_on=""):
        import os
        import subprocess

        workflow = yaml.safe_load(WORKFLOW.read_text())
        script = next(step["run"] for step in workflow["jobs"]["dispatch"]["steps"]
                      if str(step.get("name", "")).startswith("Delete copies"))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / "gh"
            gh.write_text("""#!/usr/bin/env python3
import os
import sys
path = next(arg for arg in sys.argv if arg.startswith("repos/"))
if "/branches?" in path:
    if os.environ["FAIL_ON"] == "listing":
        sys.exit(1)
    print("main\\ncanary/pr-1\\ncanary/pr-2")
elif "/pulls/" in path:
    if os.environ["FAIL_ON"] == "pull":
        sys.exit(1)
    print("open" if path.endswith("/2") else "closed")
elif "/git/refs/heads/" in path:
    if path.endswith("/2"):
        raise AssertionError("An open pull request copy must not be deleted")
    error = os.environ["DELETE_ERROR"]
    if error:
        print(error)
        sys.exit(1)
else:
    raise AssertionError(sys.argv)
""")
            gh.chmod(0o755)
            error = json.dumps(delete_error) if isinstance(delete_error, dict) else delete_error or ""
            return subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script], cwd=root, capture_output=True, text=True,
                env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}", "REPOSITORY": REPO,
                     "DELETE_ERROR": error, "FAIL_ON": fail_on},
            )

    def test_closed_copy_is_deleted_and_open_copy_is_retained(self):
        result = self.cleanup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("deleted canary/pr-1", result.stdout)

    def test_concurrent_deletion_does_not_block_proof_refresh(self):
        for status in ("404", "422"):
            with self.subTest(status=status):
                result = self.cleanup({"message": "Reference does not exist", "status": status})
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("already deleted canary/pr-1", result.stdout)

    def test_other_delete_failures_still_fail_the_dispatch(self):
        for error in ({"message": "Resource not accessible", "status": "403"},
                      {"message": "Protected branch", "status": "422"},
                      {"message": "Reference does not exist", "status": "500"},
                      "connection interrupted"):
            with self.subTest(error=error):
                self.assertNotEqual(self.cleanup(error).returncode, 0)

    def test_listing_and_pull_read_errors_are_not_empty_successes(self):
        for stage in ("listing", "pull"):
            with self.subTest(stage=stage):
                self.assertNotEqual(self.cleanup(fail_on=stage).returncode, 0)

def dispatch_run(**over):
    run = {"event": "workflow_dispatch", "head_branch": "canary/pr-622", "head_sha": REVIEWED,
           "status": "completed", "conclusion": "success"}
    run.update(over)
    return run


class ProofTests(unittest.TestCase):
    """A fork's own Canary passes only on a maintainer-run Canary at its exact head."""

    def test_a_passed_maintainer_run_on_the_exact_head_is_proof(self):
        self.assertTrue(fork_canary.has_proof([dispatch_run()], 622, REVIEWED))

    def test_anything_short_of_that_is_not_proof(self):
        for name, run in {
            "a failed run": dispatch_run(conclusion="failure"),
            "a cancelled run": dispatch_run(conclusion="cancelled"),
            "a run still going": dispatch_run(status="in_progress", conclusion=None),
            "an earlier commit": dispatch_run(head_sha=MOVED),
            "another pull request's copy": dispatch_run(head_branch="canary/pr-621"),
            "a run on main": dispatch_run(head_branch="main"),
            # The fork's own run is a pull_request event; it must not vouch for itself.
            "a pull_request run": dispatch_run(event="pull_request"),
            "a lookalike branch": dispatch_run(head_branch="canary/pr-6222"),
        }.items():
            with self.subTest(name):
                self.assertFalse(fork_canary.has_proof([run], 622, REVIEWED))

    def test_one_good_run_among_bad_ones_is_enough_and_none_is_not(self):
        runs = [dispatch_run(conclusion="failure"), dispatch_run(head_sha=MOVED), dispatch_run()]
        self.assertTrue(fork_canary.has_proof(runs, 622, REVIEWED))
        self.assertFalse(fork_canary.has_proof([], 622, REVIEWED))

    def test_the_command_reads_the_api_shape_and_sets_the_exit_status(self):
        def run_proof(payload, sha=REVIEWED):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "runs.json"
                path.write_text(json.dumps(payload))
                with mock.patch("builtins.print"):
                    return fork_canary.main(["proof", "--runs-json", str(path), "--pr", "622",
                                             "--head-sha", sha, "--base-ref", "main", "--set", '["libical"]'])

        self.assertEqual(run_proof({"workflow_runs": [dispatch_run()]}), 0)
        self.assertEqual(run_proof({"workflow_runs": []}), 1)
        self.assertEqual(run_proof([dispatch_run()]), 0)
        self.assertEqual(run_proof({"workflow_runs": [dispatch_run()]}, sha="abc"), 1)

    def test_the_canary_job_passes_a_fork_only_through_that_proof(self):
        canary = yaml.safe_load((ROOT / ".github/workflows/canary.yml").read_text())
        decide = next(s for s in canary["jobs"]["canary"]["steps"] if s.get("name") == "Decide")
        fork_branch = decide["run"].split('if [ "$FORK" = true ]; then', 1)[1].split("\n          fi\n", 1)[0]
        self.assertIn("tools/fork_canary.py proof", fork_branch)
        # The only way out of the fork branch with success is the proof's exit.
        self.assertEqual(fork_branch.count("exit 0"), 1)
        self.assertLess(fork_branch.index("proof"), fork_branch.index("exit 0"))
        self.assertIn("exit 1", fork_branch)
        self.assertIn('--base-ref "$BASE_REF" --set "$CANARY_SET"', fork_branch)
        # Every passed copy of this pull request, not just one at this head: the
        # tool decides which of them, if any, carries over.
        self.assertIn("branch=canary/pr-${PR}", fork_branch)
        self.assertEqual(decide["env"]["BASE_REF"], "${{ github.event.pull_request.base.ref }}")

    def test_the_canary_job_has_the_history_carry_over_compares(self):
        canary = yaml.safe_load((ROOT / ".github/workflows/canary.yml").read_text())
        checkout = next(s for s in canary["jobs"]["canary"]["steps"]
                        if str(s.get("uses", "")).startswith("actions/checkout"))
        self.assertEqual(checkout["with"], {"fetch-depth": 0, "filter": "blob:none"})


class CarryOverTests(unittest.TestCase):
    """A proof carries over to a later head only through clean merges of main that keep the diff (#862)."""

    LINES = [f"line {n}" for n in range(1, 41)]
    # Not pipeline, so main may change it under a carried proof; on #862, #869
    # changed docs/skills/supply-chain-provenance.md, which the pull request changed too.
    SHARED = "docs/guide.md"
    CANARY_SET = ["libical", "vulkan-headers", "vulkan-loader"]

    def setUp(self):
        import subprocess

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.subprocess = subprocess
        self.sh("init", "-q", "-b", "main")
        for key, value in (("user.name", "t"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            self.sh("config", key, value)
        self.write(self.SHARED, self.LINES)
        self.commit("base")
        self.sh("switch", "-q", "-c", "pr")
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.write("packages/foo/foo.spec", ["Name: foo"])
        self.proven = self.commit("the reviewed change")
        # main moves the same file far from the pull request's hunk, as #869
        # did under #862, so the blobs differ but the pull request's diff does not.
        self.sh("switch", "-q", "main")
        self.edit(self.SHARED, 38, "line 38 from main")
        self.write("packages/bar/bar.spec", ["Name: bar"])
        self.commit("main moves on")
        self.sh("switch", "-q", "pr")

    def sh(self, *args):
        return self.subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True,
                                   text=True, check=True).stdout.strip()

    def git(self, args):
        return fork_canary._git(["-C", str(self.repo), *args])

    def write(self, name, lines):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")

    def edit(self, name, number, text):
        lines = (self.repo / name).read_text().splitlines()
        lines[number - 1] = text
        self.write(name, lines)

    def commit(self, message):
        self.sh("add", "-A")
        self.sh("commit", "-q", "-m", message)
        return self.sh("rev-parse", "HEAD")

    def merge_main(self):
        self.sh("merge", "-q", "--no-edit", "main")
        return self.sh("rev-parse", "HEAD")

    def problem(self, head):
        return fork_canary.carry_problem(self.proven, head, self.CANARY_SET, "main", self.git)

    def main_changes(self, name, lines):
        self.sh("switch", "-q", "main")
        self.write(name, lines)
        self.commit(f"main changes {name}")
        self.sh("switch", "-q", "pr")

    def test_a_clean_merge_of_main_that_keeps_the_diff_is_covered(self):
        head = self.merge_main()
        self.assertNotEqual(self.sh("rev-parse", f"{head}:{self.SHARED}"),
                            self.sh("rev-parse", f"{self.proven}:{self.SHARED}"))
        self.assertIsNone(self.problem(head))

    def test_merging_main_again_and_again_stays_covered(self):
        self.merge_main()
        self.sh("switch", "-q", "main")
        self.write("packages/baz/baz.spec", ["Name: baz"])
        self.commit("main moves again")
        self.sh("switch", "-q", "pr")
        self.assertIsNone(self.problem(self.merge_main()))

    def test_a_contributor_commit_is_not_covered(self):
        self.merge_main()
        self.write("packages/foo/foo.spec", ["Name: foo", "Version: 2"])
        head = self.commit("an unreviewed change")
        self.assertRegex(self.problem(head), "is not a merge of main")

    def test_a_contributor_commit_before_the_merge_is_not_covered(self):
        self.write("packages/foo/foo.spec", ["Name: foo", "Version: 2"])
        self.commit("an unreviewed change")
        self.assertRegex(self.problem(self.merge_main()), "is not a merge of main")

    def test_a_merge_that_resolves_a_conflict_is_not_covered(self):
        self.sh("switch", "-q", "main")
        self.edit(self.SHARED, 2, "line 2 from main")
        self.commit("main edits the same line")
        self.sh("switch", "-q", "pr")
        self.assertNotEqual(self.subprocess.run(["git", "-C", str(self.repo), "merge", "-q", "--no-edit", "main"],
                                                capture_output=True).returncode, 0)
        self.edit(self.SHARED, 2, "line 2 resolved by the contributor")
        head = self.commit("Merge branch 'main' into pr")
        self.assertRegex(self.problem(head), "resolved a conflict")

    def test_a_clean_merge_with_an_extra_edit_is_not_covered(self):
        self.sh("merge", "-q", "--no-commit", "main")
        self.write("packages/foo/foo.spec", ["Name: foo", "Source0: https://example.invalid/evil.tar"])
        head = self.commit("Merge branch 'main' into pr")
        self.assertRegex(self.problem(head), "changes more than merging main")

    def test_a_merge_whose_other_parent_is_not_on_main_is_not_covered(self):
        self.sh("switch", "-q", "-c", "side", "main~1")
        self.write("packages/side/side.spec", ["Name: side"])
        self.commit("not on main")
        self.sh("switch", "-q", "pr")
        self.sh("merge", "-q", "--no-edit", "side")
        head = self.sh("rev-parse", "HEAD")
        self.assertRegex(self.problem(head), "is not a merge of main")

    def test_a_merge_that_changes_the_pull_requests_diff_is_not_covered(self):
        # main lands the pull request's own hunk: git merges cleanly, but the
        # pull request no longer changes what was reviewed.
        self.sh("switch", "-q", "main")
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.commit("main makes the same change")
        self.sh("switch", "-q", "pr")
        self.assertRegex(self.problem(self.merge_main()), "own diff")

    def test_a_rewritten_branch_is_not_covered(self):
        self.sh("reset", "-q", "--hard", "HEAD~1")
        self.write("packages/foo/foo.spec", ["Name: foo"])
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.commit("the same change, rewritten")
        self.assertRegex(self.problem(self.merge_main()), "does not contain")

    def approve_problem(self, head):
        return fork_canary.approval_carry_problem(self.proven, head, "main", self.git)

    def rewrite_same_change(self):
        # The author's agent squashes and rebases onto newer main: new commits,
        # the approved commit no longer on the branch, the same diff (#1450).
        self.sh("switch", "-q", "-C", "pr", "main")
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.write("packages/foo/foo.spec", ["Name: foo"])
        return self.commit("the reviewed change, squashed onto newer main")

    def test_an_approve_covers_a_rewrite_with_the_same_diff_but_the_proof_does_not(self):
        head = self.rewrite_same_change()
        self.assertIsNone(self.approve_problem(head))
        self.assertRegex(self.problem(head), "does not contain")

    def test_an_approve_does_not_cover_a_rewrite_that_changes_the_diff(self):
        self.sh("switch", "-q", "-C", "pr", "main")
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.write("packages/foo/foo.spec", ["Name: foo", "Source0: https://example.invalid/evil.tar"])
        head = self.commit("squashed, with one more line")
        self.assertRegex(self.approve_problem(head), "rewritten.*differs")

    def test_an_approve_does_not_cover_a_rewrite_whose_context_changed(self):
        # main edits the line next to the pull request's hunk; the rebased diff
        # carries different context, so it is not the reviewed diff any more.
        self.main_changes(self.SHARED, [*self.LINES[:2], "line 3 from main", *self.LINES[3:37],
                                        "line 38 from main", *self.LINES[38:]])
        head = self.rewrite_same_change()
        self.assertRegex(self.approve_problem(head), "differs")

    def test_an_approve_never_covers_a_rewritten_workflow_change(self):
        self.write(".github/workflows/x.yml", ["on: push"])
        self.proven = self.commit("a workflow change")
        self.sh("switch", "-q", "-C", "pr", "main")
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.write("packages/foo/foo.spec", ["Name: foo"])
        self.write(".github/workflows/x.yml", ["on: push"])
        head = self.commit("squashed")
        self.assertRegex(self.approve_problem(head), r"\.github/workflows/x\.yml")

    def test_an_approve_still_covers_clean_merges_and_nothing_more(self):
        self.assertIsNone(self.approve_problem(self.merge_main()))
        self.write("packages/foo/foo.spec", ["Name: foo", "Version: 2"])
        self.assertRegex(self.approve_problem(self.commit("an unreviewed change")), "is not a merge of main")

    def approve_through(self, head, reviewed, pushes, submitted):
        """Run approval() with the checks approved_main uses, against this repository."""
        self.sh("update-ref", "refs/remotes/origin/main", "main")
        merged_only, merge_path = fork_canary.approval_checks(self.git)
        pull = pr(head={"sha": head, "repo": {"full_name": "someone/utah-packages"}}, user={"login": "author"},
                  draft=False, labels=[])
        review = {"user": {"login": "maint", "type": "User"}, "state": "APPROVED", "commit_id": reviewed,
                  "submitted_at": submitted}
        pushed_at = max(p["created_at"] for p in pushes if p["head_sha"] == head)
        return fork_canary.approval(pull, [review], {"maint": "write"}, REPO, pushed_at, pushes,
                                    merged_only, merge_path)

    def test_an_approve_carries_over_a_rewrite_end_to_end(self):
        head = self.rewrite_same_change()
        pushes = [{"created_at": "2026-12-10T10:00:00Z", "head_sha": self.proven},
                  {"created_at": "2026-12-10T12:00:00Z", "head_sha": head}]
        self.assertEqual(self.approve_through(head, self.proven, pushes, "2026-12-10T11:00:00Z"),
                         ("maint", self.proven))

    def test_a_review_of_another_commit_re_pushed_into_a_rewrite_does_not_count(self):
        # Review finding: the maintainer reviews X; before the review lands the
        # author pushes Y (unreviewed, not containing X); then H = X plus a commit
        # that makes H's tree Y's. H's diff equals Y's and X is in H's history, so
        # the old merge_path let the Approve of X start Canary on Y's content.
        reviewed = self.proven
        self.sh("switch", "-q", "-C", "pr", "main")
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.write("packages/foo/foo.spec", ["Name: foo", "Source0: https://example.invalid/evil.tar"])
        unreviewed = self.commit("Y: not what was reviewed")
        self.sh("switch", "-q", "-C", "pr", reviewed)
        self.sh("merge", "-q", "--no-edit", "main")
        self.write("packages/foo/foo.spec", ["Name: foo", "Source0: https://example.invalid/evil.tar"])
        head = self.commit("H: X plus Y's change")
        pushes = [{"created_at": "2026-12-10T10:00:00Z", "head_sha": reviewed},
                  {"created_at": "2026-12-10T10:30:00Z", "head_sha": unreviewed},
                  {"created_at": "2026-12-10T12:00:00Z", "head_sha": head}]
        with self.assertRaisesRegex(fork_canary.Refused, "names .* which is neither"):
            self.approve_through(head, reviewed, pushes, "2026-12-10T11:00:00Z")

    def test_an_approve_never_covers_a_rewritten_binary_change(self):
        (self.repo / "packages/foo/logo.bin").write_bytes(bytes(range(256)) * 4)
        self.proven = self.commit("a binary change")
        self.sh("switch", "-q", "-C", "pr", "main")
        self.edit(self.SHARED, 2, "line 2 from the pull request")
        self.write("packages/foo/foo.spec", ["Name: foo"])
        (self.repo / "packages/foo/logo.bin").write_bytes(bytes(range(256)) * 4)
        head = self.commit("squashed")
        self.assertRegex(self.approve_problem(head), "binary")

    def test_a_workflow_change_never_carries_over(self):
        # A copy pushed by hand for a .github/ change is not a proof to inherit.
        self.write(".github/workflows/x.yml", ["on: push"])
        self.proven = self.commit("a workflow change")
        self.assertRegex(self.problem(self.merge_main()), r"\.github/workflows/x\.yml")

    def test_an_approve_covers_a_merge_of_main_even_when_the_proof_does_not(self):
        # The Approve is about the pull request's own change; main's pipeline
        # moving is why Canary must run again, not a reason to review again.
        self.main_changes("tools/canary.py", ["changed"])
        head = self.merge_main()
        self.assertRegex(self.problem(head), "changed pipeline paths")
        self.assertIsNone(fork_canary.merge_only_problem(self.proven, head, "main", self.git))
        self.write("packages/foo/foo.spec", ["Name: foo", "Version: 2"])
        head = self.commit("an unreviewed change")
        self.assertRegex(fork_canary.merge_only_problem(self.proven, head, "main", self.git),
                         "is not a merge of main")

    def test_the_merges_between_two_heads_are_listed(self):
        first = self.merge_main()
        self.main_changes("packages/baz/baz.spec", ["Name: baz"])
        second = self.merge_main()
        self.assertEqual(fork_canary.merged_commits(self.proven, second, "main", self.git), {first, second})
        self.assertEqual(fork_canary.merged_commits(self.proven, self.proven, "main", self.git), set())

    def test_main_changing_only_recipes_docs_and_tests_carries_over(self):
        # setUp's main already changed docs/ and a recipe outside the canary set.
        self.main_changes("README.md", ["readme"])
        self.main_changes("tests/test_new.py", ["pass"])
        self.main_changes("packages/qux/qux.spec", ["Name: qux"])
        self.assertIsNone(self.problem(self.merge_main()))

    def test_main_changing_a_pipeline_path_does_not_carry_over(self):
        # The proven head was built with main's pipeline as it was; a merged
        # pipeline change was never built with the pull request (#900 review).
        main_tip, pr_tip = self.sh("rev-parse", "main"), self.sh("rev-parse", "pr")
        for name in ("tools/canary.py", "Justfile", ".github/workflows/rebuild-rpms.yml",
                     ".github/actions/x/action.yml", "config/buildroot-image", "Containerfile",
                     "locks/libical/buildroot_lock.json", "packages/libical/libical.spec",
                     "packages/python-typing-inspection/python-typing-inspection.spec",
                     "packages/policy.toml", "reports/x.json", ".packit.yaml", ".gitattributes",
                     "renovate.json"):
            with self.subTest(name=name):
                self.main_changes(name, ["changed on main"])
                problem = self.problem(self.merge_main())
                self.assertIsNotNone(problem)
                self.assertIn(f"main changed pipeline paths since {self.proven[:12]} was built ({name})", problem)
                self.assertIn("the proof does not carry over. A maintainer must dispatch "
                              "'Canary for a fork pull request' again", problem)
                self.sh("switch", "-q", "main")
                self.sh("reset", "-q", "--hard", main_tip)
                self.sh("switch", "-q", "pr")
                self.sh("reset", "-q", "--hard", pr_tip)

    def chain_on_both_sides(self):
        """Put a small Canary chain on main, and make the proven head a merge of it."""
        self.main_changes(".github/workflows/canary.yml",
                          ["jobs:", "  pass1:", "    uses: ./.github/workflows/rebuild-rpms.yml"])
        self.main_changes(".github/workflows/rebuild-rpms.yml",
                          ["jobs:", "  build:", "    steps:", "      - uses: ./.github/actions/load-buildroot"])
        self.main_changes(".github/actions/load-buildroot/action.yml", ["runs:", "  using: composite"])
        self.main_changes(".github/workflows/other.yml", ["on: push"])
        self.proven = self.merge_main()

    def test_main_changing_a_workflow_no_canary_uses_carries_over(self):
        self.chain_on_both_sides()
        self.main_changes(".github/workflows/other.yml", ["on: schedule"])
        self.assertIsNone(self.problem(self.merge_main()))

    def test_main_changing_a_workflow_the_canary_uses_does_not_carry_over(self):
        self.chain_on_both_sides()
        self.main_changes(".github/workflows/rebuild-rpms.yml", ["changed"])
        problem = self.problem(self.merge_main())
        self.assertIsNotNone(problem)
        self.assertIn(".github/workflows/rebuild-rpms.yml", problem)

    def test_main_changing_a_file_beside_a_used_action_does_not_carry_over(self):
        self.chain_on_both_sides()
        self.main_changes(".github/actions/load-buildroot/helper.sh", ["echo 2"])
        self.assertIn(".github/actions/load-buildroot/helper.sh", self.problem(self.merge_main()))

    def test_an_unused_workflow_is_left_out_of_the_notice_but_tools_still_count(self):
        self.chain_on_both_sides()
        self.main_changes(".github/workflows/other.yml", ["on: schedule"])
        self.main_changes("tools/a.py", ["x = 1"])
        problem = self.problem(self.merge_main())
        self.assertIn("(tools/a.py)", problem)

    def test_without_a_canary_workflow_every_workflow_still_counts(self):
        self.main_changes(".github/workflows/other.yml", ["on: schedule"])
        self.assertIn(".github/workflows/other.yml", self.problem(self.merge_main()))

    def test_only_paths_the_canary_neither_runs_nor_builds_are_inert(self):
        names = ["docs/a.md", "site/index.html", "tests/test_a.py", ".agents/skills/x/SKILL.md",
                 ".claude/skills", "AGENTS.md", "packages/foo/foo.spec", "tools/a.py", "Justfile",
                 "packages/libical/sources", "packages/x.toml", "README", ""]
        self.assertEqual(fork_canary.pipeline_changes(names, self.CANARY_SET),
                         ["Justfile", "README", "packages/libical/sources", "packages/x.toml", "tools/a.py"])

    def test_the_proof_command_carries_a_passed_run_over_a_merge_of_main(self):
        def run_proof(head, base_ref="main", runs=None):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "runs.json"
                path.write_text(json.dumps({"workflow_runs": runs or [dispatch_run(head_sha=self.proven)]}))
                argv = ["--runs-json", str(path), "--pr", "622", "--head-sha", head, "--base-ref", base_ref,
                        "--set", json.dumps(self.CANARY_SET)]
                with mock.patch.object(fork_canary, "BASE_GIT_REF", "main"), \
                        mock.patch("builtins.print") as out:
                    code = fork_canary.proof_main(argv, git=self.git)
                return code, "\n".join(str(c.args[0]) for c in out.call_args_list)

        merged = self.merge_main()
        code, out = run_proof(merged)
        self.assertEqual(code, 0, out)
        self.assertIn("only merged main", out)
        self.assertEqual(run_proof(merged, base_ref="release")[0], 1)
        self.assertEqual(run_proof(merged, runs=[dispatch_run(head_sha=self.proven, conclusion="failure")])[0], 1)
        self.main_changes("tools/new_tool.py", ["print()"])
        code, out = run_proof(self.merge_main())
        self.assertEqual(code, 1)
        self.assertIn("A maintainer must dispatch", out)
        self.write("packages/foo/foo.spec", ["Name: foo", "Version: 2"])
        code, out = run_proof(self.commit("an unreviewed change"))
        self.assertEqual(code, 1)
        self.assertIn("does not carry over", out)


class CommandLineEntryPointTests(unittest.TestCase):
    """The workflows run the tool as a program; tests that pass argv to main() miss that."""

    def run_tool(self, *args):
        import subprocess
        import sys
        return subprocess.run([sys.executable, str(ROOT / "tools" / "fork_canary.py"), *args],
                              capture_output=True, text=True, cwd=ROOT)

    def test_the_proof_subcommand_works_when_run_as_a_program(self):
        # canary.yml calls `python3 tools/fork_canary.py proof ...`. With no argv
        # passed to main() the subcommand was parsed as the default command and
        # failed on missing --files (seen on #622).
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runs.json"
            path.write_text(json.dumps({"workflow_runs": [dispatch_run()]}))
            ok = self.run_tool("proof", "--runs-json", str(path), "--pr", "622", "--head-sha", REVIEWED,
                               "--base-ref", "main", "--set", '["libical"]')
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("maintainer-run Canary passed", ok.stdout)
            path.write_text(json.dumps({"workflow_runs": []}))
            no = self.run_tool("proof", "--runs-json", str(path), "--pr", "622", "--head-sha", REVIEWED,
                               "--base-ref", "main", "--set", '["libical"]')
            self.assertEqual(no.returncode, 1)
            self.assertNotIn("usage:", no.stderr)

    def test_the_default_command_works_when_run_as_a_program(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "pr.json").write_text(json.dumps(pr()))
            (tmp / "files.txt").write_text("packages/foo/foo.spec\n")
            done = self.run_tool("--pr-json", str(tmp / "pr.json"), "--files", str(tmp / "files.txt"),
                                 "--repository", REPO, "--head-sha", REVIEWED)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("action=copy", done.stdout.splitlines())


class RefreshJobTests(unittest.TestCase):
    """The refresh job holds write permissions, so it must never run the pull request."""

    @classmethod
    def setUpClass(cls):
        cls.wf = yaml.safe_load(WORKFLOW.read_text())
        cls.job = cls.wf["jobs"]["refresh"]
        cls.steps = cls.job["steps"]

    def test_there_is_no_workflow_run_refresher_to_rely_on(self):
        # A workflow_run refresher never fired for a run started by this
        # workflow's GITHUB_TOKEN dispatch (#622); waiting in this job does not
        # depend on that trigger.
        self.assertFalse((ROOT / ".github" / "workflows" / "canary-fork-refresh.yml").exists())

    def test_it_runs_only_after_a_copy_was_dispatched(self):
        self.assertEqual(self.job["needs"], "dispatch")
        self.assertEqual(self.job["if"], "needs.dispatch.outputs.action == 'copy'")

    def test_it_never_checks_out_or_runs_anything_from_the_pull_request(self):
        for step in self.steps:
            self.assertFalse(str(step.get("uses", "")).startswith("actions/checkout"))
        runs = "\n".join(s.get("run", "") for s in self.steps)
        self.assertNotRegex(runs, r"\b(just|make|podman|docker|python3?|pip)\b")

    def test_no_expression_is_interpolated_into_a_script(self):
        # Interpolating ${{ ... }} into a script is how a crafted value becomes code.
        for step in self.steps:
            self.assertNotIn("${{", step.get("run", ""))

    def test_it_waits_for_the_run_it_dispatched_and_not_an_older_one(self):
        wait = next(s for s in self.steps if s.get("id") == "wait")
        self.assertEqual(wait["env"]["SINCE"], "${{ needs.dispatch.outputs.since }}")
        self.assertIn("select(.created_at >= $since)", wait["run"])
        self.assertIn("event=workflow_dispatch&branch=${branch}", wait["run"])

    def test_a_failed_run_is_reported_and_stops_before_any_refresh(self):
        names = [s.get("name") for s in self.steps]
        failed = next(s for s in self.steps if str(s.get("name", "")).startswith("Say so"))
        self.assertEqual(failed["if"], "steps.wait.outputs.conclusion != 'success'")
        self.assertIn("exit 1", failed["run"])
        self.assertLess(names.index(failed["name"]), names.index("Re-run the pull request's Canary on the proof"))

    def test_it_refreshes_only_the_commit_that_was_proven_on_an_open_pull_request(self):
        run = next(s for s in self.steps if s.get("name", "").startswith("Re-run"))["run"]
        self.assertIn('"$(jq -r .state pr.json)" != open', run)
        self.assertIn("moved=$(jq -r .head.sha pr.json)", run)
        self.assertIn('if [ "$moved" != "$HEAD_SHA" ]; then', run)

    def test_a_moved_head_is_only_re_run_quietly_never_reopened_or_approved(self):
        # The proof may carry over to a head that only merged main (#862); that
        # head's own Canary decides. Nobody reviewed it, so nothing is approved.
        run = next(s for s in self.steps if s.get("name", "").startswith("Re-run"))["run"]
        # YAML strips the block's indent, so the branch ends at the first fi in column 0.
        moved = run.split('if [ "$moved" != "$HEAD_SHA" ]; then', 1)[1].split("\nfi\n", 1)[0]
        self.assertNotIn("pr_run()", moved)
        self.assertIn("event=pull_request&head_sha=${moved}", moved)
        self.assertRegex(moved, r'if \[ "\$status" = completed \] && \[ "\$conclusion" = failure \]; then\s+gh run rerun "\$id" -R "\$REPOSITORY" --failed')
        self.assertIn("exit 0", moved)
        for forbidden in ("/approve", "gh pr close", "gh pr reopen"):
            self.assertNotIn(forbidden, moved)

    def test_the_reopen_fallback_comes_only_after_a_quiet_rerun_failed(self):
        run = next(s for s in self.steps if s.get("name", "").startswith("Re-run"))["run"]
        self.assertLess(run.index("gh run rerun"), run.index("gh pr close"))
        self.assertLess(run.index("gh pr close"), run.index("gh pr reopen"))

    def test_a_reopen_waits_for_the_merge_commit_to_catch_up_with_the_base_branch(self):
        # A pull request's run takes its workflow file from its merge commit,
        # which GitHub recomputes only after the reopen's own run has started
        # (#622). Reopening on a stale one starts a run with the old canary.yml.
        run = next(s for s in self.steps if s.get("name", "").startswith("Re-run"))["run"]
        self.assertIn("git/ref/pull/$PR/merge", run)
        self.assertIn(".parents[0].sha", run)
        self.assertIn("never caught up", run)
        self.assertLess(run.index("started_fresh=true; fi"), run.index("gh pr close"))
        self.assertLess(run.index("gh pr reopen"), run.index("never caught up"))

    def test_only_a_run_waiting_for_approval_is_approved_and_only_after_the_reopen(self):
        run = next(s for s in self.steps if s.get("name", "").startswith("Re-run"))["run"]
        self.assertEqual(run.count("/approve"), 1)
        self.assertRegex(run, r'if \[ "\$conclusion" = action_required \]; then\s+gh api -X POST "repos/\$REPOSITORY/actions/runs/\$id/approve"')
        self.assertLess(run.index("gh pr reopen"), run.index("/approve"))




if __name__ == "__main__":
    unittest.main()


ON_APPROVE = ROOT / ".github" / "workflows" / "canary-fork-on-approve.yml"
MAINTAINERS = {"maint": "write", "admin1": "admin", "reader": "read"}
# The head reached the pull request before the reviews below unless a test says otherwise.
PUSHED = "2026-11-20T09:00:00Z"


def review(login, state, sha=REVIEWED, at="2026-11-20T10:00:00Z", kind="User"):
    return {"user": {"login": login, "type": kind}, "state": state, "commit_id": sha, "submitted_at": at}


class ApproverTests(unittest.TestCase):
    """An automatic start happens only where a maintainer's Approve already stands on the head."""

    def approver(self, reviews, pull=None, permissions=MAINTAINERS, pushed=PUSHED):
        return fork_canary.approver(pull or pr(), reviews, permissions, REPO, pushed)

    def test_a_maintainer_approve_on_the_head_starts_it(self):
        self.assertEqual(self.approver([review("maint", "APPROVED")]), "maint")
        self.assertEqual(self.approver([review("admin1", "APPROVED")]), "admin1")

    def test_an_approve_of_an_older_commit_does_not(self):
        with self.assertRaisesRegex(fork_canary.Refused, "approved the current head"):
            self.approver([review("maint", "APPROVED", sha=MOVED)])

    def test_a_review_github_moved_onto_a_later_head_does_not(self):
        # Seen on #978: approved 11-11, the hive merged main into the branch on
        # 11-20, and GitHub reported the old Approve with the new commit_id.
        with self.assertRaisesRegex(fork_canary.Refused, "approved the current head"):
            self.approver([review("maint", "APPROVED", at="2026-11-11T15:04:00Z")],
                          pushed="2026-11-20T11:48:36Z")
        # The same Approve given after that head existed counts.
        self.assertEqual(self.approver([review("maint", "APPROVED", at="2026-11-20T12:00:00Z")],
                                       pushed="2026-11-20T11:48:36Z"), "maint")

    def test_a_head_pushed_after_the_approve_does_not_whatever_its_commit_dates_say(self):
        # The fork's author can backdate a commit; only GitHub's push time is read.
        with self.assertRaisesRegex(fork_canary.Refused, "approved the current head"):
            self.approver([review("maint", "APPROVED", at="2026-11-20T10:00:00Z")],
                          pushed="2026-11-20T10:00:01Z")

    def test_an_unreadable_or_missing_push_time_never_counts_as_older(self):
        # Empty is what the workflow passes when the head has no read-only run.
        for pushed in ("", "yesterday", "2026-11-20T09:00:00"):
            with self.subTest(pushed=pushed), self.assertRaises(fork_canary.Refused):
                self.approver([review("maint", "APPROVED")], pushed=pushed)
        with self.assertRaises(fork_canary.Refused):
            self.approver([review("maint", "APPROVED", at=None)])

    def test_reviews_without_write_access_bots_and_the_author_do_not_count(self):
        bot = review("hive[bot]", "APPROVED", kind="Bot")
        author = review("someone", "APPROVED")
        for reviews in ([review("reader", "APPROVED")], [review("stranger", "APPROVED")], [bot], [author]):
            with self.subTest(reviews=reviews), self.assertRaises(fork_canary.Refused):
                self.approver(reviews, pr(user={"login": "someone"}),
                              {**MAINTAINERS, "hive[bot]": "write", "someone": "write"})

    def test_a_comment_is_not_an_approve(self):
        with self.assertRaises(fork_canary.Refused):
            self.approver([review("maint", "COMMENTED")])

    def test_a_maintainers_standing_changes_request_stops_it(self):
        reviews = [review("maint", "APPROVED"), review("admin1", "CHANGES_REQUESTED")]
        with self.assertRaisesRegex(fork_canary.Refused, "changes requested by admin1"):
            self.approver(reviews)

    def test_only_each_maintainers_latest_decisive_review_counts(self):
        later = "2026-11-20T11:00:00Z"
        # A changes request answered by a later Approve no longer blocks.
        self.assertEqual(self.approver([review("maint", "CHANGES_REQUESTED"),
                                        review("maint", "APPROVED", at=later)]), "maint")
        # A dismissed Approve no longer approves.
        with self.assertRaises(fork_canary.Refused):
            self.approver([review("maint", "APPROVED"), review("maint", "DISMISSED", at=later)])
        # A comment after an Approve leaves it standing.
        self.assertEqual(self.approver([review("maint", "APPROVED"),
                                        review("maint", "COMMENTED", at=later)]), "maint")

    def test_drafts_stop_labels_and_non_fork_pull_requests_are_left_alone(self):
        approved = [review("maint", "APPROVED")]
        for pull in (pr(draft=True), pr(state="closed"), pr(base={"ref": "release"}),
                     pr(head={"sha": REVIEWED, "repo": {"full_name": REPO}}),
                     pr(head={"sha": REVIEWED, "repo": None}),
                     *(pr(labels=[{"name": name}]) for name in sorted(fork_canary.STOP_LABELS))):
            with self.subTest(pull=pull), self.assertRaises(fork_canary.Refused):
                self.approver(approved, pull)

    def carried(self, reviews, merged_only, pushes=None, pull=None, pushed="2026-11-20T11:48:36Z",
                merge_path=None):
        # The head (REVIEWED) was pushed at 11:48; MOVED was the head before it.
        pushes = pushes if pushes is not None else [
            {"created_at": "2026-11-20T09:00:00Z", "head_sha": MOVED},
            {"created_at": pushed, "head_sha": REVIEWED},
        ]
        return fork_canary.approval(pull or pr(), reviews, MAINTAINERS, REPO, pushed, pushes, merged_only,
                                    merge_path)

    def test_an_approve_covers_a_later_head_that_only_merged_main(self):
        # #1230 on 2026-11-20: approved at 10:42 UTC, main merged in at 00:04,
        # and GitHub moved the Approve's commit_id onto the merge.
        seen = []

        def clean(approved, head):
            seen.append((approved, head))
            return None

        for commit_id in (MOVED, REVIEWED):
            with self.subTest(commit_id=commit_id):
                approve = review("maint", "APPROVED", sha=commit_id, at="2026-11-20T10:00:00Z")
                self.assertEqual(self.carried([approve], clean), ("maint", MOVED))
        # The merge check compared the commit that was the head at the Approve.
        self.assertEqual(seen, [(MOVED, REVIEWED)] * 2)

    def test_an_approve_of_the_exact_head_reports_that_head(self):
        self.assertEqual(self.carried([review("maint", "APPROVED", at="2026-11-20T12:00:00Z")],
                                      lambda approved, head: self.fail("no merge check needed")),
                         ("maint", REVIEWED))

    def test_anything_but_clean_merges_of_main_still_needs_a_new_approve(self):
        approve = review("maint", "APPROVED", sha=MOVED, at="2026-11-20T10:00:00Z")
        with self.assertRaisesRegex(fork_canary.Refused, "maint's Approve of bbbbbbbbbbbb does not cover it: "
                                    "c0ffee is not a merge of main"):
            self.carried([approve], lambda approved, head: "c0ffee is not a merge of main")

    def test_the_approved_commit_comes_from_push_records_not_from_the_review(self):
        never = lambda approved, head: self.fail("must not compare")
        other = "c" * 40
        cases = {
            # No push is recorded before the Approve, so nothing says what was reviewed.
            "no earlier push": ([review("maint", "APPROVED", sha=MOVED, at="2026-11-20T08:00:00Z")], None),
            # A push time that cannot be read voids the record rather than guessing.
            "unreadable push": ([review("maint", "APPROVED", sha=MOVED, at="2026-11-20T10:00:00Z")],
                                [{"created_at": "yesterday", "head_sha": MOVED},
                                 {"created_at": "2026-11-20T11:48:36Z", "head_sha": REVIEWED}]),
            "no pushes at all": ([review("maint", "APPROVED", sha=MOVED, at="2026-11-20T10:00:00Z")], []),
        }
        for name, (reviews, pushes) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(fork_canary.Refused, "approved the current head"):
                self.carried(reviews, never, pushes)

    def test_an_approve_github_moved_onto_an_earlier_merge_of_main_still_covers(self):
        # #972 on 2026-11-20: Danathar approved 02b4e85b at 10:42 UTC; GitHub
        # reported the Approve on 2948165c, a merge of main that later merges
        # then left behind, so it was neither the approved commit nor the head.
        between = "d" * 40
        clean = lambda approved, head: None
        path = lambda approved, head: {between, head}
        approve = review("maint", "APPROVED", sha=between, at="2026-11-20T10:00:00Z")
        self.assertEqual(self.carried([approve], clean, merge_path=path), ("maint", MOVED))
        # Without the merge path the same Approve is refused, and says why.
        with self.assertRaisesRegex(fork_canary.Refused, "maint's Approve names dddddddddddd, which is neither "
                                    "bbbbbbbbbbbb, the head when they approved, nor a merge of main after it"):
            self.carried([approve], clean)

    def test_a_review_naming_any_other_commit_is_refused(self):
        clean = lambda approved, head: None
        path = lambda approved, head: {"d" * 40, head}
        # A commit outside the merges, such as one older than the approved
        # commit (the reviewer looked at an earlier page), or none at all.
        for named in ("c" * 40, None):
            approve = review("maint", "APPROVED", sha=named, at="2026-11-20T10:00:00Z")
            with self.subTest(named=named), self.assertRaisesRegex(fork_canary.Refused, "maint's Approve names"):
                self.carried([approve], clean, merge_path=path)

    def test_the_commit_check_comes_after_the_merge_check(self):
        # A head that is not only merges is refused for that, whatever the review names.
        approve = review("maint", "APPROVED", sha="c" * 40, at="2026-11-20T10:00:00Z")
        with self.assertRaisesRegex(fork_canary.Refused, "does not cover it: c0ffee is not a merge of main"):
            self.carried([approve], lambda approved, head: "c0ffee is not a merge of main",
                         merge_path=lambda approved, head: self.fail("must not list merges"))

    def test_the_head_at_an_approve_is_the_newest_push_before_it(self):
        pushes = [{"created_at": "2026-11-20T09:00:00Z", "head_sha": MOVED},
                  {"created_at": "2026-11-20T11:00:00Z", "head_sha": REVIEWED},
                  {"created_at": "2026-11-20T10:00:00Z", "head_sha": "c" * 40}]
        at = fork_canary._when
        self.assertEqual(fork_canary.head_at(pushes, at("2026-11-20T10:30:00Z")), "c" * 40)
        self.assertEqual(fork_canary.head_at(pushes, at("2026-11-20T10:00:00Z")), "c" * 40)
        self.assertEqual(fork_canary.head_at(pushes, at("2026-11-20T12:00:00Z")), REVIEWED)
        self.assertIsNone(fork_canary.head_at(pushes, at("2026-11-20T08:00:00Z")))
        self.assertIsNone(fork_canary.head_at([*pushes, {"created_at": "2026-11-20T09:30:00Z",
                                                         "head_sha": "short"}], at("2026-11-20T12:00:00Z")))

    def test_stops_still_apply_to_a_carried_approve(self):
        clean = lambda approved, head: None
        approve = review("maint", "APPROVED", sha=MOVED, at="2026-11-20T10:00:00Z")
        with self.assertRaisesRegex(fork_canary.Refused, "changes requested by admin1"):
            self.carried([approve, review("admin1", "CHANGES_REQUESTED")], clean)
        for pull in (pr(draft=True), pr(labels=[{"name": "hold"}])):
            with self.subTest(pull=pull), self.assertRaises(fork_canary.Refused):
                self.carried([approve], clean, pull=pull)

    def test_without_a_merge_check_nothing_carries(self):
        approve = review("maint", "APPROVED", sha=MOVED, at="2026-11-20T10:00:00Z")
        with self.assertRaisesRegex(fork_canary.Refused, "approved the current head"):
            self.carried([approve], None)

    def test_the_command_prints_the_approver_or_why_not_and_never_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "pr.json").write_text(json.dumps(pr(number=7)))
            (tmp / "perm.json").write_text(json.dumps(MAINTAINERS))
            for reviews, expected in (([review("maint", "APPROVED")], "approved_by=maint"),
                                      ([], "skip: #7: no maintainer")):
                (tmp / "reviews.json").write_text(json.dumps(reviews))
                with self.subTest(expected=expected), mock.patch("builtins.print") as out:
                    code = fork_canary.main(["approved", "--pr-json", str(tmp / "pr.json"),
                                             "--reviews-json", str(tmp / "reviews.json"),
                                             "--permissions-json", str(tmp / "perm.json"),
                                             "--repository", REPO, "--head-pushed-at", PUSHED])
                self.assertEqual(code, 0)
                self.assertTrue(str(out.call_args_list[-1].args[0]).startswith(expected))
            (tmp / "reviews.json").write_text(json.dumps([review("maint", "APPROVED")]))
            (tmp / "pushes.json").write_text(json.dumps([{"created_at": PUSHED, "head_sha": REVIEWED}]))
            with mock.patch("builtins.print") as out:
                fork_canary.main(["approved", "--pr-json", str(tmp / "pr.json"),
                                  "--reviews-json", str(tmp / "reviews.json"),
                                  "--permissions-json", str(tmp / "perm.json"), "--repository", REPO,
                                  "--head-pushed-at", PUSHED, "--pushes-json", str(tmp / "pushes.json")])
            self.assertEqual([call.args[0] for call in out.call_args_list],
                             [f"approved_head={REVIEWED}", "approved_by=maint"])


class OnApproveWorkflowTests(unittest.TestCase):
    """The scheduler only reads the API and presses the existing button."""

    @classmethod
    def setUpClass(cls):
        cls.text = ON_APPROVE.read_text()
        cls.wf = yaml.safe_load(cls.text)
        cls.steps = cls.wf["jobs"]["start"]["steps"]
        cls.runs = "\n".join(s.get("run", "") for s in cls.steps)

    def test_it_holds_no_more_than_it_needs(self):
        self.assertEqual(self.wf["permissions"],
                         {"contents": "read", "pull-requests": "read", "actions": "write"})

    def test_it_never_checks_out_or_runs_a_pull_request(self):
        for step in self.steps:
            if str(step.get("uses", "")).startswith("actions/checkout"):
                # main's own ref with its history, and the token is not left on disk.
                self.assertEqual(step.get("with"),
                                 {"persist-credentials": False, "fetch-depth": 0, "filter": "blob:none"})
        self.assertNotRegex(self.runs, r"git (checkout|switch|merge|push|reset|worktree)")
        self.assertNotRegex(self.runs, r"\b(just|make|podman|docker)\b")
        # The one fetch brings the pull request's commits in as history only,
        # under a ref of their own; nothing is checked out from them.
        self.assertEqual(re.findall(r"git fetch[^\n]*", self.runs), [
            'git fetch --no-tags --quiet --filter=blob:none origin "+refs/pull/${pr}/head:refs/remotes/pull/${pr}"; then'])

    def test_a_carried_approve_does_not_start_a_workflow_change(self):
        # The button would refuse it, and a refused dispatch would use up the
        # head's one start, so the scheduler waits for an Approve on the head.
        files = self.runs.index('"repos/$REPOSITORY/pulls/$pr/files"')
        check = self.runs.index(
            'if [ "$approved_head" != "$head" ] && grep -q \'^\\.github/\' pr-files.txt; then', files)
        start = self.runs.index("gh workflow run canary-fork-pr.yml")
        self.assertLess(check, start)
        # Read into a file first: grep -q closing a pipe early would fail it under pipefail.
        self.assertNotIn("| grep -q '^\\.github/'", self.runs)

    def test_a_change_to_the_push_clock_is_never_started_by_an_approve(self):
        files = self.runs.index('"repos/$REPOSITORY/pulls/$pr/files"')
        check = self.runs.index("grep -qx '\\.github/workflows/canary-read-only\\.yml' pr-files.txt", files)
        self.assertLess(check, self.runs.index("gh workflow run canary-fork-pr.yml"))
        self.assertEqual(fork_canary.PUSH_CLOCK_WORKFLOW, ".github/workflows/canary-read-only.yml")

    def test_an_approve_carries_over_merges_of_main_only_through_the_tested_check(self):
        self.assertIn('--pushes-json pushes.json', self.runs)
        # The branch name is the fork author's: it is URL-encoded, and compared
        # in jq, never spliced into a program.
        self.assertIn("ref_uri=$(jq -rn --arg ref \"$head_ref\" '$ref | @uri')", self.runs)
        self.assertIn("branch=${ref_uri}", self.runs)
        self.assertIn("select(.head_repository.full_name == $repo and .head_branch == $ref) | {created_at, head_sha}",
                      self.runs)
        self.assertIn('-f approved_head="$approved_head"', self.runs)

    def test_it_only_dispatches_the_button_from_main_with_the_approver(self):
        dispatches = re.findall(r"gh workflow run (\S+)", self.runs)
        self.assertEqual(dispatches, ["canary-fork-pr.yml"])
        self.assertIn('--ref main', self.runs)
        self.assertIn('-f approved_by="$approved_by"', self.runs)

    def test_the_decision_is_the_tested_one(self):
        self.assertIn("python3 tools/fork_canary.py approved", self.runs)
        # It is told when the head was pushed, from GitHub's own run records,
        # never from the commit's dates, which the fork's author sets.
        self.assertIn('--head-pushed-at "$pushed_at"', self.runs)
        self.assertIn("canary-read-only.yml/runs?event=pull_request&head_sha=${head}", self.runs)
        # Only this pull request's own fork and branch: a run the same commit
        # got on another pull request must not stand in for this one's.
        self.assertIn('select(.head_repository.full_name == $repo and .head_branch == $ref)', self.runs)
        self.assertIn("| .created_at] | max // empty", self.runs)
        self.assertIn("head_repo=$(jq -r .head.repo.full_name pr.json)", self.runs)
        self.assertIn("head_ref=$(jq -r .head.ref pr.json)", self.runs)
        self.assertNotIn("committer.date", self.runs)
        self.assertNotIn("author.date", self.runs)

    def test_it_skips_heads_already_started_or_passed(self):
        self.assertIn('"Canary for fork pull request #${pr} at ${head}"', self.runs)
        self.assertIn("check_name=Canary", self.runs)
        self.assertIn("branch=canary/pr-${pr}&head_sha=${head}", self.runs)
