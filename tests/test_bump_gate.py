#!/usr/bin/env python3
"""The daily bump merges itself only when the packages it bumps build.

tools/bump_gate.py decides; .github/workflows/bump-upstream-gate.yml acts.
A wrong decision is silent in the worst direction -- a broken bump merged and
published to latest -- so every way to fail closed is covered here, along
with the workflow shape that keeps the gate from publishing, from merging a
commit it did not build, and from carrying anything but locks and recipes.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

from tools import bump_gate
from tools.bump_gate import (
    GATED_BRANCHES,
    HOLDS,
    LOCK,
    REVIEW_ONLY,
    already_posted,
    bumped,
    comment,
    disallowed,
    dump_holds,
    holdable,
    holds_only_verdict,
    load_review_only,
    locks_by_name,
    marker,
    merge_holds,
    parse_holds,
    parse_review_only,
    requeue,
    trimmable,
    verdict,
)

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
SHA = "0123456789abcdef0123456789abcdef01234567"


def on(workflow: dict) -> dict:
    return workflow.get("on", workflow.get(True))


class PathTests(unittest.TestCase):
    def test_only_the_lock_and_recipes_are_allowed(self) -> None:
        self.assertEqual(
            disallowed([
                "config/upstream-sources.json",
                "config/bump-holds.json",
                "reports/multimedia-closure.json",
                "packages/glib2/glib2.spec",
                "packages/glib2/sources",
            ]),
            [],
        )

    def test_anything_else_is_named(self) -> None:
        self.assertEqual(
            disallowed([
                "packages/glib2/sources",
                ".github/workflows/rebuild-rpms.yml",
                "tools/upstream_bump.py",
                "config/buildroot-image",
            ]),
            [".github/workflows/rebuild-rpms.yml", "config/buildroot-image",
             "tools/upstream_bump.py"],
        )


class BumpedTests(unittest.TestCase):
    base = {"glib2": {"name": "glib2", "version": "2.86.0"},
            "gtk4": {"name": "gtk4", "version": "4.20.0"}}

    def test_a_changed_lock_entry_is_bumped(self) -> None:
        head = {**self.base, "glib2": {"name": "glib2", "version": "2.86.1"}}
        self.assertEqual(bumped(self.base, head, []), ["glib2"])

    def test_a_changed_recipe_directory_is_bumped(self) -> None:
        self.assertEqual(
            bumped(self.base, self.base, ["packages/gtk4/gtk4.spec", "config/upstream-sources.json"]),
            ["gtk4"],
        )

    def test_a_removed_entry_is_named_so_the_plan_can_refuse_it(self) -> None:
        head = {"gtk4": self.base["gtk4"]}
        self.assertEqual(bumped(self.base, head, []), ["glib2"])

    def test_nothing_changed_is_empty(self) -> None:
        self.assertEqual(bumped(self.base, self.base, []), [])

    def test_locks_by_name_tolerates_a_missing_file(self) -> None:
        self.assertEqual(locks_by_name(None), {})


class VerdictTests(unittest.TestCase):
    def test_every_bumped_package_built(self) -> None:
        result = verdict('["glib2","gtk4"]', '["glib2","gtk4"]', "[]", "success")
        self.assertTrue(result.ok, result.reasons)

    def test_a_failed_bumped_package_blocks_and_is_named(self) -> None:
        result = verdict('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]', "failure")
        self.assertFalse(result.ok)
        self.assertEqual(result.failed, ["gtk4"])
        self.assertTrue(any("`gtk4`" in reason for reason in result.reasons))

    def test_a_failed_run_with_no_named_failure_still_blocks(self) -> None:
        result = verdict('["glib2"]', '["glib2"]', "[]", "failure")
        self.assertFalse(result.ok)

    def test_a_cancelled_or_skipped_build_blocks(self) -> None:
        for outcome in ("cancelled", "skipped", ""):
            with self.subTest(outcome=outcome):
                self.assertFalse(verdict('["glib2"]', '["glib2"]', "[]", outcome).ok)

    def test_missing_outputs_block(self) -> None:
        self.assertFalse(verdict('["glib2"]', "", "[]", "success").ok)
        self.assertFalse(verdict('["glib2"]', '["glib2"]', "", "success").ok)
        self.assertFalse(verdict('["glib2"]', "not json", "[]", "success").ok)

    def test_a_bumped_package_nothing_built_blocks(self) -> None:
        result = verdict('["glib2","gtk4"]', '["glib2"]', "[]", "success")
        self.assertFalse(result.ok)
        self.assertTrue(any("not selected" in reason and "`gtk4`" in reason
                            for reason in result.reasons))

    def test_no_bumped_packages_blocks(self) -> None:
        self.assertFalse(verdict("[]", "[]", "[]", "success").ok)
        self.assertFalse(verdict("", "[]", "[]", "success").ok)

    def test_an_unrelated_failure_blocks_too(self) -> None:
        result = verdict('["glib2"]', '["glib2","pango"]', '["pango"]', "failure")
        self.assertFalse(result.ok)
        self.assertTrue(any("other packages" in reason for reason in result.reasons))

    def test_a_direct_consumer_failure_is_attributed_to_its_bumped_provider(self) -> None:
        bumped = '["intel-gmmlib"]'
        build_list = '["intel-gmmlib","intel-media-driver-free"]'
        failed = '["intel-media-driver-free"]'
        providers = {"intel-media-driver-free": {"intel-gmmlib"}}

        result = verdict(bumped, build_list, failed, "failure")

        self.assertFalse(result.ok)
        self.assertTrue(any("other packages" in reason for reason in result.reasons))
        self.assertEqual(
            holdable(bumped, build_list, failed, "failure", providers=providers),
            ["intel-gmmlib"],
        )

    def test_a_source_download_failure_is_named_separately(self) -> None:
        result = verdict(
            '["glib2","gtk4","waypipe"]',
            '["glib2","gtk4","waypipe"]',
            '["gtk4","waypipe"]',
            "failure",
            "[]",
            '["waypipe"]',
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.source_failed, ["waypipe"])
        self.assertEqual(result.outage, [])
        self.assertTrue(any("downloading their source" in reason and "`waypipe`" in reason
                            for reason in result.reasons))
        self.assertTrue(any("bumped packages failed to build: `gtk4`" in reason
                            for reason in result.reasons))

    def test_missing_source_failed_output_blocks(self) -> None:
        result = verdict('["glib2"]', '["glib2"]', "[]", "success", "[]", "")
        self.assertFalse(result.ok)
        self.assertTrue(any("downloading their source" in reason for reason in result.reasons))


class HoldableTests(unittest.TestCase):
    """Which failures may be held so the rest of the bump merges.

    Run 37129679613 failed 12 of 22 bumped packages and merged none of the
    10 that built. Holding is the way forward, but only for a verdict the gate
    fully accounts for; everything else keeps failing closed for a human.
    """

    def test_the_failed_bumped_packages_are_held(self) -> None:
        self.assertEqual(
            holdable('["fish","glib2","gtk4"]', '["fish","glib2","gtk4"]', '["gtk4","fish"]', "failure"),
            ["fish", "gtk4"],
        )

    def test_every_bumped_package_failing_is_still_held(self) -> None:
        # What is left is the holds file alone; the plan merges that.
        self.assertEqual(holdable('["gtk4"]', '["gtk4"]', '["gtk4"]', "failure"), ["gtk4"])

    def test_nothing_failed_holds_nothing(self) -> None:
        self.assertEqual(holdable('["gtk4"]', '["gtk4"]', "[]", "success"), [])

    def test_a_cancelled_or_skipped_build_holds_nothing(self) -> None:
        for outcome in ("cancelled", "skipped", ""):
            with self.subTest(outcome=outcome):
                self.assertEqual(holdable('["gtk4"]', '["gtk4"]', '["gtk4"]', outcome), [])

    def test_missing_outputs_hold_nothing(self) -> None:
        self.assertEqual(holdable('["gtk4"]', "", '["gtk4"]', "failure"), [])
        self.assertEqual(holdable('["gtk4"]', '["gtk4"]', "", "failure"), [])
        self.assertEqual(holdable("", '["gtk4"]', '["gtk4"]', "failure"), [])

    def test_an_unselected_bumped_package_holds_nothing(self) -> None:
        self.assertEqual(holdable('["glib2","gtk4"]', '["gtk4"]', '["gtk4"]', "failure"), [])

    def test_a_failure_outside_the_bump_holds_nothing(self) -> None:
        self.assertEqual(
            holdable('["glib2","gtk4"]', '["glib2","gtk4","pango"]', '["gtk4","pango"]', "failure"), []
        )

    def test_a_failed_consumer_holds_every_bumped_provider_it_requires(self) -> None:
        self.assertEqual(
            holdable(
                '["glib2","gtk4"]', '["glib2","gtk4","app"]', '["app"]', "failure",
                providers={"app": {"glib2", "gtk4"}},
            ),
            ["glib2", "gtk4"],
        )

    def test_an_unattributable_failure_keeps_the_whole_run_open(self) -> None:
        self.assertEqual(
            holdable(
                '["glib2","gtk4"]', '["glib2","gtk4","app","pango"]',
                '["app","pango"]', "failure",
                providers={"app": {"glib2"}},
            ),
            [],
        )

    def test_a_consumer_source_failure_drops_its_providers_without_holding(self) -> None:
        self.assertEqual(
            trimmable(
                '["glib2","gtk4","pango"]', '["glib2","gtk4","pango","app"]',
                '["app"]', "failure", source_failed_raw='["app"]',
                providers={"app": {"glib2", "gtk4"}},
            ),
            ([], ["glib2", "gtk4"]),
        )

    def test_a_build_failure_still_holds_beside_a_consumer_source_failure(self) -> None:
        self.assertEqual(
            trimmable(
                '["glib2","gtk4","pango"]', '["glib2","gtk4","pango","app","tool"]',
                '["app","tool"]', "failure", source_failed_raw='["app"]',
                providers={"app": {"glib2", "gtk4"}, "tool": {"gtk4"}},
            ),
            (["gtk4"], ["glib2"]),
        )

    def test_a_consumer_failure_never_holds_a_provider_that_never_built(self) -> None:
        self.assertEqual(
            trimmable(
                '["glib2","gtk4"]', '["glib2","gtk4","app"]',
                '["glib2","app"]', "failure", source_failed_raw='["glib2"]',
                providers={"app": {"glib2"}},
            ),
            ([], ["glib2"]),
        )

    def test_a_consumer_source_failure_that_leaves_nothing_checked_trims_nothing(self) -> None:
        self.assertEqual(
            trimmable(
                '["glib2"]', '["glib2","app"]', '["app"]', "failure",
                source_failed_raw='["app"]', providers={"app": {"glib2"}},
            ),
            ([], []),
        )

    def test_an_unattributable_consumer_source_failure_trims_nothing(self) -> None:
        self.assertEqual(
            trimmable(
                '["glib2","gtk4"]', '["glib2","gtk4","app"]', '["app"]', "failure",
                source_failed_raw='["app"]', providers={},
            ),
            ([], []),
        )

    def test_a_failure_on_the_network_holds_nothing(self) -> None:
        # Run 43825333649 held 16 bumps that never built: the package server
        # was down (#1179). A version nothing built proved nothing.
        self.assertEqual(
            holdable('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]', "failure", '["gtk4"]'), []
        )

    def test_a_mixed_run_holds_nothing(self) -> None:
        self.assertEqual(
            holdable('["fish","glib2","gtk4"]', '["fish","glib2","gtk4"]', '["fish","gtk4"]',
                     "failure", '["fish"]'),
            [],
        )

    def test_a_real_build_failure_is_still_held(self) -> None:
        self.assertEqual(
            holdable('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]', "failure", "[]"), ["gtk4"]
        )

    def test_an_unreported_network_list_holds_nothing(self) -> None:
        self.assertEqual(holdable('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]', "failure", ""), [])

    def test_rawhide_reimports_and_other_branches_hold_nothing(self) -> None:
        # Rawhide recipe re-imports do not read config/bump-holds.json; a failed
        # build leaves the PR open with a comment instead of holding (#1358).
        for branch in ("bump/rawhide-imports", "main", ""):
            with self.subTest(branch=branch):
                self.assertEqual(
                    holdable('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]',
                             "failure", "[]", branch=branch),
                    [],
                )
        self.assertEqual(
            holdable('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]',
                     "failure", "[]", branch="bump/upstream-sources"),
            ["gtk4"],
        )

    def test_source_download_failure_drops_only_that_package_and_holds_broken_recipes(self) -> None:
        # One re-packed archive or unreachable upstream must not stop the gate
        # from holding genuinely broken packages or merging the good ones (#1663).
        self.assertEqual(
            trimmable(
                '["glib2","gtk4","waypipe"]',
                '["glib2","gtk4","waypipe"]',
                '["gtk4","waypipe"]',
                "failure",
                "[]",
                '["waypipe"]',
            ),
            (["gtk4"], ["waypipe"]),
        )
        self.assertEqual(
            holdable(
                '["glib2","gtk4","waypipe"]',
                '["glib2","gtk4","waypipe"]',
                '["gtk4","waypipe"]',
                "failure",
                "[]",
                source_failed_raw='["waypipe"]',
            ),
            ["gtk4"],
        )

    def test_source_download_failure_beside_good_updates_drops_without_holding(self) -> None:
        self.assertEqual(
            trimmable(
                '["glib2","waypipe"]',
                '["glib2","waypipe"]',
                '["waypipe"]',
                "failure",
                "[]",
                '["waypipe"]',
            ),
            ([], ["waypipe"]),
        )

    def test_source_download_failure_beside_only_broken_recipes_still_holds_them(self) -> None:
        # Dropping waypipe and holding gtk4 leaves a holds-only diff that can merge.
        self.assertEqual(
            trimmable(
                '["gtk4","waypipe"]',
                '["gtk4","waypipe"]',
                '["gtk4","waypipe"]',
                "failure",
                "[]",
                '["waypipe"]',
            ),
            (["gtk4"], ["waypipe"]),
        )

    def test_every_bumped_package_failing_source_download_trims_nothing(self) -> None:
        # Nothing built and nothing to hold: dropping every bumped package would
        # leave an empty diff, so leave the PR open for the next daily run.
        self.assertEqual(
            trimmable(
                '["waypipe"]',
                '["waypipe"]',
                '["waypipe"]',
                "failure",
                "[]",
                '["waypipe"]',
            ),
            ([], []),
        )

    def test_package_server_outage_still_vetoes_trimming_even_with_source_failure(self) -> None:
        self.assertEqual(
            trimmable(
                '["fish","glib2","gtk4","waypipe"]',
                '["fish","glib2","gtk4","waypipe"]',
                '["fish","gtk4","waypipe"]',
                "failure",
                '["fish"]',
                '["waypipe"]',
            ),
            ([], []),
        )

    def test_unreported_or_stray_source_failure_trims_nothing(self) -> None:
        self.assertEqual(
            trimmable('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]', "failure", "[]", ""),
            ([], []),
        )
        self.assertEqual(
            trimmable(
                '["glib2","gtk4"]',
                '["glib2","gtk4"]',
                '["gtk4"]',
                "failure",
                "[]",
                '["glib2"]',
            ),
            ([], []),
        )

    def test_rawhide_reimports_never_drop_source_failures(self) -> None:
        self.assertEqual(
            trimmable(
                '["glib2","waypipe"]',
                '["glib2","waypipe"]',
                '["waypipe"]',
                "failure",
                "[]",
                '["waypipe"]',
                branch="bump/rawhide-imports",
            ),
            ([], []),
        )


class HoldsFileTests(unittest.TestCase):
    def test_missing_or_empty_is_no_holds(self) -> None:
        self.assertEqual(parse_holds(None), {})
        self.assertEqual(parse_holds(""), {})

    def test_round_trips_sorted(self) -> None:
        holds = {"gtk4": {"version": "4.20.1", "run": "u"}, "fish": {"version": "4.9.3", "run": "u"}}
        text = dump_holds(holds)
        self.assertEqual(parse_holds(text), holds)
        self.assertLess(text.index('"fish"'), text.index('"gtk4"'))

    def test_a_malformed_file_raises_rather_than_releasing_every_hold(self) -> None:
        for text in ('[]', '{"holds": []}', '{"holds": {"fish": {}}}',
                     '{"holds": {"fish": {"version": ""}}}', '{"holds": {"fish": "4.9.3"}}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_holds(text)

    def test_the_committed_holds_file_parses(self) -> None:
        path = ROOT / HOLDS
        if path.is_file():
            parse_holds(path.read_text())


class ReviewOnlyFileTests(unittest.TestCase):
    def test_missing_or_empty_is_nothing_guarded(self) -> None:
        self.assertEqual(parse_review_only(None), set())
        self.assertEqual(parse_review_only("# only a comment\n\n"), set())

    def test_names_are_read_with_comments_stripped(self) -> None:
        self.assertEqual(parse_review_only("gdm  # display manager\n ppp\n"), {"gdm", "ppp"})

    def test_the_committed_list_names_only_locked_packages(self) -> None:
        lock = json.loads((bump_gate.ROOT / LOCK).read_text())
        locked = {entry["name"] for entry in lock["packages"]}
        listed = load_review_only(bump_gate.ROOT)
        self.assertTrue(listed, "the committed list guards nothing")
        self.assertEqual(sorted(listed - locked), [])


class HoldsOnlyVerdictTests(unittest.TestCase):
    def test_merges_when_nothing_was_bumped_or_built(self) -> None:
        self.assertTrue(holds_only_verdict("[]", "skipped").ok)

    def test_refuses_when_a_package_was_named_or_something_built(self) -> None:
        self.assertFalse(holds_only_verdict('["gtk4"]', "skipped").ok)
        self.assertFalse(holds_only_verdict("[]", "success").ok)
        self.assertFalse(holds_only_verdict("", "skipped").ok)


class CommentTests(unittest.TestCase):
    def test_the_comment_names_failures_and_carries_its_marker(self) -> None:
        result = verdict('["gtk4"]', '["gtk4"]', '["gtk4"]', "failure")
        text = comment(result, SHA, "https://example.invalid/run/1")
        self.assertIn("`gtk4`", text)
        self.assertIn("https://example.invalid/run/1", text)
        self.assertIn(marker(SHA, ["gtk4"]), text)

    def test_a_holding_comment_says_what_is_held_and_how_to_release_it(self) -> None:
        result = verdict('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]', "failure")
        text = comment(result, SHA, "u", held=["gtk4"])
        self.assertIn("holding `gtk4`", text)
        self.assertIn(HOLDS, text)
        self.assertIn(marker(SHA, ["gtk4"]), text)

    def test_non_holding_comment_names_the_gated_branch(self) -> None:
        result = verdict('["glib2","gtk4"]', '["glib2","gtk4"]', '["gtk4"]', "failure")
        text = comment(result, SHA, "u", held=[], branch="bump/rawhide-imports")
        self.assertIn("`bump/rawhide-imports`", text)
        self.assertNotIn("`bump/upstream-sources`", text)
        self.assertNotIn("holding", text)

    def test_the_same_verdict_on_the_same_commit_is_posted_once(self) -> None:
        earlier = "first\n" + marker(SHA, ["gtk4", "glib2"]) + "\nsecond"
        self.assertTrue(already_posted(earlier, SHA, ["glib2", "gtk4"]))
        self.assertFalse(already_posted(earlier, SHA, ["gtk4"]))
        self.assertFalse(already_posted(earlier, "f" * 40, ["glib2", "gtk4"]))
        self.assertFalse(already_posted("", SHA, []))

    def test_holding_and_dropping_comment_names_both_and_warns_about_sha512(self) -> None:
        result = verdict(
            '["glib2","gtk4","waypipe"]',
            '["glib2","gtk4","waypipe"]',
            '["gtk4","waypipe"]',
            "failure",
            "[]",
            '["waypipe"]',
        )
        text = comment(result, SHA, "u", held=["gtk4"], dropped=["waypipe"])
        self.assertIn("holding `gtk4`", text)
        self.assertIn("dropping `waypipe`", text)
        self.assertIn("without holding them", text)
        self.assertIn("SHA-512 mismatch", text)
        self.assertIn(marker(SHA, ["gtk4", "waypipe"]), text)

    def test_dropping_only_comment_does_not_claim_anything_was_held(self) -> None:
        result = verdict(
            '["glib2","waypipe"]',
            '["glib2","waypipe"]',
            '["waypipe"]',
            "failure",
            "[]",
            '["waypipe"]',
        )
        text = comment(result, SHA, "u", held=[], dropped=["waypipe"])
        self.assertIn("Nothing was merged, published or held", text)
        self.assertIn("dropping `waypipe`", text)
        self.assertIn("SHA-512 mismatch", text)

    def test_untrimmed_source_failure_comment_warns_about_sha512(self) -> None:
        result = verdict(
            '["waypipe"]',
            '["waypipe"]',
            '["waypipe"]',
            "failure",
            "[]",
            '["waypipe"]',
        )
        text = comment(result, SHA, "u", held=[], dropped=[])
        self.assertIn("could not download their sources", text)
        self.assertIn("SHA-512 mismatch", text)
        self.assertIn("tampered upstream", text)
        self.assertNotIn("package server was not answering", text)
        self.assertNotIn("nothing needs fixing", text)

    def test_outage_plus_source_failure_comment_covers_both(self) -> None:
        result = verdict(
            '["fish","waypipe"]',
            '["fish","waypipe"]',
            '["fish","waypipe"]',
            "failure",
            '["fish"]',
            '["waypipe"]',
        )
        text = comment(result, SHA, "u", held=[], dropped=[])
        self.assertIn("could not download what they need", text)
        self.assertIn("SHA-512 mismatch", text)


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "gate@example.invalid")
        self.git("config", "user.name", "gate")
        self.write_lock({"glib2": "2.86.0", "gtk4": "4.20.0"})
        (self.tmp / "packages" / "glib2").mkdir(parents=True)
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text("Version: 2.86.0\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.tmp, check=True,
                              capture_output=True, text=True).stdout

    def write_lock(self, versions: dict[str, str]) -> None:
        (self.tmp / "config").mkdir(exist_ok=True)
        (self.tmp / "config" / "upstream-sources.json").write_text(json.dumps({
            "schema": 1,
            "packages": [{"name": n, "version": v} for n, v in versions.items()],
        }))

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "bump")
        return self.git("rev-parse", "HEAD").strip()

    def plan(self, head: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(bump_gate, "ROOT", self.tmp), \
                redirect_stdout(out), redirect_stderr(err):
            code = bump_gate.main(["plan", "--base", self.base, "--head", head])
        return code, out.getvalue(), err.getvalue()

    def test_plan_names_the_bumped_packages(self) -> None:
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.0"})
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text("Version: 2.86.1\n")
        code, out, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"packages": ["glib2"], "holds_only": False})

    def test_plan_lets_the_holds_file_ride_along(self) -> None:
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.0"})
        (self.tmp / HOLDS).write_text(dump_holds({"gtk4": {"version": "4.20.1", "run": "u"}}))
        code, out, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["packages"], ["glib2"])

    def test_plan_names_a_holds_only_diff(self) -> None:
        (self.tmp / HOLDS).write_text(dump_holds({"gtk4": {"version": "4.20.1", "run": "u"}}))
        code, out, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"packages": [], "holds_only": True})

    def test_a_holds_only_diff_may_not_change_the_lock_content(self) -> None:
        (self.tmp / HOLDS).write_text(dump_holds({"gtk4": {"version": "4.20.1", "run": "u"}}))
        lock = self.tmp / "config" / "upstream-sources.json"
        document = json.loads(lock.read_text())
        document["schema"] = 2
        lock.write_text(json.dumps(document))
        self.assertEqual(self.plan(self.commit())[0], 1)

    def test_plan_refuses_a_holds_file_it_cannot_read(self) -> None:
        (self.tmp / HOLDS).write_text('{"holds": {"gtk4": {}}}')
        code, out, err = self.plan(self.commit())
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("holds file", err)

    def test_plan_refuses_a_change_outside_the_lock_and_recipes(self) -> None:
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.0"})
        (self.tmp / "tools").mkdir()
        (self.tmp / "tools" / "evil.py").write_text("")
        code, out, err = self.plan(self.commit())
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("tools/evil.py", err)

    def test_plan_refuses_a_recipe_the_inventory_does_not_know(self) -> None:
        (self.tmp / "packages" / "stray").mkdir()
        (self.tmp / "packages" / "stray" / "stray.spec").write_text("")
        code, _, err = self.plan(self.commit())
        self.assertEqual(code, 1)
        self.assertIn("stray", err)

    def test_plan_refuses_a_diff_with_no_recipe(self) -> None:
        self.assertEqual(self.plan(self.base)[0], 1)

    def guard(self, *names: str) -> None:
        (self.tmp / REVIEW_ONLY).write_text("# root daemons\n" + "".join(f"{n}\n" for n in names))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "guard")
        self.base = self.git("rev-parse", "HEAD").strip()

    def test_plan_refuses_to_move_a_review_only_lock_entry(self) -> None:
        self.guard("gtk4")
        self.write_lock({"glib2": "2.86.0", "gtk4": "4.20.1"})
        code, out, err = self.plan(self.commit())
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("gtk4", err)
        self.assertIn(REVIEW_ONLY, err)

    def test_plan_still_gates_other_bumps_beside_a_guarded_package(self) -> None:
        self.guard("gtk4")
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.0"})
        code, out, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["packages"], ["glib2"])

    def test_plan_lets_a_guarded_recipe_move_when_its_lock_does_not(self) -> None:
        # A Rawhide recipe re-import touches packages/<name>/ but moves no
        # bytes; the guard is about the upstream payload, not the recipe.
        self.guard("glib2")
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text("Version: 2.86.0\n# fedora\n")
        code, out, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["packages"], ["glib2"])

    def test_plan_refuses_a_bump_that_edits_the_review_only_list(self) -> None:
        self.guard("gtk4")
        self.write_lock({"glib2": "2.86.0", "gtk4": "4.20.1"})
        (self.tmp / REVIEW_ONLY).write_text("")
        code, _, err = self.plan(self.commit())
        self.assertEqual(code, 1)
        self.assertIn(REVIEW_ONLY, err)

    def decide(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = bump_gate.main([
                "decide", *args, "--sha", SHA, "--run-url", "u",
                "--comment", str(self.tmp / "c.md"),
                "--failed-output", str(self.tmp / "f.json"),
                "--hold-output", str(self.tmp / "h.json"),
                "--drop-output", str(self.tmp / "d.json"),
            ])
        return code, out.getvalue()

    def test_decide_passes_and_writes_nothing(self) -> None:
        code, _ = self.decide("--bumped", '["glib2"]', "--build-list", '["glib2"]',
                              "--failed", "[]", "--result", "success")
        self.assertEqual(code, 0)
        self.assertFalse((self.tmp / "c.md").exists())
        self.assertFalse((self.tmp / "h.json").exists())

    def test_decide_fails_and_writes_the_comment_and_failed_list(self) -> None:
        code, out = self.decide("--bumped", '["glib2"]', "--build-list", '["glib2"]',
                                "--failed", '["glib2"]', "--result", "failure")
        self.assertEqual(code, 1)
        self.assertIn("::error title=bump gate::", out)
        self.assertIn(marker(SHA, ["glib2"]), (self.tmp / "c.md").read_text())
        self.assertEqual(json.loads((self.tmp / "f.json").read_text()), ["glib2"])
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), ["glib2"])

    def test_decide_uses_the_consumer_provider_map_for_holds(self) -> None:
        code, _ = self.decide(
            "--bumped", '["intel-gmmlib"]',
            "--build-list", '["intel-gmmlib","intel-media-driver-free"]',
            "--failed", '["intel-media-driver-free"]', "--result", "failure",
            "--providers", '{"intel-media-driver-free":["intel-gmmlib"]}',
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), ["intel-gmmlib"])

    def test_decide_holds_nothing_for_a_verdict_it_cannot_account_for(self) -> None:
        code, _ = self.decide("--bumped", '["glib2"]', "--build-list", '["glib2"]',
                              "--failed", '["glib2"]', "--result", "cancelled")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), [])

    def test_decide_holds_nothing_and_names_branch_for_rawhide_imports(self) -> None:
        code, _ = self.decide("--bumped", '["glib2","gtk4"]', "--build-list", '["glib2","gtk4"]',
                              "--failed", '["gtk4"]', "--result", "failure",
                              "--branch", "bump/rawhide-imports")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), [])
        text = (self.tmp / "c.md").read_text()
        self.assertIn("`gtk4`", text)
        self.assertIn("`bump/rawhide-imports`", text)
        self.assertNotIn("`bump/upstream-sources`", text)
        self.assertNotIn(HOLDS, text)

    def test_decide_passes_a_holds_only_change_that_built_nothing(self) -> None:
        code, _ = self.decide("--bumped", "[]", "--holds-only", "--result", "skipped")
        self.assertEqual(code, 0)
        code, _ = self.decide("--bumped", "[]", "--holds-only", "--result", "success")
        self.assertEqual(code, 1)

    def test_decide_names_an_outage_and_holds_nothing(self) -> None:
        code, _ = self.decide("--bumped", '["glib2","gtk4"]', "--build-list", '["glib2","gtk4"]',
                              "--failed", '["gtk4"]', "--infra-failed", '["gtk4"]',
                              "--result", "failure")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), [])
        text = (self.tmp / "c.md").read_text()
        self.assertIn("package-server outage", text)
        self.assertIn("held", text)
        self.assertNotIn("bumped packages failed to build", text)

    def test_decide_names_both_lists_for_a_mixed_run(self) -> None:
        code, _ = self.decide("--bumped", '["fish","glib2","gtk4"]',
                              "--build-list", '["fish","glib2","gtk4"]',
                              "--failed", '["fish","gtk4"]', "--infra-failed", '["fish"]',
                              "--result", "failure")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), [])
        text = (self.tmp / "c.md").read_text()
        self.assertIn("package-server outage, not a recipe failure: `fish`", text)
        self.assertIn("bumped packages failed to build: `gtk4`", text)

    def test_decide_splits_source_failures_to_drop_and_build_failures_to_hold(self) -> None:
        code, _ = self.decide("--bumped", '["fish","glib2","gtk4"]',
                              "--build-list", '["fish","glib2","gtk4"]',
                              "--failed", '["fish","gtk4"]',
                              "--infra-failed", "[]",
                              "--source-failed", '["fish"]',
                              "--result", "failure")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), ["gtk4"])
        self.assertEqual(json.loads((self.tmp / "d.json").read_text()), ["fish"])
        text = (self.tmp / "c.md").read_text()
        self.assertIn("downloading their source", text)
        self.assertIn("holding `gtk4`", text)
        self.assertIn("dropping `fish`", text)

    def test_decide_drops_source_failure_only_when_other_packages_built(self) -> None:
        code, _ = self.decide("--bumped", '["fish","glib2"]',
                              "--build-list", '["fish","glib2"]',
                              "--failed", '["fish"]',
                              "--infra-failed", "[]",
                              "--source-failed", '["fish"]',
                              "--result", "failure")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), [])
        self.assertEqual(json.loads((self.tmp / "d.json").read_text()), ["fish"])
        self.assertIn("dropping `fish`", (self.tmp / "c.md").read_text())

    def test_decide_drops_nothing_when_only_bumped_package_failed_source_download(self) -> None:
        code, _ = self.decide("--bumped", '["fish"]',
                              "--build-list", '["fish"]',
                              "--failed", '["fish"]',
                              "--infra-failed", "[]",
                              "--source-failed", '["fish"]',
                              "--result", "failure")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads((self.tmp / "h.json").read_text()), [])
        self.assertEqual(json.loads((self.tmp / "d.json").read_text()), [])
        self.assertIn("could not download their sources", (self.tmp / "c.md").read_text())

    def trim(self, head: str, hold: str = "[]", drop: str = "[]") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(bump_gate, "ROOT", self.tmp), \
                redirect_stdout(out), redirect_stderr(err):
            code = bump_gate.main(["trim", "--base", self.base, "--head", head,
                                   "--hold", hold, "--drop", drop,
                                   "--run-url", "https://example.invalid/run/9"])
        return code, out.getvalue(), err.getvalue()

    def test_trim_takes_held_packages_back_to_base_and_records_them(self) -> None:
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.1", "fish": "4.9.3"})
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text("Version: 2.86.1\n")
        (self.tmp / "packages" / "glib2" / "new.patch").write_text("+\n")
        (self.tmp / "packages" / "gtk4").mkdir()
        (self.tmp / "packages" / "gtk4" / "gtk4.spec").write_text("Version: 4.20.1\n")
        head = self.commit()
        code, out, err = self.trim(head, '["glib2","fish"]')
        self.assertEqual(code, 0, err)
        self.assertIn("held glib2 at 2.86.1", out)
        self.assertEqual(
            {e["name"]: e["version"] for e in json.loads((self.tmp / bump_gate.LOCK).read_text())["packages"]},
            {"glib2": "2.86.0", "gtk4": "4.20.1"},
        )
        # The recipe directory is exactly the base one: changed file restored,
        # added file gone.
        self.assertEqual((self.tmp / "packages" / "glib2" / "glib2.spec").read_text(), "Version: 2.86.0\n")
        self.assertFalse((self.tmp / "packages" / "glib2" / "new.patch").exists())
        self.assertTrue((self.tmp / "packages" / "gtk4" / "gtk4.spec").exists())
        holds = parse_holds((self.tmp / HOLDS).read_text())
        self.assertEqual(holds["glib2"], {"version": "2.86.1", "run": "https://example.invalid/run/9"})
        self.assertEqual(holds["fish"]["version"], "4.9.3")
        # What is left plans as exactly the packages that built, plus holds.
        trimmed = self.commit()
        code, planned, _ = self.plan(trimmed)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(planned)["packages"], ["gtk4"])

    def test_trim_of_every_package_leaves_a_holds_only_change(self) -> None:
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.0"})
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text("Version: 2.86.1\n")
        head = self.commit()
        self.assertEqual(self.trim(head, '["glib2"]')[0], 0)
        code, planned, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(planned), {"packages": [], "holds_only": True})

    def test_trim_keeps_existing_holds(self) -> None:
        (self.tmp / HOLDS).write_text(dump_holds({"pango": {"version": "1.60.0", "run": "old"}}))
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.0"})
        head = self.commit()
        self.assertEqual(self.trim(head, '["glib2"]')[0], 0)
        self.assertEqual(set(parse_holds((self.tmp / HOLDS).read_text())), {"glib2", "pango"})

    def test_trim_refuses_nothing_or_an_unknown_package(self) -> None:
        self.assertEqual(self.trim(self.base, "[]")[0], 1)
        code, _, err = self.trim(self.base, '["stray"]')
        self.assertEqual(code, 1)
        self.assertIn("stray", err)
        code, _, err = self.trim(self.base, '["glib2"]', '["glib2"]')
        self.assertEqual(code, 1)
        self.assertIn("both hold and drop", err)

    def test_trim_drops_without_holding_and_keeps_good_packages(self) -> None:
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.1"})
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text("Version: 2.86.1\n")
        (self.tmp / "packages" / "gtk4").mkdir()
        (self.tmp / "packages" / "gtk4" / "gtk4.spec").write_text("Version: 4.20.1\n")
        head = self.commit()
        code, out, err = self.trim(head, "[]", '["glib2"]')
        self.assertEqual(code, 0, err)
        self.assertIn("dropped glib2", out)
        self.assertEqual(
            {e["name"]: e["version"] for e in json.loads((self.tmp / bump_gate.LOCK).read_text())["packages"]},
            {"glib2": "2.86.0", "gtk4": "4.20.1"},
        )
        self.assertEqual((self.tmp / "packages" / "glib2" / "glib2.spec").read_text(), "Version: 2.86.0\n")
        self.assertFalse((self.tmp / HOLDS).exists())
        code, planned, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(planned), {"packages": ["gtk4"], "holds_only": False})

    def test_trim_holds_broken_and_drops_source_failed_together(self) -> None:
        self.write_lock({"glib2": "2.86.1", "gtk4": "4.20.1"})
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text("Version: 2.86.1\n")
        head = self.commit()
        code, out, err = self.trim(head, '["gtk4"]', '["glib2"]')
        self.assertEqual(code, 0, err)
        self.assertIn("held gtk4 at 4.20.1", out)
        self.assertIn("dropped glib2", out)
        holds = parse_holds((self.tmp / HOLDS).read_text())
        self.assertEqual(list(holds), ["gtk4"])
        # Both packages returned to base; only the hold for gtk4 remains.
        code, planned, _ = self.plan(self.commit())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(planned), {"packages": [], "holds_only": True})

    def test_seen_reads_comment_bodies_from_stdin(self) -> None:
        for text, expected in ((marker(SHA, ["glib2"]), 0), ("nothing", 1)):
            with self.subTest(expected=expected), \
                    mock.patch("sys.stdin", io.StringIO(text)):
                self.assertEqual(
                    bump_gate.main(["seen", "--sha", SHA, "--failed", '["glib2"]']), expected
                )


class GateWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = (WORKFLOWS / "bump-upstream-gate.yml").read_text()
        cls.workflow = yaml.safe_load(cls.text)
        cls.jobs = cls.workflow["jobs"]

    def test_dispatch_only_and_only_for_the_daily_branches(self) -> None:
        # The upstream bump and the Rawhide re-import; nothing else, and never
        # a GNOME-next target-cycle branch.
        self.assertEqual(set(on(self.workflow)), {"workflow_dispatch"})
        self.assertEqual(
            self.jobs["plan"]["if"],
            "github.ref == 'refs/heads/bump/upstream-sources' "
            "|| github.ref == 'refs/heads/bump/rawhide-imports'")
        self.assertNotIn("cycle", self.jobs["plan"]["if"])

    def test_a_newer_gate_cancels_an_older_one(self) -> None:
        self.assertTrue(self.workflow["concurrency"]["cancel-in-progress"])
        self.assertIn("github.ref", self.workflow["concurrency"]["group"])

    def test_the_build_includes_direct_consumers_and_publishes_nothing(self) -> None:
        build = self.jobs["build"]
        self.assertEqual(build["uses"], "./.github/workflows/rebuild-rpms.yml")
        self.assertIs(build["with"]["skip_publish"], True)
        self.assertEqual(build["with"]["factory_tag"], "latest")
        self.assertIs(build["with"]["include_direct_buildrequires_dependents"], True)
        self.assertNotIn("publish_tag", build["with"])
        self.assertEqual(build["with"]["packages"], "${{ needs.plan.outputs.packages }}")

    def test_the_gate_passes_the_build_graph_provider_map_to_holdable(self) -> None:
        verdict_step = next(
            step for step in self.jobs["merge"]["steps"]
            if step.get("name") == "Every bumped package and direct consumer built"
        )
        self.assertEqual(
            verdict_step["env"]["PROVIDERS"],
            "${{ needs.build.outputs.consumer_providers }}",
        )
        self.assertIn('--providers "$PROVIDERS"', verdict_step["run"])

        rebuild = yaml.safe_load((WORKFLOWS / "rebuild-rpms.yml").read_text())
        call_outputs = on(rebuild)["workflow_call"]["outputs"]
        self.assertEqual(
            call_outputs["consumer_providers"]["value"],
            "${{ jobs.prepare.outputs.consumer_providers }}",
        )
        self.assertEqual(
            rebuild["jobs"]["prepare"]["outputs"]["consumer_providers"],
            "${{ steps.matrix.outputs.consumer_providers }}",
        )

    def test_a_failed_verdict_never_reaches_the_merge(self) -> None:
        steps = self.jobs["merge"]["steps"]
        report = next(s for s in steps if s.get("name") == "Say why on the pull request")
        self.assertEqual(report["if"], "steps.verdict.outputs.ok != 'true'")
        self.assertTrue(report["run"].rstrip().endswith("exit 1"))
        # Every later step but the hold runs only on success, so the failed
        # step above keeps them from merging.
        report_at = steps.index(report)
        for step in steps[report_at + 1:]:
            if step.get("name") == "Hold the failed packages and gate the rest":
                continue
            self.assertNotIn("failure()", step.get("if", ""), step.get("name"))
            self.assertNotIn("always()", step.get("if", ""), step.get("name"))

    def test_a_partial_failure_holds_and_regates_without_merging(self) -> None:
        steps = self.jobs["merge"]["steps"]
        verdict_step = next(
            s for s in steps
            if s.get("name") == "Every bumped package and direct consumer built"
        )
        self.assertEqual(verdict_step["env"]["BRANCH"], "${{ github.ref_name }}")
        self.assertIn('--branch "$BRANCH"', verdict_step["run"])
        hold = next(s for s in steps if s.get("name") == "Hold the failed packages and gate the rest")
        self.assertIn("failure()", hold["if"])
        self.assertIn("github.ref == 'refs/heads/bump/upstream-sources'", hold["if"])
        self.assertNotIn("bump/rawhide-imports", hold["if"])
        self.assertIn("steps.verdict.outputs.hold != '[]'", hold["if"])
        self.assertIn("steps.verdict.outputs.drop != '[]'", hold["if"])
        self.assertEqual(verdict_step["env"]["SOURCE_FAILED"], "${{ needs.build.outputs.source_failed }}")
        self.assertIn('--source-failed "$SOURCE_FAILED"', verdict_step["run"])
        self.assertIn("--drop-output drop.json", verdict_step["run"])
        self.assertEqual(hold["env"]["DROP"], "${{ steps.verdict.outputs.drop }}")
        run = hold["run"]
        self.assertIn("tools/bump_gate.py trim", run)
        self.assertIn('--drop "$DROP"', run)
        # Fast-forward only: never a force push over a branch that moved.
        self.assertIn('git push origin "HEAD:refs/heads/bump/upstream-sources"', run)
        self.assertNotIn("--force", run)
        self.assertNotIn("gh pr merge", run)
        self.assertIn("gh workflow run bump-upstream-gate.yml", run)
        self.assertIn('"$head" != "$SHA"', run)
        self.assertEqual(self.jobs["merge"]["permissions"]["contents"], "write")

    def test_a_holds_only_change_builds_nothing(self) -> None:
        self.assertIn("needs.plan.outputs.holds_only != 'true'", self.jobs["build"]["if"])
        verdict_step = next(s for s in self.jobs["merge"]["steps"]
                            if s.get("name") == "Every bumped package and direct consumer built")
        self.assertIn("--holds-only", verdict_step["run"])

    def test_the_required_canary_is_dispatched_for_the_pull_request(self) -> None:
        run = "\n".join(s.get("run", "") for s in self.jobs["plan"]["steps"])
        self.assertIn('gh workflow run canary.yml', run)
        self.assertIn('-f pr="$PR"', run)
        canary = yaml.safe_load((WORKFLOWS / "canary.yml").read_text())
        self.assertIn("pr", on(canary)["workflow_dispatch"]["inputs"])

    def test_source_download_failures_are_separated_from_network_outages(self) -> None:
        stage = yaml.safe_load((WORKFLOWS / "build-stage.yml").read_text())
        steps = stage["jobs"]["build"]["steps"]
        fetch = next(s for s in steps if s.get("name") == "Fetch and verify direct upstream source")
        self.assertEqual(fetch.get("id"), "fetch_source")
        source_upload = next(s for s in steps if s.get("name") == "Record a failed source download")
        infra_upload = next(s for s in steps if s.get("name") == "Record a failure on the network")
        self.assertIn("steps.fetch_source.outcome == 'failure'", source_upload["if"])
        self.assertIn("source-s${{ inputs.stage }}-${{ matrix.package }}", source_upload["with"]["name"])
        self.assertEqual(source_upload["with"]["path"], "work/reports/infra-failure")
        self.assertIn("steps.fetch_source.outcome != 'failure'", infra_upload["if"])
        self.assertIn("infra-s${{ inputs.stage }}-${{ matrix.package }}", infra_upload["with"]["name"])

        rebuild = yaml.safe_load((WORKFLOWS / "rebuild-rpms.yml").read_text())
        self.assertEqual(
            on(rebuild)["workflow_call"]["outputs"]["source_failed"]["value"],
            "${{ jobs.report.outputs.source_failed }}",
        )
        report_job = rebuild["jobs"]["report"]
        self.assertEqual(report_job["outputs"]["source_failed"], "${{ steps.name.outputs.source_failed }}")
        name_step = next(s for s in report_job["steps"] if s.get("id") == "name")
        self.assertIn("--source-failed-output source-failed.json", name_step["run"])
        self.assertIn('source_failed=$(jq -c . source-failed.json)', name_step["run"])


class EnqueueBehaviorTests(unittest.TestCase):
    """Run the actual trusted shell and plan tool against real Git history.

    Only GitHub's remote API/CLI responses are fixtures. Candidate tools are
    deliberately never checked out or executed by the credentialed handoff.
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.origin = self.root / "origin"
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "-b", "main")
        self.git(self.origin, "config", "user.email", "gate@example.invalid")
        self.git(self.origin, "config", "user.name", "gate")
        for path, text in {
            "tools/bump_gate.py": (ROOT / "tools/bump_gate.py").read_text(),
            LOCK: json.dumps({"packages": [{"name": "glib2", "version": "1"},
                                           {"name": "guarded", "version": "1"}]}),
            REVIEW_ONLY: "guarded\n",
            HOLDS: '{"holds": {}}\n',
            "packages/glib2/glib2.spec": "Version: 1\n",
        }.items():
            self.put(path, text)
        self.git(self.origin, "add", ".")
        self.git(self.origin, "commit", "-qm", "trusted main")
        self.git(self.origin, "checkout", "-qb", "bump/upstream-sources")
        self.put("packages/glib2/glib2.spec", "Version: 2\n")
        self.commit_candidate()
        self.workspace = self.root / "workspace"
        subprocess.run(["git", "clone", "-q", "--branch", "main",
                        str(self.origin), str(self.workspace)], check=True)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "root = pathlib.Path(os.environ['FIXTURES'])\n"
            "args = sys.argv[1:]\n"
            "with (root / 'calls.jsonl').open('a') as f:\n"
            "    f.write(json.dumps({'args': args, 'token': os.environ.get('GH_TOKEN')}) + '\\n')\n"
            "if args[:2] == ['pr', 'checks']:\n"
            "    sys.exit(int(os.environ.get('CHECKS_EXIT', '0')))\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    print(os.environ['CURRENT_HEAD'])\n"
            "    sys.exit(0)\n"
            "if any(arg.endswith('/dispatches') for arg in args):\n"
            "    (root / 'dispatch.json').write_text(sys.stdin.read())\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['pr', 'list']:\n"
            "    name = 'prs.json'\n"
            "elif any('/jobs?' in arg for arg in args):\n"
            "    sequence = root / 'jobs-sequence.json'\n"
            "    if sequence.exists():\n"
            "        queued = json.loads(sequence.read_text())\n"
            "        data = queued.pop(0) if len(queued) > 1 else queued[0]\n"
            "        sequence.write_text(json.dumps(queued))\n"
            "        print(json.dumps(data))\n"
            "        sys.exit(0)\n"
            "    name = 'jobs.json'\n"
            "elif args[:2] == ['api', 'graphql']:\n"
            "    if any('enqueuePullRequest' in arg for arg in args):\n"
            "        pending = root / 'enqueue-pending'\n"
            "        if pending.exists() and int(pending.read_text()) > 0:\n"
            "            pending.write_text(str(int(pending.read_text()) - 1))\n"
            "            print('gh: Pull request Required status check \"Unit tests\" '\n"
            "                  'is in progress.', file=sys.stderr)\n"
            "            sys.exit(1)\n"
            "        if os.environ.get('ENQUEUE_EXIT'):\n"
            "            sys.exit(int(os.environ['ENQUEUE_EXIT']))\n"
            "        name = 'enqueue.json'\n"
            "    else:\n"
            "        if os.environ.get('DISCOVERY_EXIT'):\n"
            "            sys.exit(int(os.environ['DISCOVERY_EXIT']))\n"
            "        name = 'landing.json'\n"
            "elif any(arg.endswith('/merge') for arg in args):\n"
            "    name = 'merged.json'\n"
            "elif args[0] == 'api':\n"
            "    name = 'gate.json'\n"
            "else:\n"
            "    sys.exit('unexpected gh command: ' + repr(args))\n"
            "print((root / name).read_text())\n")
        gh.chmod(0o755)
        sleep = self.bin / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o755)
        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-enqueue.yml").read_text())
        self.validate = workflow["jobs"]["validate"]["steps"][1]["run"]
        self.merge = workflow["jobs"]["enqueue"]["steps"][1]["run"]
        gate_workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-gate.yml").read_text())
        self.handoff = gate_workflow["jobs"]["merge"]["steps"][-1]["run"]
        self.gate = {
            "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
            "path": ".github/workflows/bump-upstream-gate.yml",
            "head_repository": {"full_name": "projectbluefin/utah-packages"},
            "head_branch": "bump/upstream-sources", "head_sha": self.sha, "run_attempt": 2,
        }
        self.jobs = [{"jobs": []}, {"jobs": [{
            "name": "merge", "head_sha": self.sha, "conclusion": "success",
            "steps": [{"name": "Ready to land the commit that built",
                       "conclusion": "success"}],
        }]}]
        self.prs = [{"number": 42, "state": "OPEN", "baseRefName": "main",
                     "headRefName": "bump/upstream-sources", "headRefOid": self.sha,
                     "isCrossRepository": False}]
        self.landing = {"data": {"repository": {
            "mergeQueue": {"id": "MQ_main"},
            "pullRequest": {"id": "PR_42", "state": "OPEN", "baseRefName": "main",
                            "headRefOid": self.sha, "isCrossRepository": False},
        }}}
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "GH_TOKEN": "read-only-github-token", "REPOSITORY": "projectbluefin/utah-packages",
                    "RUN_ID": "123", "GITHUB_OUTPUT": str(self.root / "outputs"),
                    "FIXTURES": str(self.root)}

    @staticmethod
    def git(root: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                              text=True).stdout.strip()

    def put(self, path: str, text: str) -> None:
        dest = self.origin / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)

    def commit_candidate(self) -> None:
        self.git(self.origin, "add", ".")
        self.git(self.origin, "commit", "-qm", "candidate")
        self.sha = self.git(self.origin, "rev-parse", "HEAD")

    def refresh_head(self) -> None:
        self.commit_candidate()
        self.gate["head_sha"] = self.sha
        self.jobs[1]["jobs"][0]["head_sha"] = self.sha
        self.prs[0]["headRefOid"] = self.sha

    def run_validation(self) -> subprocess.CompletedProcess:
        for name, data in (("gate.json", self.gate), ("jobs.json", self.jobs), ("prs.json", self.prs)):
            (self.root / name).write_text(json.dumps(data))
        return subprocess.run(["bash", "-c", self.validate], cwd=self.workspace, env=self.env,
                              capture_output=True, text=True)

    def run_landing(self) -> subprocess.CompletedProcess:
        for name, data in (
            ("landing.json", self.landing),
            ("enqueue.json", {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "MQE_42"}}}}),
            ("merged.json", {"merged": True}),
        ):
            (self.root / name).write_text(json.dumps(data))
        return subprocess.run(["bash", "-c", self.merge], cwd=self.workspace,
                              env={**self.env, "PR": "42", "SHA": self.sha,
                                   "GH_TOKEN": "repo-scoped-app-token"},
                              capture_output=True, text=True)

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]

    def assert_rejected(self) -> None:
        result = self.run_validation()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.root / "outputs").exists())

    def test_successful_gate_dispatches_only_its_run_id(self) -> None:
        result = subprocess.run(["bash", "-c", self.handoff], cwd=self.workspace,
                                env={**self.env, "SHA": self.sha, "PR": "42",
                                     "CURRENT_HEAD": self.sha},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / "dispatch.json").read_text()),
                         {"event_type": "bump-gate-built", "client_payload": {"run_id": "123"}})

    def test_stale_gate_does_not_dispatch(self) -> None:
        result = subprocess.run(["bash", "-c", self.handoff], cwd=self.workspace,
                                env={**self.env, "SHA": self.sha, "PR": "42",
                                     "CURRENT_HEAD": "f" * 40},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "dispatch.json").exists())

    def test_invalid_run_id_is_rejected_before_api_access(self) -> None:
        self.env["RUN_ID"] = "../other"
        self.assert_rejected()
        self.assertFalse((self.root / "calls.jsonl").exists())

    def test_success_hands_exact_head_to_queue_without_persistent_auto_merge(self) -> None:
        result = self.run_validation()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "outputs").read_text(), f"pr=42\nsha={self.sha}\n")
        result = self.run_landing()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(all(call["token"] == "read-only-github-token" for call in calls[:-2]))
        self.assertTrue(all(call["token"] == "repo-scoped-app-token" for call in calls[-2:]))
        enqueue_args = calls[-1]["args"]
        self.assertEqual(enqueue_args[:2], ["api", "graphql"])
        self.assertIn("pr=PR_42", enqueue_args)
        self.assertIn(f"sha={self.sha}", enqueue_args)
        self.assertIn("expectedHeadOid: $sha", " ".join(enqueue_args))
        self.assertFalse(any("pulls/42/merge" in arg for call in calls for arg in call["args"]))
        self.assertFalse(any("--auto" in call["args"] for call in calls))
        jobs_call = next(call for call in calls if any("/jobs?" in arg for arg in call["args"]))
        self.assertIn("--paginate", jobs_call["args"])
        self.assertIn("--slurp", jobs_call["args"])
        self.assertIn("/attempts/2/jobs?", " ".join(jobs_call["args"]))

    def test_confirmed_no_queue_waits_checks_then_merges_once_at_built_sha(self) -> None:
        self.landing["data"]["repository"]["mergeQueue"] = None
        result = self.run_landing()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        self.assertEqual(calls[-2]["args"],
                         ["pr", "checks", "42", "-R", "projectbluefin/utah-packages",
                          "--required", "--watch"])
        self.assertEqual(calls[-1]["args"],
                         ["api", "--method", "PUT", "repos/projectbluefin/utah-packages/pulls/42/merge",
                          "-f", f"sha={self.sha}", "-f", "merge_method=squash"])
        self.assertFalse(any("--auto" in call["args"] for call in calls))

    def test_queue_discovery_error_never_falls_back_to_direct_merge(self) -> None:
        self.env["DISCOVERY_EXIT"] = "1"
        result = self.run_landing()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls()), 1)

    def test_malformed_or_graphql_error_discovery_never_merges(self) -> None:
        for response in ({"errors": [{"message": "forbidden"}]},
                         {"data": {"repository": None}},
                         {"data": {"repository": {"pullRequest": {}}}},
                         {"data": {"repository": {"mergeQueue": {}, "pullRequest": {}}}}):
            with self.subTest(response=response):
                self.landing = response
                result = self.run_landing()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(all(call["args"][:2] == ["api", "graphql"] for call in self.calls()))

    def test_later_branch_head_cannot_reuse_built_verdict(self) -> None:
        self.landing["data"]["repository"]["pullRequest"]["headRefOid"] = "f" * 40
        result = self.run_landing()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls()), 1)

    def test_failed_required_checks_prevent_non_queue_merge(self) -> None:
        self.landing["data"]["repository"]["mergeQueue"] = None
        self.env["CHECKS_EXIT"] = "1"
        result = self.run_landing()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls()[-1]["args"][:2], ["pr", "checks"])

    def test_queue_head_race_failure_never_falls_back_to_merge(self) -> None:
        self.env["ENQUEUE_EXIT"] = "1"
        result = self.run_landing()
        self.assertNotEqual(result.returncode, 0)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call["args"][:2] == ["api", "graphql"] for call in calls))
        self.assertIn(f"sha={self.sha}", calls[-1]["args"])

    def test_queue_waits_for_required_checks_still_in_progress(self) -> None:
        (self.root / "enqueue-pending").write_text("2")
        result = self.run_landing()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        enqueues = [call["args"] for call in self.calls()
                    if "enqueuePullRequest" in " ".join(call["args"])]
        self.assertEqual(len(enqueues), 3)
        self.assertTrue(all(f"sha={self.sha}" in args for args in enqueues))

    def test_queue_wait_for_required_checks_is_bounded(self) -> None:
        (self.root / "enqueue-pending").write_text("1000")
        result = self.run_landing()
        self.assertNotEqual(result.returncode, 0)
        calls = self.calls()
        self.assertEqual(len(calls), 41)
        self.assertTrue(all(call["args"][:2] == ["api", "graphql"] for call in calls))

    def test_both_daily_branches_are_supported(self) -> None:
        self.gate["head_branch"] = self.prs[0]["headRefName"] = "bump/rawhide-imports"
        result = self.run_validation()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_moved_pr_is_not_armed(self) -> None:
        self.prs[0]["headRefOid"] = "f" * 40
        self.assert_rejected()

    def test_duplicate_or_foreign_pr_is_not_armed(self) -> None:
        self.prs.append(dict(self.prs[0]))
        self.assert_rejected()
        self.prs = self.prs[:1]
        self.prs[0]["isCrossRepository"] = True
        self.assert_rejected()

    def test_failed_cancelled_or_wrong_source_gate_is_not_armed(self) -> None:
        for key, value in (("conclusion", "failure"), ("conclusion", "cancelled"),
                           ("event", "pull_request"), ("path", ".github/workflows/other.yml"),
                           ("head_branch", "target-cycle"), ("head_sha", "not-a-sha")):
            with self.subTest(key=key, value=value):
                original = self.gate[key]
                self.gate[key] = value
                self.assert_rejected()
                self.gate[key] = original
        self.gate["head_repository"]["full_name"] = "someone/fork"
        self.assert_rejected()

    def test_missing_skipped_failed_or_wrong_head_handoff_is_not_armed(self) -> None:
        job = self.jobs[1]["jobs"][0]
        for key, value in (("conclusion", "skipped"), ("conclusion", "failure"),
                           ("head_sha", "f" * 40), ("steps", []),
                           ("steps", [{"name": "Ready to land the commit that built",
                                       "conclusion": "skipped"}])):
            with self.subTest(key=key, value=value):
                original = job[key]
                job[key] = value
                self.assert_rejected()
                job[key] = original

    def test_jobs_steps_arriving_late_still_enqueue(self) -> None:
        late = [{"jobs": []}, {"jobs": [{
            "name": "merge", "head_sha": self.sha, "conclusion": "success",
            "steps": [],
        }]}]
        (self.root / "jobs-sequence.json").write_text(json.dumps([late, self.jobs]))
        result = self.run_validation()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.root / "outputs").read_text(), f"pr=42\nsha={self.sha}\n")
        jobs_calls = [call for call in self.calls()
                      if any("/jobs?" in arg for arg in call["args"])]
        self.assertEqual(len(jobs_calls), 2)

    def test_jobs_steps_that_never_arrive_reject_after_a_bounded_wait(self) -> None:
        empty = [{"jobs": []}, {"jobs": [{
            "name": "merge", "head_sha": self.sha, "conclusion": "success",
            "steps": [],
        }]}]
        (self.root / "jobs-sequence.json").write_text(json.dumps([empty]))
        self.assert_rejected()
        jobs_calls = [call for call in self.calls()
                      if any("/jobs?" in arg for arg in call["args"])]
        self.assertEqual(len(jobs_calls), 6)

    def test_changed_branch_tools_are_rejected_without_execution(self) -> None:
        self.put("tools/bump_gate.py", "raise SystemExit('UNTRUSTED TOOL EXECUTED')\n")
        self.refresh_head()
        self.assert_rejected()
        self.assertEqual(self.git(self.workspace, "branch", "--show-current"), "main")
        self.assertNotIn("UNTRUSTED TOOL", (self.workspace / "tools/bump_gate.py").read_text())

    def test_changed_workflow_is_rejected(self) -> None:
        self.put(".github/workflows/bump-upstream-gate.yml", "untrusted workflow\n")
        self.refresh_head()
        self.assert_rejected()

    def test_review_only_lock_change_is_rejected(self) -> None:
        self.put(LOCK, json.dumps({"packages": [{"name": "glib2", "version": "1"},
                                              {"name": "guarded", "version": "2"}]}))
        self.refresh_head()
        self.assert_rejected()

    def test_holds_only_still_enqueues_without_a_build(self) -> None:
        self.git(self.origin, "checkout", "main", "--", "packages/glib2/glib2.spec")
        self.put(HOLDS, '{"holds": {"glib2": {"version": "2", "run": "gate-url"}}}\n')
        self.refresh_head()
        result = self.run_validation()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class BumpWorkflowTests(unittest.TestCase):
    def test_only_the_in_cycle_run_dispatches_the_gate(self) -> None:
        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-sources.yml").read_text())
        job = workflow["jobs"]["bump"]
        self.assertEqual(job["permissions"]["actions"], "write")
        step = next(s for s in job["steps"] if s.get("name") == "Gate the update on its own build")
        self.assertIn("inputs.target-cycle == ''", step["if"])
        self.assertIn("gh workflow run bump-upstream-gate.yml", step["run"])
        self.assertIn("--ref bump/upstream-sources", step["run"])

    def test_the_bump_commits_the_holds_it_retires(self) -> None:
        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-sources.yml").read_text())
        cpr = next(s for s in workflow["jobs"]["bump"]["steps"] if s.get("id") == "cpr")
        paths = cpr["with"]["add-paths"].split()
        self.assertIn(HOLDS, paths)
        # config/fedora-primary-sources.txt changes only when a dispatched
        # --package run relocks a source off the Fedora lookaside. The gate
        # deliberately refuses that diff: moving a source's origin is a
        # human merge, never an automatic one.
        self.assertEqual(disallowed(paths), ["config/fedora-primary-sources.txt"])

    def test_the_carry_over_list_matches_the_add_paths(self) -> None:
        # "Move the bump onto the newest main" stashes only its own paths=(...)
        # list and then resets onto main; create-pull-request commits
        # add-paths. A path in add-paths that the stash does not carry is
        # dropped from the bump on any day main moved during the run.
        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-sources.yml").read_text())
        steps = workflow["jobs"]["bump"]["steps"]
        move = next(s for s in steps if s.get("id") == "move")
        cpr = next(s for s in steps if s.get("id") == "cpr")
        lists = [line.strip() for line in move["run"].splitlines() if line.strip().startswith("paths=(")]
        self.assertEqual(len(lists), 1, lists)
        self.assertTrue(lists[0].endswith(")"), lists[0])
        carried = lists[0][len("paths=("):-1].split()
        self.assertEqual(sorted(carried), sorted(cpr["with"]["add-paths"].split()))

    def test_the_bump_carries_unmerged_holds_before_planning(self) -> None:
        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-sources.yml").read_text())
        steps = workflow["jobs"]["bump"]["steps"]
        self.assertEqual(steps[0]["with"]["fetch-depth"], 0)
        names = [s.get("name", "") for s in steps]
        carry_idx = names.index("Carry unmerged holds from the open bump pull request")
        report_idx = names.index("Report what upstream has released")
        apply_idx = names.index("Rewrite the locks, specs and source manifests")
        drop_idx = names.index("Drop carried holds on a relock branch")
        self.assertLess(carry_idx, report_idx)
        self.assertLess(report_idx, apply_idx)
        self.assertLess(apply_idx, drop_idx)
        carry = steps[carry_idx]
        self.assertEqual(carry["id"], "carry")
        self.assertIn("inputs.target-cycle == ''", carry["if"])
        self.assertIn("tools/bump_gate.py carry-holds", carry["run"])
        self.assertIn("isCrossRepository | not", carry["run"])
        drop = steps[drop_idx]
        self.assertIn("steps.bump.outputs.relock == 'true'", drop["if"])
        self.assertIn("steps.carry.outputs.carried == 'true'", drop["if"])
        self.assertIn("tools/bump_gate.py drop-carried-holds --main HEAD", drop["run"])
        self.assertNotIn("git checkout HEAD -- config/bump-holds.json", drop["run"])


