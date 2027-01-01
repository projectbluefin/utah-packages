"""The scheduled check of every backup download address (#1604)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from tools.check_backups import HOST_OUTAGE_LIMIT, backups, main
from tools.source_alert import previous_findings

RUN = "https://github.example/run/1"
GOOD = b"\xfd7zXZ\x00 the locked bytes"
SHA512 = hashlib.sha512(GOOD).hexdigest()


def lock(name: str, *fallbacks: str, **fields) -> dict:
    return {"name": name, "url": f"https://up.example/{name}.tar.xz", "sha512": SHA512,
            "fallback_urls": list(fallbacks), **fields}


ONE = lock("one", "https://a.example/one.tar.xz")
TWO = lock("two", "https://a.example/two.tar.xz", "https://b.example/two.tar.xz")
BARE = lock("bare")
GENERATED = {"name": "made", "sha512": SHA512, "generate": {"script": "x"}}


class CheckBackupsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.results = self.root / "out" / "results.json"
        self.requested: list[str] = []

    def run_main(self, locks: list[dict], *arguments: str) -> str:
        config = self.root / "locks.json"
        config.write_text(json.dumps({"packages": locks}))
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.assertEqual(main(["--config", str(config), "--results", str(self.results), *arguments]), 0)
        return printed.getvalue().strip()

    def check(self, locks: list[dict], answers: dict[str, object]) -> dict[str, str]:
        """Check with canned answers; an address without one serves the locked bytes."""
        def urlopen(request, timeout):
            url = request.full_url
            self.requested.append(url)
            answer = answers.get(url, GOOD)
            if isinstance(answer, int):
                raise urllib.error.HTTPError(url, answer, "status", {}, None)
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)

        with patch("tools.source_pipeline.urllib.request.urlopen", side_effect=urlopen), \
                patch("tools.source_pipeline.time.sleep"):
            self.run_main(locks, "check")
        found = json.loads(self.results.read_text())
        addresses = backups({item["name"]: item for item in locks})
        return {addresses[key]["url"]: item["result"] for key, item in found.items()}

    def report(self, locks: list[dict], previous: str | None = None) -> tuple[str, str]:
        arguments = ["report", "--run-url", RUN, "--output", str(self.root / "body.md")]
        if previous is not None:
            (self.root / "previous.md").write_text(previous)
            arguments += ["--previous", str(self.root / "previous.md")]
        action = self.run_main(locks, *arguments)
        return action, (self.root / "body.md").read_text()

    def dead_one(self) -> str:
        """The issue body after a run that found the backup of ``one`` dead."""
        self.check([ONE, TWO], {ONE["fallback_urls"][0]: 404})
        action, body = self.report([ONE, TWO])
        self.assertEqual(action, "open")
        return body

    def test_checks_every_backup_and_never_the_main_address(self) -> None:
        self.check([ONE, TWO, BARE, GENERATED], {})
        self.assertEqual(self.requested, [*ONE["fallback_urls"], *TWO["fallback_urls"]])

    def test_tells_a_dead_backup_from_an_outage(self) -> None:
        cases = {
            "good": (GOOD, "accepted"),
            "other-bytes": (GOOD + b"!", "rejected"),
            "other-type": (b"<html>", "unavailable"),
            "missing": (404, "rejected"),
            "gone": (410, "rejected"),
            "refused": (403, "unavailable"),
            "throttled": (429, "unavailable"),
            "broken": (503, "unavailable"),
            "timeout": (TimeoutError("timed out"), "unavailable"),
            "odd-reply": (OSError("odd"), "unavailable"),
        }
        locks = [lock(name, f"https://{name}.example/a.tar.xz") for name in cases]
        found = self.check(locks, {f"https://{name}.example/a.tar.xz": answer for name, (answer, _) in cases.items()})
        self.assertEqual(found, {f"https://{name}.example/a.tar.xz": result for name, (_, result) in cases.items()})

    def test_pages_are_reported_by_address_without_hiding_a_missing_file(self) -> None:
        pages = [f"https://a.example/{n}.tar.xz" for n in range(HOST_OUTAGE_LIMIT)]
        missing = "https://a.example/gone.tar.xz"
        locks = [lock(f"p{n}", url) for n, url in enumerate([*pages, missing])]
        answers = dict.fromkeys(pages, b"<html>Are you a robot?</html>")
        answers[pages[-1]] = b"<html>File not found</html>"
        answers[missing] = 410
        found = self.check(locks, answers)
        self.assertEqual(self.requested, [*pages, missing])
        self.assertEqual(found[missing], "rejected")
        self.assertTrue(all(found[url] == "unavailable" for url in pages))
        action, body = self.report(locks)
        self.assertEqual(action, "open")
        self.assertIn("Dead backup addresses: 1", body)
        _, marker, unexpected = body.partition("## Unexpected responses")
        self.assertTrue(marker)
        for url in pages:
            self.assertIn(url, unexpected)
        self.assertNotIn(missing, unexpected)

    def test_html_only_opens_an_issue_until_the_address_is_verified(self) -> None:
        url = ONE["fallback_urls"][0]
        self.check([ONE], {url: b"<html>File not found</html>"})
        action, body = self.report([ONE])
        self.assertEqual(action, "open")
        self.assertIn("Dead backup addresses: 0", body)
        self.assertIn(url, body.partition("## Unexpected responses")[2])
        self.assertEqual(self.report([ONE], body)[0], "update")

        self.check([ONE], {url: 503})
        action, after = self.report([ONE], body)
        self.assertEqual(action, "update")
        self.assertIn("found by an earlier run", after.partition("## Unexpected responses")[2])

        self.check([ONE], {})
        self.assertEqual(self.report([ONE], after)[0], "close")

    def test_leaves_a_host_alone_after_repeated_outages(self) -> None:
        down = [f"https://down.example/{n}.tar.xz" for n in range(HOST_OUTAGE_LIMIT + 2)]
        locks = [lock(f"p{n}", url) for n, url in enumerate(down)] + [ONE]
        found = self.check(locks, {url: 403 for url in down})
        self.assertEqual(self.requested, [*down[:HOST_OUTAGE_LIMIT], *ONE["fallback_urls"]])
        self.assertEqual({found[url] for url in down}, {"unavailable"})

    def test_opens_an_issue_that_counts_and_names_packages_without_a_working_backup(self) -> None:
        self.check([ONE, TWO, BARE, GENERATED], {ONE["fallback_urls"][0]: 404, TWO["fallback_urls"][0]: 404})
        action, body = self.report([ONE, TWO, BARE, GENERATED])
        self.assertEqual(action, "open")
        for text in (RUN, "3 of 3 addresses checked", "Dead backup addresses: 2", "every backup is dead: 1",
                     "never had a backup: 1", ONE["fallback_urls"][0], "HTTP Error 404"):
            self.assertIn(text, body)
        no_backup, _, partly = body.partition("## One backup is dead")
        self.assertIn("**one**", no_backup)
        self.assertIn("**two**", partly)
        self.assertNotIn(TWO["fallback_urls"][1], body)
        self.assertNotIn("made", body)

    def test_opens_nothing_for_an_outage_or_a_package_that_never_had_a_backup(self) -> None:
        self.check([ONE, BARE], {ONE["fallback_urls"][0]: 503})
        self.assertEqual(self.report([ONE, BARE])[0], "none")

    def test_closes_only_when_every_address_works(self) -> None:
        body = self.dead_one()
        self.check([ONE, TWO], {})
        self.assertEqual(self.report([ONE, TWO], body)[0], "close")

    def test_an_outage_keeps_a_dead_address_listed(self) -> None:
        body = self.dead_one()
        self.check([ONE, TWO], {ONE["fallback_urls"][0]: 503})
        action, after = self.report([ONE, TWO], body)
        self.assertEqual(action, "update")
        self.assertIn("found by an earlier run", after)
        self.assertEqual(previous_findings(after), previous_findings(body))

    def test_an_outage_elsewhere_keeps_the_issue_open(self) -> None:
        body = self.dead_one()
        self.check([ONE, TWO], {TWO["fallback_urls"][0]: 503})
        action, after = self.report([ONE, TWO], body)
        self.assertEqual(action, "comment")
        self.assertEqual(self.report([ONE, TWO], after)[0], "update")

    def test_a_stopped_run_neither_closes_the_issue_nor_drops_an_entry(self) -> None:
        body = self.dead_one()
        self.check([TWO], {})
        action, after = self.report([ONE, TWO], body)
        self.assertEqual(action, "none")
        self.assertIn("stopped early", after)
        self.assertEqual(previous_findings(after), previous_findings(body))

    def test_a_replaced_address_leaves_the_list(self) -> None:
        body = self.dead_one()
        fixed = lock("one", "https://c.example/one.tar.xz")
        self.check([fixed, TWO], {})
        self.assertEqual(self.report([fixed, TWO], body)[0], "close")

    def test_a_host_wide_loss_still_fits_in_an_issue(self) -> None:
        locks = [lock(f"package-{n}", f"https://a.example/{'x' * 280}/{n}.tar.xz") for n in range(600)]
        self.check(locks, {item["fallback_urls"][0]: 404 for item in locks})
        _, body = self.report(locks)
        self.assertLess(len(body), 65_536)
        self.assertIn("**package-599**", body)
        self.assertEqual(len(previous_findings(body)["rejected"]), 600)


if __name__ == "__main__":
    unittest.main()