class CarryHoldsTests(unittest.TestCase):
    """Unmerged holds on bump/upstream-sources survive the next daily run (#1509)."""

    locks = {
        "weston": {"name": "weston", "version": "16.0.0"},
        "glib2": {"name": "glib2", "version": "2.86.0"},
        "gtk4": {"name": "gtk4", "version": "4.20.0"},
    }

    def test_carries_new_and_updated_branch_holds(self) -> None:
        base_holds = {"glib2": {"version": "2.86.1", "run": "old"}}
        main_holds = dict(base_holds)
        branch_holds = {
            "glib2": {"version": "2.86.2", "run": "new-glib"},
            "weston": {"version": "16.0.92", "run": "new-weston"},
        }
        merged, carried = merge_holds(base_holds, main_holds, branch_holds, self.locks, self.locks)
        self.assertEqual(carried, ["glib2", "weston"])
        self.assertEqual(merged, branch_holds)

    def test_does_not_resurrect_a_hold_deleted_on_main(self) -> None:
        base_holds = {"glib2": {"version": "2.86.1", "run": "old"}}
        main_holds = {}
        branch_holds = {
            "glib2": {"version": "2.86.1", "run": "old"},
            "weston": {"version": "16.0.92", "run": "new"},
        }
        merged, carried = merge_holds(base_holds, main_holds, branch_holds, self.locks, self.locks)
        self.assertEqual(carried, ["weston"])
        self.assertEqual(merged, {"weston": {"version": "16.0.92", "run": "new"}})

    def test_main_hold_change_wins_over_branch_hold_change(self) -> None:
        base_holds = {"glib2": {"version": "2.86.1", "run": "old"}}
        main_holds = {"glib2": {"version": "2.86.3", "run": "main-new"}}
        branch_holds = {"glib2": {"version": "2.86.2", "run": "branch-new"}}
        merged, carried = merge_holds(base_holds, main_holds, branch_holds, self.locks, self.locks)
        self.assertEqual(carried, [])
        self.assertEqual(merged, main_holds)

    def test_dropping_carried_holds_keeps_retirements_and_main_values(self) -> None:
        main_holds = {
            "glib2": {"version": "2.86.1", "run": "old-glib"},
            "pango": {"version": "1.60.0", "run": "pango"},
        }
        # glib2 was retired by --apply; weston was added by the carry step.
        current_holds = {
            "pango": {"version": "1.60.0", "run": "pango"},
            "weston": {"version": "16.0.92", "run": "weston"},
        }
        cleaned, dropped = bump_gate.without_carried_holds(main_holds, current_holds)
        self.assertEqual(dropped, ["weston"])
        self.assertEqual(cleaned, {"pango": {"version": "1.60.0", "run": "pango"}})

    def test_dropping_a_carried_update_restores_the_main_hold(self) -> None:
        main_holds = {"glib2": {"version": "2.86.1", "run": "old"}}
        current_holds = {"glib2": {"version": "2.86.2", "run": "carried"}}
        cleaned, dropped = bump_gate.without_carried_holds(main_holds, current_holds)
        self.assertEqual(dropped, ["glib2"])
        self.assertEqual(cleaned, main_holds)

    def test_skips_removed_or_moved_packages_on_main(self) -> None:
        branch_holds = {
            "weston": {"version": "16.0.92", "run": "r1"},
            "glib2": {"version": "2.86.1", "run": "r2"},
            "gtk4": {"version": "4.20.1", "run": "r3"},
        }
        main_locks = {
            # weston moved on main (e.g. human fixed and bumped it)
            "weston": {"name": "weston", "version": "16.0.92"},
            # glib2 removed from main
            # gtk4 unchanged on main
            "gtk4": {"name": "gtk4", "version": "4.20.0"},
        }
        merged, carried = merge_holds({}, {}, branch_holds, self.locks, main_locks)
        self.assertEqual(carried, ["gtk4"])
        self.assertEqual(merged, {"gtk4": {"version": "4.20.1", "run": "r3"}})

    def test_skips_a_hold_on_the_version_main_already_ships(self) -> None:
        # A hold names a version to keep out. When main's lock already sits on
        # that version, carrying the hold would only block a version that is
        # live, so it stays off main. That holds both for a package whose lock
        # is unchanged since the merge base and for one added on main since.
        branch_holds = {
            "gtk4": {"version": "4.20.0", "run": "r1"},
            "mesa": {"version": "25.3.0", "run": "r2"},
            "pango": {"version": "1.57.1", "run": "r3"},
        }
        main_locks = dict(self.locks)
        main_locks["mesa"] = {"name": "mesa", "version": "25.3.0"}
        main_locks["pango"] = {"name": "pango", "version": "1.57.0"}
        merged, carried = merge_holds({}, {}, branch_holds, self.locks, main_locks)
        self.assertEqual(carried, ["pango"])
        self.assertEqual(merged, {"pango": {"version": "1.57.1", "run": "r3"}})

    def test_cli_carry_holds_writes_only_when_changed_and_fails_closed_on_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git = lambda *a: subprocess.run(
                ["git", *a], cwd=root, check=True, capture_output=True, text=True
            ).stdout.strip()
            git("init", "-q", "-b", "main")
            git("config", "user.email", "gate@example.invalid")
            git("config", "user.name", "gate")
            (root / "config").mkdir()
            (root / LOCK).write_text(json.dumps({
                "packages": [
                    {"name": "glib2", "version": "2.86.0"},
                    {"name": "weston", "version": "16.0.0"},
                ]
            }))
            (root / HOLDS).write_text(dump_holds({
                "glib2": {"version": "2.86.1", "run": "old-glib"}
            }))
            git("add", "-A")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")

            git("checkout", "-qb", "bump/upstream-sources")
            (root / HOLDS).write_text(dump_holds({
                "glib2": {"version": "2.86.1", "run": "old-glib"},
                "weston": {"version": "16.0.92", "run": "r"},
            }))
            git("add", "-A")
            git("commit", "-qm", "hold weston")
            branch = git("rev-parse", "HEAD")

            git("checkout", "-q", "main")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(bump_gate, "ROOT", root), \
                    redirect_stdout(out), redirect_stderr(err):
                code = bump_gate.main(["carry-holds", "--base", base, "--main", "HEAD", "--branch", branch])
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(out.getvalue().strip(), "weston")
            self.assertEqual(
                parse_holds((root / HOLDS).read_text()),
                {
                    "glib2": {"version": "2.86.1", "run": "old-glib"},
                    "weston": {"version": "16.0.92", "run": "r"},
                },
            )

            # Applying a single-package relock retires glib2's hold. The
            # relock cleanup must drop only the carried weston hold.
            (root / HOLDS).write_text(dump_holds({"weston": {"version": "16.0.92", "run": "r"}}))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(bump_gate, "ROOT", root), \
                    redirect_stdout(out), redirect_stderr(err):
                code = bump_gate.main(["drop-carried-holds", "--main", "HEAD"])
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(out.getvalue().strip(), "weston")
            self.assertEqual(parse_holds((root / HOLDS).read_text()), {})

            # No new holds on base -> no output, file stays as-is
            (root / HOLDS).write_text(dump_holds({}))
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(bump_gate, "ROOT", root), \
                    redirect_stdout(out), redirect_stderr(err):
                code = bump_gate.main(["carry-holds", "--base", base, "--main", "HEAD", "--branch", base])
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual(out.getvalue().strip(), "")
            self.assertEqual(parse_holds((root / HOLDS).read_text()), {})

            # Malformed branch holds file -> fails closed
            git("checkout", "-q", "--", HOLDS)
            git("checkout", "-q", "bump/upstream-sources")
            (root / HOLDS).write_text('{"holds": "bad"}\n')
            git("add", "-A")
            git("commit", "-qm", "corrupt holds")
            bad_branch = git("rev-parse", "HEAD")
            git("checkout", "-q", "main")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(bump_gate, "ROOT", root), \
                    redirect_stdout(out), redirect_stderr(err):
                code = bump_gate.main(["carry-holds", "--base", base, "--main", "HEAD", "--branch", bad_branch])
            self.assertEqual(code, 1)
            self.assertIn("holds", err.getvalue())


@unittest.skipUnless(shutil.which("jq"), "jq is required by the gh stub")
class CarryHoldsBehaviorTests(unittest.TestCase):
    """Run the actual workflow carry step against real Git history and a stubbed gh."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.origin = self.root / "origin"
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "-b", "main")
        self.git(self.origin, "config", "user.email", "gate@example.invalid")
        self.git(self.origin, "config", "user.name", "gate")
        (self.origin / "config").mkdir()
        (self.origin / "tools").mkdir()
        (self.origin / "tools" / "bump_gate.py").write_text((ROOT / "tools" / "bump_gate.py").read_text())
        (self.origin / LOCK).write_text(json.dumps({
            "packages": [
                {"name": "glib2", "version": "2.86.0"},
                {"name": "weston", "version": "16.0.0"},
            ]
        }))
        (self.origin / HOLDS).write_text(dump_holds({"glib2": {"version": "2.86.1", "run": "old"}}))
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-qm", "base")

        # Open bump PR branch records a weston hold while still carrying old glib2 hold.
        self.git(self.origin, "checkout", "-qb", "bump/upstream-sources")
        (self.origin / HOLDS).write_text(dump_holds({
            "glib2": {"version": "2.86.1", "run": "old"},
            "weston": {"version": "16.0.92", "run": "https://example.invalid/run/1"},
        }))
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-qm", "hold weston")
        self.branch_sha = self.git(self.origin, "rev-parse", "HEAD")

        # Meanwhile main deleted the old glib2 hold.
        self.git(self.origin, "checkout", "-q", "main")
        (self.origin / HOLDS).write_text(dump_holds({}))
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-qm", "drop glib2 hold")

        self.workspace = self.root / "workspace"
        subprocess.run(["git", "clone", "-q", "--branch", "main",
                        str(self.origin), str(self.workspace)], check=True)

        self.bin = self.root / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, subprocess, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['pr', 'list']:\n"
            "    data = pathlib.Path(os.environ['PRS_FILE']).read_text()\n"
            "    jq_idx = args.index('--jq') + 1\n"
            "    res = subprocess.run(['jq', '-r', args[jq_idx]], input=data, text=True, check=True)\n"
            "    sys.exit(res.returncode)\n"
            "sys.exit('unexpected gh command: ' + repr(args))\n"
        )
        gh.chmod(0o755)

        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-sources.yml").read_text())
        step = next(s for s in workflow["jobs"]["bump"]["steps"] if s.get("id") == "carry")
        self.script = step["run"]
        self.prs_file = self.root / "prs.json"
        self.outputs = self.root / "outputs"
        self.outputs.write_text("")
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GH_TOKEN": "github-token",
            "REPOSITORY": "projectbluefin/utah-packages",
            "PRS_FILE": str(self.prs_file),
            "GITHUB_OUTPUT": str(self.outputs),
        }

    @staticmethod
    def git(root: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def run_step(self, prs: list[dict]) -> subprocess.CompletedProcess:
        self.prs_file.write_text(json.dumps(prs))
        self.outputs.write_text("")
        return subprocess.run(["bash", "-c", self.script], cwd=self.workspace,
                              env=self.env, capture_output=True, text=True)

    def test_carries_open_pr_hold_without_resurrecting_deleted_main_hold(self) -> None:
        result = self.run_step([{"headRefOid": self.branch_sha, "isCrossRepository": False}])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("carried=true", self.outputs.read_text())
        self.assertEqual(
            parse_holds((self.workspace / HOLDS).read_text()),
            {"weston": {"version": "16.0.92", "run": "https://example.invalid/run/1"}},
        )

    def test_no_open_pr_or_cross_repo_pr_touches_nothing(self) -> None:
        for prs in ([], [{"headRefOid": self.branch_sha, "isCrossRepository": True}]):
            with self.subTest(prs=prs):
                result = self.run_step(prs)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.outputs.read_text(), "")
                self.assertEqual(parse_holds((self.workspace / HOLDS).read_text()), {})


class ParkedRunTests(unittest.TestCase):
    """Bot-triggered pull_request runs wait in action_required, and their
    pending Canary blocks the merge; the gate approves them on its commit."""

    def test_merge_job_approves_parked_runs_before_waiting_for_canary(self):
        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-gate.yml").read_text())
        steps = [step.get("name", "") for step in workflow["jobs"]["merge"]["steps"]]
        release = steps.index("Release pull_request runs parked for approval on this commit")
        wait = steps.index("Wait for the Canary check on this commit")
        self.assertLess(release, wait)
        run = workflow["jobs"]["merge"]["steps"][release]["run"]
        self.assertIn("head_sha=$SHA&status=action_required", run)
        self.assertIn('select(.event == "pull_request")', run)
        self.assertEqual(workflow["jobs"]["merge"]["permissions"]["actions"], "write")

class AddPathsExistTests(unittest.TestCase):
    """create-pull-request runs `git add` on every add-paths entry, and a
    missing path is fatal: the first bump after the holds file was introduced
    died on "pathspec 'config/bump-holds.json' did not match any files"."""

    def test_every_bump_add_path_exists_in_the_repository(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("bump-upstream-sources.yml", "detect-rawhide-updates.yml"):
            workflow = yaml.safe_load((WORKFLOWS / name).read_text())
            for job in workflow["jobs"].values():
                for step in job.get("steps", []):
                    paths = (step.get("with") or {}).get("add-paths", "")
                    for path in paths.split():
                        with self.subTest(workflow=name, path=path):
                            self.assertTrue((root / path).exists(), path)

class TrimReportTests(unittest.TestCase):
    """trim restores a held package to its base version, so the committed
    multimedia-closure report (one locked version per recipe) would go stale.
    trim regenerates and stages it, exactly as the initial-bump workflow does.
    This test exercises trim itself, not the workflow, so the fix stays off
    .github/ and the fork-canary gate stays proofable by push."""

    MANIFEST = '[multimedia_overrides]\npackages = ["glib2"]\n'
    CLOSURE = """\
[transaction]
source = "https://example.invalid/03-packages.sh"
overrides_manifest = "config/bluefin-packages.toml"
overrides_section = "multimedia_overrides"
codecs = []

[policy]
codec_parity = "negativo17-multimedia-rpmfusion-nonfree (target)"

[upstream_spec_sources]
glib2 = "https://github.com/negativo17/glib"

[built]
glib2 = "glib2"
"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)], check=False))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "gate@example.invalid")
        self.git("config", "user.name", "gate")
        # A multimedia requirement answered by the glib2 recipe, locked at the
        # base version.
        (self.tmp / "config").mkdir(parents=True)
        (self.tmp / "config" / "bluefin-packages.toml").write_text(self.MANIFEST)
        (self.tmp / "config" / "multimedia-closure.toml").write_text(self.CLOSURE)
        (self.tmp / "packages" / "glib2").mkdir(parents=True)
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text(
            "Name: glib2\nVersion: 2.86.0\n")
        (self.tmp / ".packit.yaml").write_text(
            "packages:\n  glib2:\n    specfile_path: glib2.spec\n")
        self.write_lock({"glib2": "2.86.0"})
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.tmp, check=True,
                              capture_output=True, text=True).stdout

    def write_lock(self, versions: dict[str, str]) -> None:
        (self.tmp / "config").mkdir(exist_ok=True)
        (self.tmp / "config" / "upstream-sources.json").write_text(json.dumps({
            "schema": 1,
            "packages": [{"name": n, "version": v} for n, v in versions.items()],
        }))

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "bump")
        return self.git("rev-parse", "HEAD").strip()

    def trim(self, head: str, hold: str = "[]", drop: str = "[]") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(bump_gate, "ROOT", self.tmp), \
                redirect_stdout(out), redirect_stderr(err):
            code = bump_gate.main(["trim", "--base", self.base, "--head", head,
                                   "--hold", hold, "--drop", drop,
                                   "--run-url", "https://example.invalid/run/9"])
        return code, out.getvalue(), err.getvalue()

    def test_trim_regenerates_and_stages_the_multimedia_closure_report(self) -> None:
        # Bump glib2 in the head lock and recipe, then hold it on trim.
        self.write_lock({"glib2": "2.86.1"})
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text(
            "Name: glib2\nVersion: 2.86.1\n")
        head = self.commit()
        code, _, err = self.trim(head, '["glib2"]')
        self.assertEqual(code, 0, err)

        report = self.tmp / "reports" / "multimedia-closure.json"
        self.assertTrue(report.is_file(), "trim must regenerate the report")
        # The held package returned to its base version, so the report names
        # the base version, not the bumped one that was staged before trim.
        entry = next(e for e in json.loads(report.read_text())["requirements"]
                     if e["requirement"] == "glib2")
        self.assertEqual(entry["version"], "2.86.0")
        # The report is staged with the trim, so the hold commit carries it.
        staged = self.git("status", "--porcelain", "--",
                          "reports/multimedia-closure.json").strip()
        self.assertEqual(staged, "A  reports/multimedia-closure.json")

    def test_trim_drop_regenerates_and_stages_the_multimedia_closure_report(self) -> None:
        self.write_lock({"glib2": "2.86.1"})
        (self.tmp / "packages" / "glib2" / "glib2.spec").write_text(
            "Name: glib2\nVersion: 2.86.1\n")
        head = self.commit()
        code, _, err = self.trim(head, "[]", '["glib2"]')
        self.assertEqual(code, 0, err)
        report = self.tmp / "reports" / "multimedia-closure.json"
        entry = next(e for e in json.loads(report.read_text())["requirements"]
                     if e["requirement"] == "glib2")
        self.assertEqual(entry["version"], "2.86.0")
        self.assertFalse((self.tmp / HOLDS).exists())
        staged = self.git("status", "--porcelain", "--",
                          "reports/multimedia-closure.json").strip()
        self.assertEqual(staged, "A  reports/multimedia-closure.json")


DROPPED_AT = "2026-11-21T08:29:47Z"


def requeue_inputs(**overrides):
    """One open daily bump the queue dropped for failed checks, behind main."""
    pr = {"number": 1259, "state": "OPEN", "baseRefName": "main",
          "headRefName": "bump/upstream-sources", "headRefOid": SHA,
          "isCrossRepository": False}
    pull = {"headRefOid": SHA, "mergeQueueEntry": None, "timelineItems": {"nodes": [
        {"__typename": "AddedToMergeQueueEvent", "createdAt": "2026-11-21T08:28:58Z"},
        {"__typename": "RemovedFromMergeQueueEvent", "createdAt": DROPPED_AT,
         "reason": "failed_checks"},
    ]}}
    runs = [{"id": 1, "status": "completed", "created_at": "2026-11-21T08:02:00Z"}]
    values = {"branch": "bump/upstream-sources", "prs": [pr], "pull": pull,
              "runs": runs, "behind": 3}
    values.update(overrides)
    return values


class RequeueDecisionTests(unittest.TestCase):
    def decide(self, **overrides):
        return requeue(**requeue_inputs(**overrides))

    def test_a_drift_drop_behind_main_is_gated_again(self) -> None:
        act, reason = self.decide()
        self.assertTrue(act, reason)
        self.assertIn("1259", reason)

    def test_only_the_branches_the_gate_merges(self) -> None:
        self.assertEqual(set(GATED_BRANCHES), {"bump/upstream-sources", "bump/rawhide-imports"})
        self.assertFalse(self.decide(branch="bump/upstream-sources-cycle-52")[0])

    def test_needs_exactly_one_open_same_repository_bump_into_main(self) -> None:
        pr = requeue_inputs()["prs"][0]
        self.assertFalse(self.decide(prs=[])[0])
        self.assertFalse(self.decide(prs=[pr, dict(pr, number=1260)])[0])
        for change in ({"isCrossRepository": True}, {"baseRefName": "next"},
                       {"state": "CLOSED"}, {"headRefName": "bump/rawhide-imports"}):
            with self.subTest(change=change):
                self.assertFalse(self.decide(prs=[dict(pr, **change)])[0])

    def test_a_head_that_moved_between_reads_is_left_alone(self) -> None:
        pull = dict(requeue_inputs()["pull"], headRefOid="f" * 40)
        self.assertFalse(self.decide(pull=pull)[0])

    def test_a_queued_bump_is_left_alone(self) -> None:
        pull = dict(requeue_inputs()["pull"], mergeQueueEntry={"id": "MQE_1"})
        self.assertFalse(self.decide(pull=pull)[0])

    def test_requeued_since_the_drop_is_left_alone(self) -> None:
        pull = requeue_inputs()["pull"]
        nodes = pull["timelineItems"]["nodes"] + [
            {"__typename": "AddedToMergeQueueEvent", "createdAt": "2026-11-21T09:00:00Z"}]
        self.assertFalse(self.decide(pull=dict(pull, timelineItems={"nodes": nodes}))[0])

    def test_never_queued_is_left_alone(self) -> None:
        pull = dict(requeue_inputs()["pull"], timelineItems={"nodes": []})
        self.assertFalse(self.decide(pull=pull)[0])

    def test_only_a_drop_for_failed_checks(self) -> None:
        pull = requeue_inputs()["pull"]
        for reason in ("merge_conflict", "manually_removed", None):
            nodes = [dict(pull["timelineItems"]["nodes"][1], reason=reason)]
            with self.subTest(reason=reason):
                self.assertFalse(self.decide(pull=dict(pull, timelineItems={"nodes": nodes}))[0])

    def test_events_are_read_by_time_not_by_order(self) -> None:
        pull = requeue_inputs()["pull"]
        nodes = list(reversed(pull["timelineItems"]["nodes"]))
        self.assertTrue(self.decide(pull=dict(pull, timelineItems={"nodes": nodes}))[0])

    def test_a_running_gate_is_left_alone(self) -> None:
        for status in ("queued", "in_progress", "waiting", "pending", "requested"):
            runs = [{"id": 2, "status": status, "created_at": "2026-11-21T08:00:00Z"}]
            with self.subTest(status=status):
                self.assertFalse(self.decide(runs=runs)[0])

    def test_one_re_gate_per_drop(self) -> None:
        runs = requeue_inputs()["runs"] + [
            {"id": 3, "status": "completed", "created_at": "2026-11-21T12:08:07Z"}]
        act, reason = self.decide(runs=runs)
        self.assertFalse(act)
        self.assertIn("after the drop", reason)

    def test_unreadable_runs_fail_closed(self) -> None:
        self.assertFalse(self.decide(runs=None)[0])
        self.assertFalse(self.decide(runs=["x"])[0])
        self.assertFalse(self.decide(runs=[{"id": 4, "status": "completed"}])[0])

    def test_up_to_date_with_main_is_left_for_a_person(self) -> None:
        act, reason = self.decide(behind=0)
        self.assertFalse(act)
        self.assertIn("up to date", reason)

    def test_command_line_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            values = requeue_inputs()
            for name in ("prs", "pull", "runs"):
                (root / f"{name}.json").write_text(json.dumps(values[name]))
            argv = ["requeue", "--branch", "bump/upstream-sources", "--prs", str(root / "prs.json"),
                    "--pull", str(root / "pull.json"), "--runs", str(root / "runs.json")]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(bump_gate.main([*argv, "--behind", "3"]), 0)
                self.assertEqual(bump_gate.main([*argv, "--behind", "0"]), 1)
            (root / "runs.json").write_text("not json")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(bump_gate.main([*argv, "--behind", "3"]), 1)


class RequeueWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = (WORKFLOWS / "bump-upstream-requeue.yml").read_text()
        cls.workflow = yaml.safe_load(cls.text)
        cls.job = cls.workflow["jobs"]["requeue"]
        cls.script = cls.job["steps"][1]["run"]

    def test_runs_on_a_schedule_or_by_hand_on_this_organization_main(self) -> None:
        self.assertEqual(set(on(self.workflow)), {"schedule", "workflow_dispatch"})
        self.assertIn("github.repository_owner == 'projectbluefin'", self.job["if"])
        self.assertIn("github.ref == 'refs/heads/main'", self.job["if"])
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])

    def test_covers_exactly_the_branches_the_gate_merges(self) -> None:
        self.assertEqual(self.job["strategy"]["matrix"]["branch"], list(GATED_BRANCHES))
        gate = yaml.safe_load((WORKFLOWS / "bump-upstream-gate.yml").read_text())
        for branch in GATED_BRANCHES:
            self.assertIn(f"refs/heads/{branch}", gate["jobs"]["plan"]["if"])

    def test_least_privilege_and_no_app_token(self) -> None:
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual(self.job["permissions"],
                         {"contents": "write", "pull-requests": "write", "actions": "write"})
        self.assertNotIn("secrets.", self.text)
        self.assertNotIn("create-github-app-token", self.text)

    def test_runs_main_code_only(self) -> None:
        checkout = self.job["steps"][0]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"ref": "main", "persist-credentials": False})

    def test_only_updates_the_branch_and_dispatches_the_gate(self) -> None:
        self.assertIn("tools/bump_gate.py requeue", self.script)
        self.assertIn('/update-branch"', self.script)
        self.assertIn('-f expected_head_sha="$head"', self.script)
        self.assertIn("gh workflow run bump-upstream-gate.yml", self.script)
        for forbidden in ("enqueuePullRequest", "/merge\"", "gh pr merge", "--auto"):
            self.assertNotIn(forbidden, self.script)


class RequeueBehaviorTests(unittest.TestCase):
    """The step's script, run against a stubbed gh."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        # The step writes its JSON into the working directory; keep that out
        # of the checkout, with main's tools beside it as on the runner.
        self.work = self.root / "work"
        self.work.mkdir()
        (self.work / "tools").symlink_to(ROOT / "tools")
        gh = self.bin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "root = pathlib.Path(os.environ['FIXTURES'])\n"
            "args = sys.argv[1:]\n"
            "with (root / 'calls.jsonl').open('a') as f:\n"
            "    f.write(json.dumps(args) + '\\n')\n"
            "if args[:2] == ['pr', 'list']:\n"
            "    print((root / 'prs.json').read_text()); sys.exit(0)\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    print(os.environ['NEW_HEAD']); sys.exit(0)\n"
            "if args[:2] == ['workflow', 'run']:\n"
            "    sys.exit(0)\n"
            "if args[:2] == ['api', 'graphql']:\n"
            "    print((root / 'pull.json').read_text()); sys.exit(0)\n"
            "if any('/update-branch' in a for a in args):\n"
            "    sys.exit(int(os.environ.get('UPDATE_EXIT', '0')))\n"
            "if any('/runs?' in a for a in args):\n"
            "    print((root / 'runs.json').read_text()); sys.exit(0)\n"
            "if any('/compare/' in a for a in args):\n"
            "    print(os.environ['BEHIND']); sys.exit(0)\n"
            "sys.exit('unexpected gh command: ' + repr(args))\n")
        gh.chmod(0o755)
        workflow = yaml.safe_load((WORKFLOWS / "bump-upstream-requeue.yml").read_text())
        self.script = workflow["jobs"]["requeue"]["steps"][1]["run"]
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}",
                    "FIXTURES": str(self.root), "GH_TOKEN": "github-token",
                    "REPOSITORY": "projectbluefin/utah-packages",
                    "BRANCH": "bump/upstream-sources", "QUERY": "query",
                    "BEHIND": "3", "NEW_HEAD": "f" * 40}
        values = requeue_inputs()
        for name in ("prs", "pull", "runs"):
            (self.root / f"{name}.json").write_text(json.dumps(values[name]))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_step(self, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-c", self.script], cwd=self.work,
                              env={**self.env, **env}, capture_output=True, text=True)

    def calls(self) -> list[list[str]]:
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_dropped_bump_gets_main_and_a_new_gate(self) -> None:
        result = self.run_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        update = next(c for c in calls if any("/update-branch" in a for a in c))
        self.assertIn("repos/projectbluefin/utah-packages/pulls/1259/update-branch", update)
        self.assertIn(f"expected_head_sha={SHA}", update)
        self.assertEqual(calls[-1][:3], ["workflow", "run", "bump-upstream-gate.yml"])
        self.assertIn("--ref", calls[-1])
        self.assertIn("bump/upstream-sources", calls[-1])
        self.assertIn("pr=1259", calls[-1])
        self.assertLess(calls.index(update), len(calls) - 1)
        runs = next(c for c in calls if any("/runs?" in a for a in c))
        self.assertIn("branch=bump%2Fupstream-sources", " ".join(runs))

    def test_a_skip_touches_nothing(self) -> None:
        result = self.run_step(BEHIND="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("up to date", result.stdout)
        flat = [" ".join(c) for c in self.calls()]
        self.assertFalse(any("update-branch" in c or c.startswith("workflow run") for c in flat))

    def test_no_open_bump_reads_nothing_else(self) -> None:
        (self.root / "prs.json").write_text("[]")
        result = self.run_step()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_a_refused_update_dispatches_no_gate(self) -> None:
        result = self.run_step(UPDATE_EXIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not merge main", result.stdout)
        self.assertFalse(any(c[:2] == ["workflow", "run"] for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
