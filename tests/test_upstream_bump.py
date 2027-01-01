#!/usr/bin/env python3

import contextlib
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from tools.bump_gate import load_review_only
from tools.upstream_bump import (
    GnomeStable,
    anitya_versions,
    apply,
    checkout_release,
    cycle_final,
    gbm_tags,
    load_gnome_stable,
    newest_gbm_tag,
    release_cycle,
    gnome_module,
    is_gnome_prerelease,
    is_numbered_prerelease,
    is_prerelease,
    major,
    newest_stable,
    plan,
    planned_entry,
    rewrite_spec,
    rewrite_sources,
    rpm_version,
    tarball_version,
    version_key,
    forge_feed,
    forge_label,
    forge_planned_entry,
    forge_proposal,
    forge_versions,
    newer,
    strip_tag_prefix,
    swap_version,
    candidates,
    check_bumpable,
    held,
    version_bound,
    swap_mirror_version,
)

ROOT = Path(__file__).resolve().parent.parent

# The real gnome-shell index, trimmed: alpha, beta and rc all precede 51.0.
GNOME_SHELL_CACHE = [4, {}, {"gnome-shell": ["50.5", "51.alpha", "51.beta", "51.rc", "51.0"]}, {}]


class VersionSpellingTests(unittest.TestCase):
    """RPM and the tarball spell a prerelease differently; both come from one string."""

    def test_recognises_every_prerelease_spelling_gnome_uses(self) -> None:
        for version in ("51.beta", "51~rc", "51.alpha", "1.10.beta.1", "3.12~beta"):
            self.assertTrue(is_prerelease(version), version)

    def test_recognises_a_dev_tag_as_a_prerelease(self) -> None:
        # ModemManager has no GitLab releases, so its tags are the feed and
        # 1.25.95-dev (a 1.26 prerelease) was proposed as an update.
        for version in ("1.25.95-dev", "1.0.dev", "2.0~dev1"):
            self.assertTrue(is_prerelease(version), version)
        self.assertFalse(is_prerelease("1.0-devel"))

    def test_a_final_release_is_not_a_prerelease(self) -> None:
        for version in ("51.0", "4.23.3", "1.58.2", "49.0"):
            self.assertFalse(is_prerelease(version), version)

    def test_does_not_mistake_a_digit_run_for_a_prerelease(self) -> None:
        # "rc" inside a word is not a prerelease marker; the separator matters.
        self.assertFalse(is_prerelease("1.2.3"))
        self.assertFalse(is_prerelease("51.0"))

    def test_rpm_sorts_a_prerelease_below_its_final_with_a_tilde(self) -> None:
        self.assertEqual(rpm_version("51.beta"), "51~beta")
        self.assertEqual(rpm_version("51.alpha"), "51~alpha")
        self.assertEqual(rpm_version("1.10.beta.1"), "1.10~beta.1")

    def test_a_final_release_needs_no_tilde(self) -> None:
        self.assertEqual(rpm_version("51.0"), "51.0")

    def test_the_tarball_spells_a_prerelease_with_a_dot(self) -> None:
        self.assertEqual(tarball_version("51~beta"), "51.beta")
        self.assertEqual(tarball_version("51.0"), "51.0")

    def test_the_two_spellings_round_trip(self) -> None:
        for version in ("51.beta", "51.0", "1.10.beta.1"):
            self.assertEqual(tarball_version(rpm_version(version)), version)

    def test_a_library_micro_of_90_or_more_is_a_gnome_prerelease(self) -> None:
        # at-spi2-core 2.61.90 and gjs 1.89.90 are the betas of 2.62.0 and
        # 1.90.0; gvfs 1.61.91 is an rc. None carries a marker.
        for version in ("2.61.90", "1.89.90", "1.61.91", "1.89.92"):
            self.assertTrue(is_gnome_prerelease(version), version)
            self.assertFalse(is_prerelease(version), version)

    def test_a_gnome_prerelease_still_covers_the_marker_spellings(self) -> None:
        for version in ("51.beta", "51~rc", "1.10.beta.1"):
            self.assertTrue(is_gnome_prerelease(version), version)

    def test_a_library_stable_is_not_a_gnome_prerelease(self) -> None:
        # 1.90.0 is the stable after the 1.89.9x betas; the minor is not the
        # marker. The app scheme never uses a numeric beta.
        for version in ("2.62.0", "2.62.1", "1.90.0", "1.58.2", "4.23.3", "51.0.1", "51.0"):
            self.assertFalse(is_gnome_prerelease(version), version)

    def test_an_opted_in_numbered_prerelease_micro_is_a_prerelease(self) -> None:
        # Weston 16.0.92 is an rc with no marker; finals sit below the floor.
        self.assertTrue(is_numbered_prerelease("16.0.92", 90))
        self.assertTrue(is_numbered_prerelease("16.0.90", 90))
        self.assertFalse(is_numbered_prerelease("16.0.89", 90))
        self.assertFalse(is_numbered_prerelease("16.0.2", 90))
        self.assertTrue(is_numbered_prerelease("16.0.92-rc1", 90))

    def test_a_numeric_gnome_prerelease_round_trips_unchanged(self) -> None:
        for version in ("2.61.90", "1.89.90", "1.61.91"):
            self.assertEqual(rpm_version(version), version)
            self.assertEqual(tarball_version(rpm_version(version)), version)
            self.assertEqual(release_cycle(version), ".".join(version.split(".")[:2]))

    def test_major_is_the_leading_component(self) -> None:
        self.assertEqual(major("51.0"), "51")
        self.assertEqual(major("1.10.beta.1"), "1")

    def test_a_library_scheme_release_is_filed_under_major_minor(self) -> None:
        self.assertEqual(release_cycle("4.23.4"), "4.23")
        self.assertEqual(release_cycle("1.10.0"), "1.10")
        self.assertEqual(release_cycle("51.0"), "51")

    def test_an_app_scheme_point_release_stays_in_its_gnome_cycle(self) -> None:
        # nautilus 51.0.1 is a point release of GNOME 51, not a new cycle;
        # without this the tool would file it under 51.0/ and flag it review.
        self.assertEqual(release_cycle("51.0.1"), "51")
        self.assertEqual(release_cycle("1.90.0"), "1.90")


class ReleaseSelectionTests(unittest.TestCase):
    def test_picks_the_final_over_every_prerelease_of_the_same_cycle(self) -> None:
        self.assertEqual(newest_stable(["51.alpha", "51.beta", "51.rc", "51.0"]), "51.0")

    def test_orders_numerically_not_lexically(self) -> None:
        # "9" > "10" as strings; the whole point of the key.
        self.assertEqual(newest_stable(["1.9.0", "1.10.0"]), "1.10.0")
        self.assertEqual(newest_stable(["49.0", "50.5", "51.0"]), "51.0")

    def test_returns_none_when_a_module_has_only_prereleases(self) -> None:
        self.assertIsNone(newest_stable(["51.alpha", "51.beta"]))

    def test_a_malformed_component_does_not_raise(self) -> None:
        self.assertEqual(version_key("51.x")[1], -1)


class ReleaseCycleTests(unittest.TestCase):
    """GNOME uses two numbering schemes; the cycle sits in a different place."""

    def test_the_app_scheme_puts_the_cycle_in_the_leading_number(self) -> None:
        for version in ("51.beta", "51.0", "51.alpha", "49.0"):
            self.assertEqual(release_cycle(version), version.split(".")[0])

    def test_the_library_scheme_puts_the_cycle_in_major_minor(self) -> None:
        self.assertEqual(release_cycle("1.58.2"), "1.58")
        self.assertEqual(release_cycle("4.23.3"), "4.23")
        self.assertEqual(release_cycle("1.61.91"), "1.61")

    def test_a_library_prerelease_keeps_its_numeric_prefix(self) -> None:
        self.assertEqual(release_cycle("1.10.beta.1"), "1.10")


class CycleScopeTests(unittest.TestCase):
    """A cross-cycle jump is never applied; the number cannot decide it."""

    PANGO = ["1.56.4", "1.57.0", "1.57.1", "1.58.0", "1.58.2", "1.90.0"]

    def test_stays_inside_the_cycle_the_lock_names(self) -> None:
        self.assertEqual(cycle_final(self.PANGO, "1.58"), "1.58.2")

    def test_does_not_treat_a_development_series_as_an_in_cycle_successor(self) -> None:
        # The regression this guards: an earlier draft read pango's cycle as
        # "1", so 1.90.0 -- the development series toward 2.0 -- looked like the
        # newest release in the same cycle as the stable 1.58.2, and the tool
        # proposed 1.58.2 -> 1.90.0. Neither "highest" nor "even minor" rejects
        # it: 90 is even and it sorts above everything.
        self.assertNotEqual(cycle_final(self.PANGO, release_cycle("1.58.2")), "1.90.0")

    def test_finds_the_release_that_ends_a_prerelease_cycle(self) -> None:
        self.assertEqual(cycle_final(["51.alpha", "51.beta", "51.rc", "51.0"], "51"), "51.0")

    def test_a_cycle_with_nothing_released_yet_yields_none(self) -> None:
        self.assertIsNone(cycle_final(["51.alpha", "51.beta"], "51"))

    def test_ignores_releases_from_other_cycles(self) -> None:
        self.assertIsNone(cycle_final(["50.5", "52.0"], "51"))


class ModuleDetectionTests(unittest.TestCase):
    def test_reads_the_module_out_of_a_gnome_source_url(self) -> None:
        entry = {"url": "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.beta.tar.xz"}
        self.assertEqual(gnome_module(entry), "gnome-shell")

    def test_ignores_a_lock_hosted_anywhere_else(self) -> None:
        for url in (
            "https://src.fedoraproject.org/repo/pkgs/rpms/nautilus/nautilus-51.tar.xz",
            "https://github.com/tailscale/tailscale/archive/v1.98.8.tar.gz",
        ):
            self.assertIsNone(gnome_module({"url": url}))

    def test_an_entry_with_no_url_is_not_a_gnome_module(self) -> None:
        self.assertIsNone(gnome_module({}))


class FallbackFeedTests(unittest.TestCase):
    """A lock whose primary moved to the lookaside still tracks its mirror's feed.

    GitHub archive tarballs can be regenerated upstream (srt 1.5.7 was), so
    the stable primary is the Fedora lookaside URL and the forge archive
    stays only as an availability fallback. The bumper must keep watching
    the feed the fallback names, but must never auto-apply from it: the new
    bytes are not in the lookaside until Fedora uploads them, so apply()
    would 404 fetching the digest or write a half-substituted lock.
    """

    SRT = {
        "name": "srt",
        "version": "1.5.7",
        "url": "https://src.fedoraproject.org/repo/pkgs/rpms/srt/srt-1.5.7.tar.gz/"
        "sha512/" + "8" * 128 + "/srt-1.5.7.tar.gz",
        "filename": "srt-1.5.7.tar.gz",
        "sha512": "8" * 128,
        "fallback_urls": [
            "https://github.com/Haivision/srt/archive/v1.5.7/srt-1.5.7.tar.gz"
        ],
    }

    def test_finds_the_forge_feed_named_by_a_fallback_mirror(self) -> None:
        self.assertEqual(
            forge_feed(self.SRT),
            {"forge": "github", "endpoint": "tags", "owner": "Haivision", "repo": "srt"},
        )

    def test_the_primary_feed_wins_over_a_fallback(self) -> None:
        entry = {
            "url": "https://github.com/a/b/archive/v1.tar.gz",
            "fallback_urls": ["https://github.com/c/d/archive/v2.tar.gz"],
        }
        feed = forge_feed(entry)
        assert feed is not None
        self.assertEqual(feed["repo"], "b")

    def test_no_feed_when_no_locked_url_is_forge_shaped(self) -> None:
        entry = {k: v for k, v in self.SRT.items() if k != "fallback_urls"}
        self.assertIsNone(forge_feed(entry))

    def test_finds_the_forge_feed_named_by_an_explicit_feed(self) -> None:
        entry = {k: v for k, v in self.SRT.items() if k != "fallback_urls"}
        entry["feed"] = "https://github.com/Haivision/srt/archive/v1.5.7/srt-1.5.7.tar.gz"
        found = candidates({"srt": entry}, only=None)
        self.assertEqual(len(found), 1)
        self.assertEqual(
            found[0][2],
            {"forge": "github", "endpoint": "tags", "owner": "Haivision", "repo": "srt"},
        )

    def test_a_proposal_from_an_explicit_feed_is_review_only(self) -> None:
        # The primary still points at the lookaside, so the new bytes are not
        # where the lock points: a full run reports it for a human and never
        # applies it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            entry = {k: v for k, v in self.SRT.items() if k != "fallback_urls"}
            entry["feed"] = "https://github.com/Haivision/srt/archive/v1.5.7/srt-1.5.7.tar.gz"
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps({"packages": [entry]}, indent=2) + "\n"
            )
            opener = fake_opener(
                {
                    "https://api.github.com/repos/Haivision/srt/releases?per_page=100": b"[]",
                    "https://api.github.com/repos/Haivision/srt/tags?per_page=100": json.dumps(
                        [{"name": "v1.5.7"}, {"name": "v1.5.8"}]
                    ).encode()
                }
            )
            proposals = plan(root, only=None, opener=opener)
            singled = plan(root, only="srt", opener=opener)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(proposals[0]["latest"], "1.5.8")
        self.assertIn("explicit feed", proposals[0]["reason"])
        # Naming the package is the human decision that may move the primary.
        self.assertEqual(singled[0]["kind"], "relock")
        self.assertEqual(singled[0]["latest"], "1.5.8")

    def test_a_same_major_release_is_review_only_while_the_primary_is_lookaside(self) -> None:
        opener = fake_opener(
            {
                "https://api.github.com/repos/Haivision/srt/releases?per_page=100": b"[]",
                "https://api.github.com/repos/Haivision/srt/tags?per_page=100": json.dumps(
                    [{"name": "v1.5.7"}, {"name": "v1.5.8"}]
                ).encode()
            }
        )
        proposals = plan(ROOT, only="srt", opener=opener)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(proposals[0]["latest"], "1.5.8")
        self.assertIn("reason", proposals[0])


class EntryRewriteTests(unittest.TestCase):
    """Every URL is rebuilt from the release, so no field keeps the old tarball."""

    def setUp(self) -> None:
        self.entry = {
            "name": "gnome-shell",
            "version": "51.beta",
            "url": "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.beta.tar.xz",
            "filename": "gnome-shell-51.beta.tar.xz",
            "sha512": "old" * 42 + "aa",
            "sha256_url": "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.beta.sha256sum",
            "stage": 10,
            "fallback_urls": [
                "https://src.fedoraproject.org/repo/pkgs/rpms/gnome-shell/"
                "gnome-shell-51.beta.tar.xz/sha512/" + "old" * 42 + "aa/gnome-shell-51.beta.tar.xz"
            ],
        }

    def test_rewrites_every_field_that_names_the_release(self) -> None:
        new = planned_entry(self.entry, "51.0", "f" * 128)
        self.assertEqual(new["version"], "51.0")
        self.assertEqual(new["filename"], "gnome-shell-51.0.tar.xz")
        self.assertEqual(
            new["url"], "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.0.tar.xz"
        )
        self.assertEqual(
            new["sha256_url"],
            "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.0.sha256sum",
        )
        self.assertEqual(new["sha512"], "f" * 128)

    def test_a_library_scheme_bump_files_under_major_minor(self) -> None:
        entry = dict(
            self.entry,
            name="gtk4",
            version="4.23.3",
            url="https://download.gnome.org/sources/gtk/4.23/gtk-4.23.3.tar.xz",
            filename="gtk-4.23.3.tar.xz",
        )
        new = planned_entry(entry, "4.23.4", "f" * 128)
        self.assertEqual(
            new["url"], "https://download.gnome.org/sources/gtk/4.23/gtk-4.23.4.tar.xz"
        )
        self.assertEqual(new["filename"], "gtk-4.23.4.tar.xz")

    def test_no_field_keeps_the_superseded_version_or_digest(self) -> None:
        new = planned_entry(self.entry, "51.0", "f" * 128)
        rendered = json.dumps(new)
        self.assertNotIn("51.beta", rendered)
        self.assertNotIn("old" * 42, rendered)

    def test_moves_a_gentoo_mirror_to_the_directory_of_the_new_file_name(self) -> None:
        base = "https://distfiles.gentoo.org/distfiles"
        self.assertEqual(
            swap_mirror_version(f"{base}/aa/libmbim-1.32.0.tar.bz2", "1.32.0", "1.34.0"),
            f"{base}/b4/libmbim-1.34.0.tar.bz2",
        )
        self.assertEqual(
            swap_mirror_version("https://mirror.example/3e/a-1.0.tar.xz", "1.0", "1.1"),
            "https://mirror.example/3e/a-1.1.tar.xz",
        )

    def test_drops_the_unverified_lookaside_fallback(self) -> None:
        new = planned_entry(self.entry, "51.0", "f" * 128)
        self.assertEqual(new["fallback_urls"], [])

    def test_retains_unchanged_lookaside_and_updates_other_mirrors(self) -> None:
        entry = dict(self.entry, fallback_urls=[
            *self.entry["fallback_urls"], "https://mirror.example/gnome-shell-51.beta.tar.xz"
        ])
        same = planned_entry(entry, entry["version"], entry["sha512"])
        self.assertEqual(same["fallback_urls"], entry["fallback_urls"])
        changed = planned_entry(entry, "51.0", "f" * 128)
        self.assertEqual(changed["fallback_urls"], ["https://mirror.example/gnome-shell-51.0.tar.xz"])
        repinned = planned_entry(entry, entry["version"], "f" * 128)
        self.assertEqual(repinned["fallback_urls"], [entry["fallback_urls"][1]])

    def test_keeps_the_fields_a_bump_must_not_touch(self) -> None:
        new = planned_entry(self.entry, "51.0", "f" * 128)
        self.assertEqual(new["stage"], 10)
        self.assertEqual(new["name"], "gnome-shell")

    def test_does_not_invent_optional_fields_the_entry_lacks(self) -> None:
        bare = {k: v for k, v in self.entry.items() if k not in ("sha256_url", "fallback_urls")}
        new = planned_entry(bare, "51.0", "f" * 128)
        self.assertNotIn("sha256_url", new)
        self.assertNotIn("fallback_urls", new)


class SpecRewriteTests(unittest.TestCase):
    def test_writes_the_rpm_spelling_not_the_tarball_spelling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "gnome-shell.spec"
            spec.write_text("Name:           gnome-shell\nVersion:        51~beta\nRelease:  1\n")
            self.assertTrue(rewrite_spec(spec, "51.0"))
            self.assertIn("Version:        51.0", spec.read_text())

    def test_leaves_the_rest_of_the_spec_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "x.spec"
            body = "Name:  x\nVersion:        51~beta\n%description\nVersion: not a field\n"
            spec.write_text(body)
            rewrite_spec(spec, "51.0")
            # Only the real Version: field moves; the prose line is untouched.
            self.assertIn("Version: not a field", spec.read_text())

    def test_reports_no_change_when_already_at_the_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "x.spec"
            spec.write_text("Version:        51.0\n")
            self.assertFalse(rewrite_spec(spec, "51.0"))

    def test_refuses_a_spec_with_no_version_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "x.spec"
            spec.write_text("Name: x\n")
            with self.assertRaises(ValueError):
                rewrite_spec(spec, "51.0")


class ManualChangelogTests(unittest.TestCase):
    def test_prepends_dated_entry_with_reset_release_and_preserves_history(self):
        history = (
            "\n* Fri Oct 02 2026 Original Packager <packager@example.org> - 1.0-13\n"
            "- Previous release\n"
        )
        for release, evr in (
            ("13%{?dist}", "1.1~beta-1"),
            ("3.2%{?dist} # comment", "1.1~beta-1"),
            ("0.bootstrap%{?dist}", "1.1~beta-1.bootstrap"),
            ("3%{dist}", "1.1~beta-1"),
            ("%autorelease", "1.1~beta"),
            ("%{baserelease}%{?dist}", "1.1~beta"),
            ("2%{?pre_tag}%{?dist}", "1.1~beta"),
        ):
            with self.subTest(release=release), tempfile.TemporaryDirectory() as tmp:
                spec = Path(tmp) / "test.spec"
                spec.write_text(f"Version: 1.0\nRelease: {release}\n%changelog\n{history}")
                with patch("tools.upstream_bump.formatdate",
                           return_value="Sun, 25 Oct 2026 00:00:00 -0000"):
                    self.assertTrue(rewrite_spec(spec, "1.1.beta"))
                self.assertEqual(
                    spec.read_text().split("%changelog\n", 1)[1],
                    "* Sun Oct 25 2026 github-actions[bot] "
                    "<41898282+github-actions[bot]@users.noreply.github.com> - "
                    f"{evr}\n- Update to 1.1~beta\n\n{history}",
                )
                bumped = spec.read_text()
                self.assertFalse(rewrite_spec(spec, "1.1.beta"))
                self.assertEqual(spec.read_text(), bumped)
                rewrite_spec(spec, "1.2")
                self.assertTrue(spec.read_text().endswith(bumped.split("%changelog\n", 1)[1]))

    def test_prefixes_main_package_epoch(self):
        for preamble, evr in (
            ("Epoch: 1\n", "1:1.1-1"),
            ("Epoch:\t\t2 # bumped\n", "2:1.1-1"),
            ("Epoch: %{base_epoch}\n", "1.1-1"),
            ("%package sub\nEpoch: 3\n", "1.1-1"),
        ):
            with self.subTest(preamble=preamble), tempfile.TemporaryDirectory() as tmp:
                spec = Path(tmp) / "test.spec"
                spec.write_text(
                    f"Version: 1.0\n{preamble}Release: 5%{{?dist}}\n%changelog\n"
                    "* Fri Oct 02 2026 Packager <packager@example.org> - 1:1.0-5\n"
                    "- Previous release\n"
                )
                rewrite_spec(spec, "1.1")
                self.assertIn(f"> - {evr}\n- Update to 1.1\n\n* Fri", spec.read_text())

    def test_keeps_autochangelog_and_ignores_commented_macro(self):
        for body, manual in (
            ("%autochangelog\n", False),
            ("  %autochangelog\n", False),
            ("# %autochangelog is not enabled\n", True),
        ):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
                spec = Path(tmp) / "test.spec"
                spec.write_text("Version: 1.0\nRelease: 3%{?dist}\n%changelog\n" + body)
                rewrite_spec(spec, "1.1")
                result = spec.read_text().split("%changelog\n", 1)[1]
                if manual:
                    self.assertIn("- Update to 1.1\n", result)
                    self.assertTrue(result.endswith(body))
                else:
                    self.assertEqual(result, body)

    def test_populates_empty_manual_section_with_or_without_final_newline(self):
        for ending in ("\n", "", "  \n"):
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as tmp:
                spec = Path(tmp) / "test.spec"
                spec.write_text("Version: 1.0\nRelease: 3\n%changelog" + ending)
                rewrite_spec(spec, "1.1")
                self.assertRegex(spec.read_text(), r"%changelog *\n\* ")
                self.assertIn(" - 1.1-1\n- Update to 1.1\n", spec.read_text())


class SourcesManifestTests(unittest.TestCase):
    def test_writes_the_format_fedora_dist_git_uses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "sources"
            rewrite_sources(manifest, "gnome-shell-51.0.tar.xz", "f" * 128)
            self.assertEqual(
                manifest.read_text(), f"SHA512 (gnome-shell-51.0.tar.xz) = {'f' * 128}\n"
            )


class BundledSourcesTests(unittest.TestCase):
    """A bump moves the primary pin and keeps every bundled lookaside file.

    PR #323 rewrote ppp's manifest to the tarball alone, dropping
    ppp-watch.tar.xz; adw-gtk3-theme lost its README and LICENSE copies, and
    both died in `rpmbuild -bs` before the gate could build anything.
    """

    DIGEST = "a" * 128

    def test_keeps_bundled_entries_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "sources"
            manifest.write_text(
                f"SHA512 (ppp-2.5.3.tar.gz) = {'0' * 128}\n"
                f"SHA512 (ppp-watch.tar.xz) = {'1' * 128}\n"
            )
            rewrite_sources(manifest, "ppp-2.5.4.tar.gz", self.DIGEST, previous="ppp-2.5.3.tar.gz")
            self.assertEqual(
                manifest.read_text(),
                f"SHA512 (ppp-2.5.4.tar.gz) = {self.DIGEST}\n"
                f"SHA512 (ppp-watch.tar.xz) = {'1' * 128}\n",
            )

    def test_a_manifest_naming_the_new_file_is_not_duplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "sources"
            manifest.write_text(f"SHA512 (x-1.1.tar.gz) = {'0' * 128}\n")
            rewrite_sources(manifest, "x-1.1.tar.gz", self.DIGEST, previous="x-1.0.tar.gz")
            self.assertEqual(manifest.read_text(), f"SHA512 (x-1.1.tar.gz) = {self.DIGEST}\n")

    def test_version_bound_names(self) -> None:
        self.assertTrue(version_bound("gum-2.0.0-vendor.tar.bz2", "2.0.0"))
        self.assertTrue(version_bound("fish-4.6.0.tar.xz.asc", "4.6.0"))
        self.assertFalse(version_bound("rust-pcre2-0.2.9-utf32.tar.gz", "4.6.0"))
        self.assertFalse(version_bound("ppp-watch.tar.xz", "2.5.3"))
        self.assertFalse(version_bound("x-1.2.3.tar.gz", "1.2"))
        self.assertFalse(version_bound("x-11.2.tar.gz", "1.2"))

    def scratch(self, tmp: str, name: str, spec: str, manifest: str) -> tuple[Path, dict]:
        root = Path(tmp)
        package = root / "packages" / name
        package.mkdir(parents=True)
        (package / f"{name}.spec").write_text(spec)
        (package / "sources").write_text(manifest)
        return root, {"name": name, "version": "2.0.0", "filename": f"{name}-2.0.0.tar.gz"}

    def test_refuses_a_bundled_source_bound_to_the_old_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, entry = self.scratch(
                tmp, "gum", "Version: 2.0.0\n",
                f"SHA512 (gum-2.0.0.tar.gz) = {'0' * 128}\n"
                f"SHA512 (gum-2.0.0-vendor.tar.bz2) = {'1' * 128}\n",
            )
            with self.assertRaisesRegex(ValueError, "gum-2.0.0-vendor.tar.bz2"):
                check_bumpable(root, entry)

    def test_refuses_a_version_macro_a_source_line_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, entry = self.scratch(
                tmp, "sof",
                "%global sof_ver 2.0.0\n%global sof_ver_pkg v%{sof_ver}\nVersion: %{sof_ver}\n"
                "Source: https://example.org/%{sof_ver_pkg}/sof-%{sof_ver}.tar.gz\n",
                f"SHA512 (sof-2.0.0.tar.gz) = {'0' * 128}\n",
            )
            with self.assertRaisesRegex(ValueError, "macros"):
                check_bumpable(root, entry)
            with self.assertRaises(ValueError):
                rewrite_spec(root / "packages" / "sof" / "sof.spec", "2.0.1")

    def test_refuses_a_source_reading_a_macro_version_depends_on(self) -> None:
        # re2: Version: %{base_version}, computed from %{tag}, which Source reads.
        with tempfile.TemporaryDirectory() as tmp:
            root, entry = self.scratch(
                tmp, "re2",
                "%global tag 2025-11-05\n%global base_version %(echo '%{tag}' | tr -d -)\n"
                "Version: %{base_version}\nSource: https://example.org/%{tag}/re2-%{tag}.tar.gz\n",
                f"SHA512 (re2-2.0.0.tar.gz) = {'0' * 128}\n",
            )
            with self.assertRaisesRegex(ValueError, "macros"):
                check_bumpable(root, entry)

    def test_a_macro_version_whose_sources_read_version_is_bumpable(self) -> None:
        # pipewire and alsa-utils: Source0 reads %{version}, not the components.
        spec_text = (
            "%global majorversion 2\n%global minorversion 0\n%global microversion 0\n"
            "%global libversion 0.%(echo $((%{minorversion} * 100))).0\n"
            "Version: %{majorversion}.%{minorversion}.%{microversion}\n"
            "Release: 3%{?dist}\n"
            "Source0: https://example.org/%{version}/pipewire-%{version}.tar.gz\n"
            "Source1: pipewire.sysusers\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root, entry = self.scratch(
                tmp, "pipewire", spec_text, f"SHA512 (pipewire-2.0.0.tar.gz) = {'0' * 128}\n",
            )
            check_bumpable(root, entry)
            spec = root / "packages" / "pipewire" / "pipewire.spec"
            self.assertTrue(rewrite_spec(spec, "2.0.1"))
            self.assertIn("Version: 2.0.1\n", spec.read_text())

    def test_refuses_a_bundled_source_in_tarball_spelling(self) -> None:
        # glycin 2.2~beta pins glycin-2.2.beta-vendor.tar.xz.
        with tempfile.TemporaryDirectory() as tmp:
            root, entry = self.scratch(
                tmp, "glycin", "Version: 2.2~beta\n",
                f"SHA512 (glycin-2.2.beta.tar.xz) = {'0' * 128}\n"
                f"SHA512 (glycin-2.2.beta-vendor.tar.xz) = {'1' * 128}\n",
            )
            entry.update(version="2.2~beta", filename="glycin-2.2.beta.tar.xz")
            with self.assertRaisesRegex(ValueError, "glycin-2.2.beta-vendor.tar.xz"):
                check_bumpable(root, entry)

    def test_a_version_free_bundle_is_bumpable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, entry = self.scratch(
                tmp, "ppp", "Version: 2.0.0\n",
                f"SHA512 (ppp-2.0.0.tar.gz) = {'0' * 128}\n"
                f"SHA512 (ppp-watch.tar.xz) = {'1' * 128}\n",
            )
            check_bumpable(root, entry)

    def test_apply_refuses_before_fetching_or_writing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, entry = self.scratch(
                tmp, "gum", "Version: 2.0.0\n",
                f"SHA512 (gum-2.0.0.tar.gz) = {'0' * 128}\n"
                f"SHA512 (gum-2.0.0-vendor.tar.bz2) = {'1' * 128}\n",
            )
            entry.update(url="https://github.com/charmbracelet/gum/archive/v2.0.0/gum-2.0.0.tar.gz",
                         sha512="0" * 128)
            (root / "config").mkdir()
            config = root / "config" / "upstream-sources.json"
            config.write_text(json.dumps({"packages": [entry]}, indent=2) + "\n")
            before = config.read_text()
            with self.assertRaises(ValueError):
                apply(root, {"kind": "update", "name": "gum", "latest": "2.0.2"},
                      opener=fake_opener({}))
            self.assertEqual(config.read_text(), before)
            self.assertIn("Version: 2.0.0", (root / "packages" / "gum" / "gum.spec").read_text())


class HoldTests(unittest.TestCase):
    """The bump gate's holds stop exactly the version that failed."""

    holds = {"fish": {"version": "4.9.3", "run": "https://example.invalid/run/1"}}

    def test_the_held_version_is_held(self) -> None:
        self.assertIsNotNone(held({"name": "fish", "latest": "4.9.3"}, self.holds))

    def test_a_newer_release_is_not(self) -> None:
        self.assertIsNone(held({"name": "fish", "latest": "4.9.4"}, self.holds))
        self.assertIsNone(held({"name": "gum", "latest": "4.9.3"}, self.holds))

    def run_main(self, root: Path, proposals: list[dict]):
        import contextlib
        from unittest import mock

        from tools import upstream_bump

        out, err = io.StringIO(), io.StringIO()
        argv = ["upstream_bump.py", "--apply", "--root", str(root)]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(upstream_bump, "plan", return_value=proposals), \
                mock.patch.object(upstream_bump, "apply", return_value={}) as applied, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            out.reconfigure = lambda **_: None
            code = upstream_bump.main()
        return code, [c.args[1]["name"] for c in applied.call_args_list], err.getvalue()

    def test_main_skips_a_held_version_and_retires_a_superseded_hold(self) -> None:
        from tools.bump_gate import dump_holds, load_holds

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "bump-holds.json").write_text(dump_holds({
                "fish": {"version": "4.9.3", "run": "u1"},
                "gum": {"version": "2.0.2", "run": "u2"},
            }))
            code, applied, err = self.run_main(root, [
                {"kind": "update", "name": "fish", "current": "4.6.0", "latest": "4.9.3"},
                {"kind": "update", "name": "gum", "current": "2.0.0", "latest": "2.0.3"},
            ])
            self.assertEqual(code, 0)
            self.assertEqual(applied, ["gum"])
            self.assertIn("held fish", err)
            self.assertEqual(set(load_holds(root)), {"fish"})

    def test_main_reports_a_review_only_package_instead_of_applying_it(self) -> None:
        from tools.bump_gate import REVIEW_ONLY

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / REVIEW_ONLY).write_text("# runs as root\ngdm\nppp\n")
            code, applied, err = self.run_main(root, [
                {"kind": "final", "name": "gdm", "current": "51.0", "latest": "51.1"},
                {"kind": "update", "name": "gum", "current": "2.0.0", "latest": "2.0.3"},
                # A relock lands on its own, human-merged branch: not gated, not held back.
                {"kind": "relock", "name": "ppp", "current": "2.5.2", "latest": "2.5.3"},
            ])
            self.assertEqual(code, 0)
            self.assertEqual(applied, ["gum", "ppp"])
            self.assertIn("needs review  gdm: 51.0 -> 51.1", err)
            self.assertIn(REVIEW_ONLY, err)


def fake_opener(payloads: dict):
    """Serve canned bytes per URL so no test reaches the network."""

    def opener(request, timeout=None):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        if url not in payloads:
            raise OSError(f"unexpected request: {url}")
        return io.BytesIO(payloads[url])

    return opener


class PlanTests(unittest.TestCase):
    """plan() reads the real inventory but never the network."""

    def test_proposes_the_final_for_a_locked_prerelease(self) -> None:
        # Hermetic: the real inventory moves as bumps land, so the fixture
        # carries its own prerelease lock instead of reading the worktree.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps(
                    {
                        "packages": [
                            {
                                "name": "gnome-shell",
                                "version": "51.beta",
                                "url": "https://download.gnome.org/sources/gnome-shell/51/"
                                "gnome-shell-51.beta.tar.xz",
                                "filename": "gnome-shell-51.beta.tar.xz",
                                "sha512": "d" * 128,
                            }
                        ]
                    },
                    indent=2,
                )
                + "\n"
            )
            opener = fake_opener(
                {
                    "https://download.gnome.org/sources/gnome-shell/cache.json": json.dumps(
                        GNOME_SHELL_CACHE
                    ).encode()
                }
            )
            proposals = plan(root, only="gnome-shell", opener=opener)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "final")
        self.assertEqual(proposals[0]["current"], "51.beta")
        self.assertEqual(proposals[0]["latest"], "51.0")

    def test_a_cross_cycle_candidate_is_flagged_for_review_not_applied(self) -> None:
        cache = [4, {}, {"pango": CycleScopeTests.PANGO}, {}]
        opener = fake_opener(
            {"https://download.gnome.org/sources/pango/cache.json": json.dumps(cache).encode()}
        )
        proposals = plan(ROOT, only="pango", opener=opener)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(proposals[0]["latest"], "1.90.0")

    def test_proposes_nothing_while_the_cycle_is_still_in_prerelease(self) -> None:
        # 51 has not shipped yet: there is nothing to bump to, which is not an
        # error. The lock stays on the prerelease it already names.
        cache = [4, {}, {"gnome-shell": ["50.5", "51.alpha", "51.beta"]}, {}]
        opener = fake_opener(
            {
                "https://download.gnome.org/sources/gnome-shell/cache.json": json.dumps(
                    cache
                ).encode()
            }
        )
        self.assertEqual(plan(ROOT, only="gnome-shell", opener=opener), [])

    def test_proposes_nothing_when_the_lock_is_already_the_cycle_final(self) -> None:
        cache = [4, {}, {"pango": ["1.58.0", "1.58.2"]}, {}]
        opener = fake_opener(
            {"https://download.gnome.org/sources/pango/cache.json": json.dumps(cache).encode()}
        )
        self.assertEqual(plan(ROOT, only="pango", opener=opener), [])

    def test_an_unreachable_module_is_reported_not_raised(self) -> None:
        proposals = plan(ROOT, only="gnome-shell", opener=fake_opener({}))
        self.assertEqual(len(proposals), 1)
        self.assertIn("error", proposals[0])

    def test_a_cut_off_module_index_is_reported_not_raised(self) -> None:
        # read() raises IncompleteRead when the server closes the connection
        # early. It is not an OSError, so it needs its own place in the handler.
        def cut_off(request, timeout=None):
            raise http.client.IncompleteRead(b"[", 1000)

        proposals = plan(ROOT, only="gnome-shell", opener=cut_off)
        self.assertEqual(len(proposals), 1)
        self.assertIn("IncompleteRead", proposals[0]["error"])

    def test_coverage_notes_do_not_include_tracked_or_unselected_locks(self) -> None:
        entries = [
            dict(LOOKASIDE_NAUTILUS),
            {"name": "generated", "generate": {"kind": "test"}},
            {"name": "gnome-shell", "version": "51.0",
             "url": "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.0.tar.xz"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps({"packages": entries})
            )
            opener = fake_opener({
                "https://download.gnome.org/sources/gnome-shell/cache.json":
                    json.dumps(GNOME_SHELL_CACHE).encode(),
            })
            proposals = plan(root, None, opener=opener)
            self.assertEqual([p["name"] for p in proposals], ["generated", "nautilus"])
            self.assertTrue(all(p["kind"] == "note" for p in proposals))
            self.assertEqual(proposals[0]["current"], "unknown")
            self.assertEqual(plan(root, "gnome-shell", opener=opener), [])

    def test_full_runs_report_untracked_locks_but_package_runs_probe_them(self) -> None:
        # Do not guess a feed during a full scan, but do not silently omit a
        # lock either. An explicit package run still offers the GNOME relock.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps({"packages": [LOOKASIDE_NAUTILUS]}, indent=2) + "\n"
            )
            proposals = plan(root, None, opener=fake_opener({}))
            self.assertEqual(len(proposals), 1)
            self.assertEqual(proposals[0]["name"], "nautilus")
            self.assertEqual(proposals[0]["kind"], "note")
            self.assertEqual(proposals[0]["current"], "51~beta")
            self.assertIn("not scanned for updates", proposals[0]["reason"])
            self.assertNotIn("latest", proposals[0])
            proposals = plan(root, only="nautilus", opener=fake_opener({}))
            self.assertEqual(len(proposals), 1)
            self.assertIn("error", proposals[0])


GNOME_52_CACHE = [4, {}, {"gnome-shell": ["51.0", "51.1", "52.alpha", "52.beta", "52.0"]}, {}]
GNOME_52_ALPHA_ONLY_CACHE = [4, {}, {"gnome-shell": ["51.0", "51.1", "52.alpha"]}, {}]


def gnome_lock_root(version: str) -> tuple[Path, object]:
    """A temp tree with one GNOME-primary gnome-shell lock at `version`."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "config").mkdir()
    (root / "config" / "upstream-sources.json").write_text(
        json.dumps(
            {
                "packages": [
                    {
                        "name": "gnome-shell",
                        "version": version,
                        "url": f"https://download.gnome.org/sources/gnome-shell/51/"
                        f"gnome-shell-{version}.tar.xz",
                        "filename": f"gnome-shell-{version}.tar.xz",
                        "sha512": "d" * 128,
                    }
                ]
            },
            indent=2,
        )
        + "\n"
    )
    return root, tmp


class CyclePolicyTests(unittest.TestCase):
    """Scheduled runs stay on their GNOME cycle; --cycle moves branches."""

    def cache_opener(self, cache):
        return fake_opener(
            {
                "https://download.gnome.org/sources/gnome-shell/cache.json": json.dumps(
                    cache
                ).encode()
            }
        )

    def test_a_newer_cycle_is_review_only_without_an_override(self) -> None:
        # At the head of cycle 51 with 52.0 shipped, the scheduled run flags
        # the jump for a human instead of applying it.
        root, tmp = gnome_lock_root("51.1")
        try:
            proposals = plan(root, only="gnome-shell", opener=self.cache_opener(GNOME_52_CACHE))
        finally:
            tmp.cleanup()
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(proposals[0]["latest"], "52.0")

    def test_point_releases_still_apply_inside_the_current_cycle(self) -> None:
        root, tmp = gnome_lock_root("51.0")
        try:
            proposals = plan(root, only="gnome-shell", opener=self.cache_opener(GNOME_52_CACHE))
        finally:
            tmp.cleanup()
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "final")
        self.assertEqual(proposals[0]["latest"], "51.1")

    def test_an_explicit_cycle_moves_a_next_branch_to_the_new_final(self) -> None:
        root, tmp = gnome_lock_root("51.0")
        try:
            proposals = plan(
                root, only="gnome-shell", opener=self.cache_opener(GNOME_52_CACHE), cycle="52"
            )
        finally:
            tmp.cleanup()
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "final")
        self.assertEqual(proposals[0]["latest"], "52.0")

    def test_even_an_explicit_cycle_cannot_land_on_an_alpha(self) -> None:
        # With 52 still prerelease, --cycle 52 applies nothing: whatever is
        # proposed is review-only, and no latest is a prerelease.
        root, tmp = gnome_lock_root("51.0")
        try:
            proposals = plan(
                root,
                only="gnome-shell",
                opener=self.cache_opener(GNOME_52_ALPHA_ONLY_CACHE),
                cycle="52",
            )
        finally:
            tmp.cleanup()
        self.assertTrue(proposals, "the 51.1 point release is still reported")
        for proposal in proposals:
            self.assertNotIn(proposal.get("kind"), ("final", "update", "relock"))
            self.assertFalse(is_prerelease(proposal["latest"]))


class LibraryBetaPolicyTests(unittest.TestCase):
    """A library-scheme .90 beta is never applied as the cycle's final."""

    # The real at-spi2-core index, trimmed: 2.61.90 is the beta of 2.62.0.
    CACHE = [
        4,
        {},
        {"gnome-shell": ["2.60.1", "2.61.1", "2.61.90", "2.62.0", "2.62.1"]},
        {},
    ]

    def test_a_numeric_beta_is_not_proposed_inside_its_cycle(self) -> None:
        root, tmp = gnome_lock_root("2.61.1")
        try:
            proposals = plan(
                root,
                only="gnome-shell",
                opener=fake_opener(
                    {
                        "https://download.gnome.org/sources/gnome-shell/cache.json": json.dumps(
                            self.CACHE
                        ).encode()
                    }
                ),
            )
        finally:
            tmp.cleanup()
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(proposals[0]["latest"], "2.62.1")

    def test_cycle_final_skips_the_numeric_beta(self) -> None:
        self.assertEqual(cycle_final(self.CACHE[2]["gnome-shell"], "2.61"), "2.61.1")

    def test_a_lock_already_on_a_numeric_rc_is_not_moved_backwards(self) -> None:
        # gvfs is locked at 1.61.91; the cycle's last marker-free micro is
        # older, so nothing is applied.
        root, tmp = gnome_lock_root("1.61.91")
        cache = [4, {}, {"gnome-shell": ["1.61.1", "1.61.91", "1.62.0"]}, {}]
        try:
            proposals = plan(
                root,
                only="gnome-shell",
                opener=fake_opener(
                    {
                        "https://download.gnome.org/sources/gnome-shell/cache.json": json.dumps(
                            cache
                        ).encode()
                    }
                ),
            )
        finally:
            tmp.cleanup()
        for proposal in proposals:
            self.assertNotIn(proposal.get("kind"), ("final", "update", "relock"))


class ReleaseResetTests(unittest.TestCase):
    def test_version_bump_resets_only_literal_releases(self):
        for old, expected in (
            ("3%{?dist}", "1%{?dist}"),
            ("3.2%{?dist}", "1%{?dist}"),
            ("5%{?gitdate:.%{gitdate}git%{gitversion}}%{?dist}",
             "1%{?gitdate:.%{gitdate}git%{gitversion}}%{?dist}"),
            ("2%{?pre_tag}%{?dist} # comment", "1%{?pre_tag}%{?dist} # comment"),
            ("7", "1"),
            ("0.bootstrap%{?dist}", "1.bootstrap%{?dist}"),
            ("%autorelease", "%autorelease"),
            ("%{baserelease}%{?dist}", "%{baserelease}%{?dist}"),
            ("%{samba_release}%{?dist}", "%{samba_release}%{?dist}"),
        ):
            with self.subTest(release=old), tempfile.TemporaryDirectory() as tmp:
                spec = Path(tmp) / "test.spec"
                spec.write_text(f"Version: 1.0\nRelease:        {old}\n")
                self.assertTrue(rewrite_spec(spec, "1.1"))
                self.assertEqual(spec.read_text(),
                                 f"Version: 1.1\nRelease:        {expected}\n")

    def test_same_version_preserves_release_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "test.spec"
            original = "Version: 51~beta\nRelease: 3.2%{?dist}\n"
            spec.write_text(original)
            self.assertFalse(rewrite_spec(spec, "51.beta"))
            self.assertEqual(spec.read_text(), original)

    def test_apply_retires_counter_only_for_new_versions_on_every_feed(self):
        for url in (
            "https://download.gnome.org/sources/test/1/test-1.0.tar.xz",
            "https://github.com/o/test/archive/v1.0/test-1.0.tar.xz",
        ):
            for version in ("1.0", "1.1"):
                with self.subTest(url=url, version=version), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "config").mkdir()
                    package = root / "packages" / "test"
                    package.mkdir(parents=True)
                    spec = package / "test.spec"
                    original = (
                        "Version: 1.0\nRelease: 1%{?dist}\n%changelog\n"
                        "* Fri Oct 02 2026 Packager <packager@example.org> - 1.0-1\n"
                        "- Previous release\n"
                    )
                    spec.write_text(original)
                    counter = {"count": 2, "baseline": "1"}
                    entry = {"name": "test", "version": "1.0", "url": url,
                             "filename": "test-1.0.tar.xz", "dist_bump": counter}
                    config = root / "config" / "upstream-sources.json"
                    config.write_text(json.dumps({"packages": [entry]}))
                    updated = apply(root, {"name": "test", "latest": version},
                                    opener=fake_opener({url.replace("1.0", version): b"tarball"}))
                    written = json.loads(config.read_text())["packages"][0]
                    self.assertEqual(written, updated)
                    if version == "1.0":
                        self.assertEqual(written["dist_bump"], counter)
                        self.assertEqual(spec.read_text(), original)
                    else:
                        self.assertNotIn("dist_bump", written)
                        self.assertIn(" - 1.1-1\n- Update to 1.1\n", spec.read_text())
                    self.assertIn("Release: 1%{?dist}", spec.read_text())


NAUTILUS_CACHE = [4, {}, {"nautilus": ["51.alpha", "51.beta", "51.rc", "51.0", "51.0.1"]}, {}]

LOOKASIDE_NAUTILUS = {
    "name": "nautilus",
    "version": "51~beta",
    "url": "https://src.fedoraproject.org/repo/pkgs/rpms/nautilus/nautilus-51.beta.tar.xz/"
    "sha512/" + "d" * 128 + "/nautilus-51.beta.tar.xz",
    "filename": "nautilus-51.beta.tar.xz",
    "sha512": "d" * 128,
    "stage": 6,
}


class RelockTests(unittest.TestCase):
    """A --package run may move a GNOME lock off the Fedora lookaside."""

    def locks(self) -> dict:
        return {"nautilus": dict(LOOKASIDE_NAUTILUS)}

    def test_package_mode_offers_the_gnome_module_but_full_runs_do_not(self) -> None:
        singled = candidates(self.locks(), only="nautilus")
        self.assertEqual(
            singled, [("nautilus", self.locks()["nautilus"], {"forge": "gnome", "module": "nautilus", "relock": True})]
        )
        self.assertEqual(candidates(self.locks(), None), [])

    def test_proposes_a_relock_when_gnome_is_newer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps({"packages": [LOOKASIDE_NAUTILUS]}, indent=2) + "\n"
            )
            opener = fake_opener(
                {
                    "https://download.gnome.org/sources/nautilus/cache.json": json.dumps(
                        NAUTILUS_CACHE
                    ).encode()
                }
            )
            proposals = plan(root, only="nautilus", opener=opener)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "relock")
        self.assertEqual(proposals[0]["current"], "51~beta")
        self.assertEqual(proposals[0]["latest"], "51.0.1")

    def test_a_name_with_no_gnome_module_is_a_visible_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            entry = dict(LOOKASIDE_NAUTILUS, name="not-a-gnome-module")
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps({"packages": [entry]}, indent=2) + "\n"
            )
            proposals = plan(root, only="not-a-gnome-module", opener=fake_opener({}))
        self.assertEqual(len(proposals), 1)
        self.assertIn("error", proposals[0])

    def test_relock_moves_the_primary_and_all_three_files(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps({"packages": [LOOKASIDE_NAUTILUS]}, indent=2) + "\n"
            )
            package = root / "packages" / "nautilus"
            package.mkdir(parents=True)
            (package / "nautilus.spec").write_text("Version:        51~beta\n")
            (package / "sources").write_text(
                f"SHA512 (nautilus-51.beta.tar.xz) = {'d' * 128}\n"
            )
            payload = b"a plausible nautilus tarball"
            expected = hashlib.sha512(payload).hexdigest()
            opener = fake_opener(
                {
                    "https://download.gnome.org/sources/nautilus/51/nautilus-51.0.1.tar.xz": payload
                }
            )
            apply(
                root,
                {"name": "nautilus", "latest": "51.0.1", "module": "nautilus", "kind": "relock"},
                opener=opener,
            )
            written = json.loads((root / "config" / "upstream-sources.json").read_text())[
                "packages"
            ][0]
            self.assertEqual(written["version"], "51.0.1")
            self.assertEqual(
                written["url"],
                "https://download.gnome.org/sources/nautilus/51/nautilus-51.0.1.tar.xz",
            )
            self.assertEqual(written["filename"], "nautilus-51.0.1.tar.xz")
            self.assertEqual(written["sha512"], expected)
            self.assertIn("Version:        51.0.1", (package / "nautilus.spec").read_text())
            self.assertEqual(
                (package / "sources").read_text(),
                f"SHA512 (nautilus-51.0.1.tar.xz) = {expected}\n",
            )


class ApplyTests(unittest.TestCase):
    """apply() moves all three files together, against a scratch tree."""

    def test_verifies_changed_fedora_fallbacks_before_writing(self) -> None:
        import hashlib

        payload = b"new release"
        digest = hashlib.sha512(payload).hexdigest()
        filename = "gtk-1.1.tar.xz"
        candidate = (
            "https://src.fedoraproject.org/repo/pkgs/rpms/gtk3/"
            f"{filename}/sha512/{digest}/{filename}"
        )
        old = "https://src.fedoraproject.org/repo/pkgs/rpms/gtk3/old/md5/old/old"
        primary = "https://download.gnome.org/sources/gtk/1/gtk-1.1.tar.xz"
        forge = "https://github.com/example/gtk/releases/download/1.1/gtk-1.1.tar.xz"
        for kind in ("gnome", "gnome-relock", "forge-relock"):
            for result in ("match", "mismatch", "missing", "incomplete"):
                with self.subTest(kind=kind, result=result), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    (root / "config").mkdir()
                    entry = {
                        "name": "gtk3", "version": "1.0", "sha512": "0" * 128,
                        "filename": "gtk-1.0.tar.xz",
                        "url": "https://download.gnome.org/sources/gtk/1.0/gtk-1.0.tar.xz",
                        "fallback_urls": [old, "https://mirror.example/gtk-1.0.tar.xz"],
                    }
                    proposal = {"name": "gtk3", "latest": "1.1"}
                    target = primary
                    if kind != "gnome":
                        entry["url"] = old
                        proposal["kind"] = "relock"
                        if kind == "gnome-relock":
                            proposal["module"] = "gtk"
                        else:
                            entry["feed"] = "https://github.com/example/gtk/releases/download/1.0/gtk-1.0.tar.xz"
                            target = forge
                    config = root / "config" / "upstream-sources.json"
                    config.write_text(json.dumps({"packages": [entry]}))

                    def opener(request, timeout=None):
                        if request.full_url == target:
                            return io.BytesIO(payload)
                        self.assertEqual(request.full_url, candidate)
                        if result == "missing":
                            raise OSError("not found")
                        if result == "incomplete":
                            raise http.client.IncompleteRead(b"partial")
                        return io.BytesIO(payload if result == "match" else b"wrong")

                    updated = apply(root, proposal, opener=opener)
                    expected = ["https://mirror.example/gtk-1.1.tar.xz"]
                    if result == "match":
                        expected.append(candidate)
                    self.assertEqual(updated["fallback_urls"], expected)
                    self.assertEqual(json.loads(config.read_text())["packages"][0], updated)

    def test_a_download_shorter_than_its_content_length_changes_nothing(self) -> None:
        """Read in blocks, a cut-off reply does not raise; its digest was locked."""
        entry = {
            "name": "demo",
            "version": "1.0",
            "url": "https://github.com/o/demo/releases/download/1.0/demo-1.0.tar.xz",
            "filename": "demo-1.0.tar.xz",
            "sha512": "0" * 128,
        }
        proposal = {"kind": "update", "name": "demo", "current": "1.0", "latest": "1.1"}
        payload = b"the whole archive"

        def reply(body: bytes):
            response = io.BytesIO(body)
            response.headers = {"Content-Length": str(len(payload))}
            return response

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            config = root / "config" / "upstream-sources.json"
            config.write_text(json.dumps({"packages": [entry]}))
            before = config.read_text()
            with self.assertRaises(http.client.IncompleteRead):
                apply(root, proposal, opener=lambda request, timeout=None: reply(payload[:-5]))
            self.assertEqual(config.read_text(), before)
            updated = apply(root, proposal, opener=lambda request, timeout=None: reply(payload))
            self.assertEqual(updated["sha512"], hashlib.sha512(payload).hexdigest())

    def test_writes_inventory_spec_and_manifest_from_the_fetched_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            package = root / "packages" / "gnome-shell"
            package.mkdir(parents=True)
            entry = {
                "name": "gnome-shell",
                "version": "51.beta",
                "url": "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.beta.tar.xz",
                "filename": "gnome-shell-51.beta.tar.xz",
                "sha512": "0" * 128,
                "stage": 10,
            }
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps({"packages": [entry]}, indent=2) + "\n"
            )
            (package / "gnome-shell.spec").write_text("Version:        51~beta\n")
            (package / "sources").write_text(
                f"SHA512 (gnome-shell-51.beta.tar.xz) = {'0' * 128}\n"
            )

            payload = b"a plausible tarball"
            import hashlib

            expected = hashlib.sha512(payload).hexdigest()
            opener = fake_opener(
                {
                    "https://download.gnome.org/sources/gnome-shell/51/gnome-shell-51.0.tar.xz": payload
                }
            )
            apply(root, {"name": "gnome-shell", "latest": "51.0"}, opener=opener)

            written = json.loads((root / "config" / "upstream-sources.json").read_text())
            self.assertEqual(written["packages"][0]["version"], "51.0")
            self.assertEqual(written["packages"][0]["sha512"], expected)
            self.assertIn("Version:        51.0", (package / "gnome-shell.spec").read_text())
            self.assertEqual(
                (package / "sources").read_text(),
                f"SHA512 (gnome-shell-51.0.tar.xz) = {expected}\n",
            )

    def test_the_digest_is_the_real_one_not_the_one_it_replaced(self) -> None:
        # The failure this guards against is a bump that moves the version and
        # keeps the old checksum: source_pipeline.py would reject it, and the
        # bump would look done while being unusable.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "packages" / "pango").mkdir(parents=True)
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps(
                    {
                        "packages": [
                            {
                                "name": "pango",
                                "version": "1.58.2",
                                "url": "https://download.gnome.org/sources/pango/1/pango-1.58.2.tar.xz",
                                "filename": "pango-1.58.2.tar.xz",
                                "sha512": "d" * 128,
                            }
                        ]
                    },
                    indent=2,
                )
                + "\n"
            )
            opener = fake_opener(
                {"https://download.gnome.org/sources/pango/1.59/pango-1.59.0.tar.xz": b"bytes"}
            )
            updated = apply(root, {"name": "pango", "latest": "1.59.0"}, opener=opener)
            self.assertNotEqual(updated["sha512"], "d" * 128)

    def test_a_forge_update_fetches_from_its_own_url_not_gnome(self) -> None:
        # forge_proposal() puts its feed label under "module". apply() read
        # that as a GNOME module and fetched
        # download.gnome.org/sources/github.com/..., a 404 that ended every
        # scheduled run with a forge update in it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "packages" / "adw-gtk3-theme").mkdir(parents=True)
            (root / "config" / "upstream-sources.json").write_text(
                json.dumps(
                    {
                        "packages": [
                            {
                                "name": "adw-gtk3-theme",
                                "version": "6.4",
                                "url": "https://github.com/lassekongo83/adw-gtk3/releases/download/v6.4/adw-gtk3v6.4.tar.xz",
                                "filename": "adw-gtk3v6.4.tar.xz",
                                "sha512": "e" * 128,
                            }
                        ]
                    },
                    indent=2,
                )
                + "\n"
            )
            opener = fake_opener(
                {
                    "https://github.com/lassekongo83/adw-gtk3/releases/download/v6.5/adw-gtk3v6.5.tar.xz": b"6.5"
                }
            )
            updated = apply(
                root,
                {
                    "kind": "update",
                    "name": "adw-gtk3-theme",
                    "module": "github.com/lassekongo83/adw-gtk3",
                    "current": "6.4",
                    "latest": "6.5",
                },
                opener=opener,
            )
            self.assertEqual(updated["version"], "6.5")
            self.assertEqual(updated["filename"], "adw-gtk3v6.5.tar.xz")


    def test_a_spec_that_cannot_be_bumped_leaves_the_lock_alone(self) -> None:
        # main() skips a package whose apply() raises; nothing may be half
        # written when it does.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            package = root / "packages" / "pango"
            package.mkdir(parents=True)
            lock = {"packages": [{
                "name": "pango", "version": "1.58.2",
                "url": "https://download.gnome.org/sources/pango/1/pango-1.58.2.tar.xz",
                "filename": "pango-1.58.2.tar.xz", "sha512": "d" * 128}]}
            config = root / "config" / "upstream-sources.json"
            config.write_text(json.dumps(lock, indent=2) + "\n")
            before = config.read_text()
            (package / "pango.spec").write_text("Name: pango\n")
            opener = fake_opener(
                {"https://download.gnome.org/sources/pango/1.58/pango-1.58.3.tar.xz": b"x"})
            with self.assertRaises(ValueError):
                apply(root, {"name": "pango", "latest": "1.58.3"}, opener=opener)
            self.assertEqual(config.read_text(), before)

class MainApplyTests(unittest.TestCase):
    """main() keeps going when one bump's bytes cannot be fetched."""

    def run_main(self, proposals, apply_side_effect, *, env=None):
        import contextlib
        import tempfile
        from unittest import mock

        from tools import upstream_bump

        out, err = io.StringIO(), io.StringIO()
        argv = ["upstream_bump.py", "--apply"]
        with tempfile.TemporaryDirectory() as tmp:
            output_path = Path(tmp) / "outputs"
            output_path.touch()
            patched_env = {"GITHUB_OUTPUT": str(output_path)}
            if env:
                patched_env.update(env)
            with mock.patch.dict(os.environ, patched_env, clear=False), \
                    mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(upstream_bump, "plan", return_value=proposals), \
                    mock.patch.object(upstream_bump, "apply", side_effect=apply_side_effect) as applied, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                out.reconfigure = lambda **_: None
                code = upstream_bump.main()
            outputs = output_path.read_text()
        return code, applied, err.getvalue(), outputs

    def test_one_failed_download_skips_only_that_package(self) -> None:
        proposals = [
            {"kind": "update", "name": "broken", "current": "1.0", "latest": "1.1"},
            {"kind": "update", "name": "fine", "current": "2.0", "latest": "2.1"},
        ]

        def side_effect(root, bump):
            if bump["name"] == "broken":
                raise urllib.error.HTTPError("https://x/broken", 404, "Not Found", {}, None)
            return {}

        code, applied, err, _ = self.run_main(proposals, side_effect)
        self.assertEqual(code, 0)
        self.assertEqual(applied.call_count, 2)
        self.assertIn("skipped broken", err)

    def test_a_cut_off_download_skips_only_that_package(self) -> None:
        # A release file sent in chunks and cut off part-way raises
        # IncompleteRead out of apply(), before apply() has written anything.
        proposals = [
            {"kind": "update", "name": "broken", "current": "1.0", "latest": "1.1"},
            {"kind": "update", "name": "fine", "current": "2.0", "latest": "2.1"},
        ]

        def side_effect(root, bump):
            if bump["name"] == "broken":
                raise http.client.IncompleteRead(b"", 1000)
            return {}

        code, applied, err, _ = self.run_main(proposals, side_effect)
        self.assertEqual(code, 0)
        self.assertEqual(applied.call_count, 2)
        self.assertIn("skipped broken", err)

    def test_fails_when_nothing_could_be_applied(self) -> None:
        proposals = [{"kind": "update", "name": "broken", "current": "1.0", "latest": "1.1"}]

        def side_effect(root, bump):
            raise OSError("unreachable")

        code, _, _, _ = self.run_main(proposals, side_effect)
        self.assertEqual(code, 1)

    def test_writes_relock_true_when_a_relock_was_proposed(self) -> None:
        proposals = [
            {"kind": "relock", "name": "nautilus", "current": "51~beta", "latest": "51.0.1"},
        ]
        code, _, _, outputs = self.run_main(proposals, lambda root, bump: {})
        self.assertEqual(code, 0)
        self.assertEqual(outputs.strip(), "relock=true")

    def test_writes_relock_false_when_no_relock_was_proposed(self) -> None:
        proposals = [
            {"kind": "update", "name": "fzf", "current": "0.55", "latest": "0.56"},
        ]
        code, _, _, outputs = self.run_main(proposals, lambda root, bump: {})
        self.assertEqual(code, 0)
        self.assertEqual(outputs.strip(), "relock=false")

    def test_writes_relock_false_when_nothing_was_proposed(self) -> None:
        code, _, _, outputs = self.run_main([], lambda root, bump: {})
        self.assertEqual(code, 0)
        self.assertEqual(outputs.strip(), "relock=false")


class ManifestFormatTests(unittest.TestCase):
    """Bundled pins survive a bump in either Fedora manifest form (#326)."""

    def write(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        manifest = Path(tmp.name) / "sources"
        manifest.write_text(text)
        return manifest

    def test_legacy_md5_bundled_pins_are_kept(self):
        from tools.upstream_bump import rewrite_sources
        manifest = self.write(
            "b304bbe8ab63373924a744eac9ebc652  fxload-2008_10_13.tar.gz\n"
            "c1856eceed08f71a5600a716e10b29f1  fxload-2008_10_13-noa3load.tar.gz\n")
        rewrite_sources(manifest, "fxload-2026.tar.gz", "a" * 128,
                        previous="fxload-2008_10_13.tar.gz")
        self.assertEqual(manifest.read_text(),
                         f"SHA512 (fxload-2026.tar.gz) = {'a' * 128}\n"
                         "c1856eceed08f71a5600a716e10b29f1  fxload-2008_10_13-noa3load.tar.gz\n")

    def test_unparseable_lines_and_order_are_kept(self):
        from tools.upstream_bump import rewrite_sources
        manifest = self.write(
            f"SHA512 (extra.tar.xz) = {'b' * 128}\n"
            f"SHA512 (pkg-1.0.tar.xz) = {'c' * 128}\n"
            "something this tool does not parse\n")
        rewrite_sources(manifest, "pkg-1.1.tar.xz", "d" * 128, previous="pkg-1.0.tar.xz")
        self.assertEqual(manifest.read_text().splitlines(), [
            f"SHA512 (extra.tar.xz) = {'b' * 128}",
            f"SHA512 (pkg-1.1.tar.xz) = {'d' * 128}",
            "something this tool does not parse",
        ])

    def test_a_missing_primary_pin_is_appended(self):
        from tools.upstream_bump import rewrite_sources
        manifest = self.write(f"SHA256 (keyring.gpg) = {'e' * 64}\n")
        rewrite_sources(manifest, "pkg-2.tar.xz", "f" * 128, previous="pkg-1.tar.xz")
        self.assertEqual(manifest.read_text().splitlines(), [
            f"SHA256 (keyring.gpg) = {'e' * 64}", f"SHA512 (pkg-2.tar.xz) = {'f' * 128}"])

    def test_check_bumpable_sees_version_bound_md5_entries(self):
        from tools.upstream_bump import check_bumpable
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "packages" / "gum"
            package.mkdir(parents=True)
            (package / "sources").write_text(
                "0123456789abcdef0123456789abcdef  gum-2.0.0.tar.gz\n"
                "fedcba9876543210fedcba9876543210  gum-2.0.0-vendor.tar.bz2\n")
            with self.assertRaises(ValueError):
                check_bumpable(root, {"name": "gum", "version": "2.0.0",
                                      "filename": "gum-2.0.0.tar.gz"})


if __name__ == "__main__":
    unittest.main()


class ForgeFeedDetectionTests(unittest.TestCase):
    """Which locks this tool can poll, and which it must leave alone."""

    def feed(self, url):
        return forge_feed({"name": "x", "url": url})

    def test_github_archive_and_release_shapes_are_distinguished(self):
        archive = self.feed(
            "https://github.com/rockowitz/ddcutil/archive/v2.2.1/ddcutil-2.2.1.tar.gz"
        )
        self.assertEqual(
            (archive["forge"], archive["endpoint"], archive["owner"], archive["repo"]),
            ("github", "tags", "rockowitz", "ddcutil"),
        )
        release = self.feed(
            "https://github.com/lassekongo83/adw-gtk3/releases/download/v6.4/adw-gtk3v6.4.tar.xz"
        )
        self.assertEqual(
            (release["forge"], release["endpoint"], release["repo"]),
            ("github", "releases", "adw-gtk3"),
        )

    def test_gitlab_archive_release_and_plain_http_all_resolve(self):
        for url, path in (
            ("https://gitlab.freedesktop.org/camera/libcamera/-/archive/0.6.0/x.tar.bz2",
             "camera/libcamera"),
            ("https://gitlab.freedesktop.org/wayland/wayland-protocols/-/releases/1.49/downloads/x.tar.xz",
             "wayland/wayland-protocols"),
            # evtest is locked over http, and a scheme is not worth a missed feed.
            ("http://gitlab.freedesktop.org/libevdev/evtest/-/archive/evtest-1.36/x.tar.bz2",
             "libevdev/evtest"),
        ):
            with self.subTest(url=url):
                feed = self.feed(url)
                self.assertEqual(feed["forge"], "gitlab")
                self.assertEqual(feed["path"], path)

    def test_sources_without_a_release_feed_are_not_claimed(self):
        # A lookaside path carries its digest in the URL and has nothing to
        # poll; a bare directory listing has no API. Both must be skipped
        # rather than guessed at.
        for url in (
            "https://src.fedoraproject.org/repo/pkgs/rpms/speex/speex-1.2.0.tar.gz/sha512/7fe/speex-1.2.0.tar.gz",
            "https://xorg.freedesktop.org/archive/individual/app/igt-gpu-tools-2.5.tar.xz",
            "https://download.gnome.org/sources/gtk4/4.23/gtk4-4.23.3.tar.xz",
        ):
            with self.subTest(url=url):
                self.assertIsNone(self.feed(url))

    def test_every_automatable_lock_in_the_real_inventory_is_claimed_once(self):
        from tools.package_inventory import source_locks

        locks = source_locks(ROOT)
        found = candidates(locks)
        names = [name for name, _, _ in found]
        self.assertEqual(len(names), len(set(names)), "a lock was claimed twice")
        # GNOME must keep being handled by the GNOME path, not swept into a
        # forge one: gitlab.gnome.org and download.gnome.org are different
        # feeds and only the latter has a cache.json.
        for name, entry, feed in found:
            with self.subTest(package=name):
                if entry.get("url", "").startswith("https://download.gnome.org/sources/"):
                    self.assertEqual(feed["forge"], "gnome")


class TagParsingTests(unittest.TestCase):
    def test_version_is_recovered_from_common_tag_spellings(self):
        for tag, expected in (
            ("v2.2.1", "2.2.1"),
            ("2.2.1", "2.2.1"),
            ("release-1.4", "1.4"),
            ("V3.0", "3.0"),
            ("evtest-1.36", "1.36"),
            ("xdg-desktop-portal-1.20.0", "1.20.0"),
        ):
            with self.subTest(tag=tag):
                self.assertEqual(strip_tag_prefix(tag), expected)

    def test_tags_that_are_not_versions_are_dropped(self):
        for tag in ("main", "stable", "v", "", "HEAD"):
            with self.subTest(tag=tag):
                self.assertEqual(strip_tag_prefix(tag), "")


class ForgeVersionListingTests(unittest.TestCase):
    def test_github_tags_are_read_and_stripped(self):
        feed = {"forge": "github", "endpoint": "tags", "owner": "o", "repo": "r"}
        opener = fake_opener(
            {
                "https://api.github.com/repos/o/r/releases?per_page=100": b"[]",
                "https://api.github.com/repos/o/r/tags?per_page=100": json.dumps(
                    [{"name": "v2.3.0"}, {"name": "v2.2.1"}, {"name": "main"}]
                ).encode()
            }
        )
        self.assertEqual(forge_versions(feed, opener=opener), ["2.3.0", "2.2.1"])

    def test_github_draft_and_prerelease_flags_are_honoured(self):
        # A maintainer's prerelease flag is a stronger signal than the version
        # string, and some prereleases carry no alpha/beta suffix at all.
        feed = {"forge": "github", "endpoint": "releases", "owner": "o", "repo": "r"}
        opener = fake_opener(
            {
                "https://api.github.com/repos/o/r/releases?per_page=100": json.dumps(
                    [
                        {"tag_name": "v9.0", "draft": True},
                        {"tag_name": "v8.0", "prerelease": True},
                        {"tag_name": "v7.1"},
                    ]
                ).encode()
            }
        )
        self.assertEqual(forge_versions(feed, opener=opener), ["7.1"])

    def test_gitlab_project_path_is_url_encoded(self):
        feed = {"forge": "gitlab", "endpoint": "tags",
                "host": "gitlab.freedesktop.org", "path": "camera/libcamera"}
        url = ("https://gitlab.freedesktop.org/api/v4/projects/"
               "camera%2Flibcamera/repository/tags?per_page=100")
        releases = ("https://gitlab.freedesktop.org/api/v4/projects/"
                    "camera%2Flibcamera/releases?per_page=100")
        opener = fake_opener({releases: b"[]", url: json.dumps([{"name": "v0.6.0"}]).encode()})
        self.assertEqual(forge_versions(feed, opener=opener), ["0.6.0"])

    def test_a_project_that_publishes_releases_ignores_its_other_tags(self):
        # stixfonts tagged v2.14 on an interim, source-only commit while its
        # latest release stayed v2.13b171; the daily bump proposed the tag
        # and the build failed. The tag listing is not even read.
        feed = {"forge": "github", "endpoint": "tags", "owner": "o", "repo": "r"}
        opener = fake_opener(
            {
                "https://api.github.com/repos/o/r/releases?per_page=100": json.dumps(
                    [{"tag_name": "v2.13"}, {"tag_name": "v2.12"}]
                ).encode()
            }
        )
        self.assertEqual(forge_versions(feed, opener=opener), ["2.13", "2.12"])

    def test_tags_are_read_when_only_drafts_or_prereleases_are_published(self):
        feed = {"forge": "github", "endpoint": "tags", "owner": "o", "repo": "r"}
        opener = fake_opener(
            {
                "https://api.github.com/repos/o/r/releases?per_page=100": json.dumps(
                    [{"tag_name": "v3.0", "draft": True},
                     {"tag_name": "v2.9", "prerelease": True}]
                ).encode(),
                "https://api.github.com/repos/o/r/tags?per_page=100": json.dumps(
                    [{"name": "v2.8"}]
                ).encode(),
            }
        )
        self.assertEqual(forge_versions(feed, opener=opener), ["2.8"])

    def test_a_gitlab_project_that_publishes_releases_ignores_its_other_tags(self):
        feed = {"forge": "gitlab", "endpoint": "tags",
                "host": "gitlab.example.org", "path": "g/p"}
        base = "https://gitlab.example.org/api/v4/projects/g%2Fp"
        opener = fake_opener(
            {
                f"{base}/releases?per_page=100": json.dumps(
                    [{"tag_name": "v1.3", "upcoming_release": True},
                     {"tag_name": "v1.2"}]
                ).encode()
            }
        )
        self.assertEqual(forge_versions(feed, opener=opener), ["1.2"])

    def test_a_release_feed_with_no_stable_release_does_not_read_tags(self):
        # A /releases/download/ lock already names a release feed.
        feed = {"forge": "github", "endpoint": "releases", "owner": "o", "repo": "r"}
        opener = fake_opener(
            {"https://api.github.com/repos/o/r/releases?per_page=100": b"[]"}
        )
        self.assertEqual(forge_versions(feed, opener=opener), [])

    def test_a_non_list_response_is_an_error_not_an_empty_feed(self):
        # GitHub answers rate limiting and 404 with an object. Treating that as
        # "no releases" would silently report every package as up to date.
        feed = {"forge": "github", "endpoint": "tags", "owner": "o", "repo": "r"}
        for listing in ("releases", "tags"):
            payloads = {
                "https://api.github.com/repos/o/r/releases?per_page=100": b"[]",
                f"https://api.github.com/repos/o/r/{listing}?per_page=100":
                    b'{"message": "API rate limit exceeded"}',
            }
            with self.subTest(listing=listing), self.assertRaises(ValueError):
                forge_versions(feed, opener=fake_opener(payloads))


class ForgeProposalTests(unittest.TestCase):
    ENTRY = {
        "name": "ddcutil",
        "version": "2.2.1",
        "url": "https://github.com/rockowitz/ddcutil/archive/v2.2.1/ddcutil-2.2.1.tar.gz",
    }
    FEED = {"forge": "github", "endpoint": "tags", "owner": "rockowitz", "repo": "ddcutil"}

    def propose(self, tags):
        opener = fake_opener(
            {
                "https://api.github.com/repos/rockowitz/ddcutil/releases?per_page=100": b"[]",
                "https://api.github.com/repos/rockowitz/ddcutil/tags?per_page=100":
                    json.dumps([{"name": t} for t in tags]).encode(),
            }
        )
        return forge_proposal("ddcutil", self.ENTRY, self.FEED, opener=opener)

    def test_a_newer_release_in_the_same_major_is_an_update(self):
        p = self.propose(["v2.3.0", "v2.2.1"])
        self.assertEqual((p["kind"], p["latest"]), ("update", "2.3.0"))

    def test_crossing_a_major_is_review_only(self):
        # A major can move a soname and break every consumer in the graph.
        p = self.propose(["v3.0.0", "v2.2.1"])
        self.assertEqual((p["kind"], p["latest"]), ("review", "3.0.0"))

    def test_the_newest_in_major_wins_even_when_a_major_also_exists(self):
        p = self.propose(["v3.0.0", "v2.4.0", "v2.3.0", "v2.2.1"])
        self.assertEqual((p["kind"], p["latest"]), ("update", "2.4.0"))

    def test_prereleases_are_never_proposed(self):
        p = self.propose(["v2.3.0-rc1", "v2.2.1"])
        self.assertIsNone(p["latest"])

    def test_a_numbered_prerelease_is_not_proposed_when_the_lock_opts_in(self):
        # Weston #1503: 16.0.92 is the rc of 16.0, spelled with no marker.
        # The lock carries "prerelease_micro": 90, so the rc is excluded and
        # nothing newer than the locked 16.0.2 remains to propose.
        entry = dict(self.ENTRY, version="16.0.2", prerelease_micro=90)
        opener = fake_opener(
            {
                "https://api.github.com/repos/rockowitz/ddcutil/releases?per_page=100":
                    json.dumps([{"tag_name": "v16.0.92"}, {"tag_name": "v16.0.2"}]).encode(),
                "https://api.github.com/repos/rockowitz/ddcutil/tags?per_page=100":
                    json.dumps([{"name": t} for t in ("v16.0.92", "v16.0.2")]).encode(),
            }
        )
        p = forge_proposal("weston", entry, self.FEED, opener=opener)
        self.assertIsNone(p["latest"])

    def test_a_final_still_wins_over_a_numbered_prerelease_when_opted_in(self):
        entry = dict(self.ENTRY, version="16.0.2", prerelease_micro=90)
        opener = fake_opener(
            {
                "https://api.github.com/repos/rockowitz/ddcutil/releases?per_page=100":
                    json.dumps([{"tag_name": "v16.1.0"}, {"tag_name": "v16.0.92"},
                                {"tag_name": "v16.0.2"}]).encode(),
                "https://api.github.com/repos/rockowitz/ddcutil/tags?per_page=100":
                    json.dumps([{"name": t} for t in ("v16.1.0", "v16.0.92", "v16.0.2")]).encode(),
            }
        )
        p = forge_proposal("weston", entry, self.FEED, opener=opener)
        self.assertEqual((p["kind"], p["latest"]), ("update", "16.1.0"))

    def test_a_large_micro_stays_proposable_without_the_opt_in(self):
        # The floor is per-lock on purpose: libdrm 2.4.134 is a stable with a
        # large micro, and a lock without "prerelease_micro" must not start
        # treating its stables as release candidates.
        p = self.propose(["v2.4.134", "v2.2.1"])
        self.assertEqual((p["kind"], p["latest"]), ("update", "2.4.134"))

    def test_nothing_newer_proposes_nothing(self):
        p = self.propose(["v2.2.1", "v2.1.0"])
        self.assertIsNone(p["latest"])
        self.assertNotIn("kind", p)

    def test_an_unreachable_forge_is_reported_and_not_fatal(self):
        def broken(request, timeout=None):
            raise OSError("connection reset")

        p = forge_proposal("ddcutil", self.ENTRY, self.FEED, opener=broken)
        self.assertIn("error", p)
        self.assertIn("ddcutil", p["error"])

    def test_a_cut_off_forge_answer_is_reported_and_not_fatal(self):
        def cut_off(request, timeout=None):
            raise http.client.IncompleteRead(b"[", 1000)

        p = forge_proposal("ddcutil", self.ENTRY, self.FEED, opener=cut_off)
        self.assertIn("error", p)
        self.assertIn("IncompleteRead", p["error"])

    def test_a_suffixed_lock_is_compared_by_its_numeric_prefix(self):
        # 2.13b171 is a build after 2.13, a ^git snapshot comes after its
        # base, and an rc comes before its final. version_key alone reads
        # every suffixed lock as older than any release sharing its major.
        cases = [
            ("2.13b171", "2.13", False),
            ("2.13b171", "2.12", False),
            ("2.13b171", "2.14", True),
            ("1.1.1^20251205git3ded00c", "1.1.1", False),
            ("1.1.1^20251205git3ded00c", "1.1.2", True),
            ("4.25.0rc1", "4.25.0", True),
            ("1.0~rc2", "1.0", True),
            ("1.0~rc2", "0.9", False),
            ("2.2.1", "2.2.10", True),
            ("2.2.1", "2.2.1", False),
        ]
        for current, candidate, expected in cases:
            with self.subTest(current=current, candidate=candidate):
                self.assertIs(newer(candidate, current), expected)

    def test_a_post_release_lock_is_not_moved_back_to_its_base(self):
        entry = dict(self.ENTRY, version="2.13b171")
        opener = fake_opener(
            {
                "https://api.github.com/repos/rockowitz/ddcutil/releases?per_page=100":
                    json.dumps([{"tag_name": "v2.13b171"}, {"tag_name": "v2.13"},
                                {"tag_name": "v2.12"}]).encode(),
            }
        )
        p = forge_proposal("stix-fonts", entry, self.FEED, opener=opener)
        self.assertIsNone(p["latest"])


class ForgeEntryRewriteTests(unittest.TestCase):
    def test_every_url_field_moves_together(self):
        entry = {
            "name": "ddcutil",
            "version": "2.2.1",
            "url": "https://github.com/rockowitz/ddcutil/archive/v2.2.1/ddcutil-2.2.1.tar.gz",
            "filename": "ddcutil-2.2.1.tar.gz",
            "sha512": "old" * 10,
            "fallback_urls": [
                "https://src.fedoraproject.org/repo/pkgs/rpms/ddcutil/"
                "ddcutil-2.2.1.tar.gz/sha512/" + "old" * 10 + "/ddcutil-2.2.1.tar.gz"
            ],
        }
        updated = forge_planned_entry(entry, "2.3.0", "new" * 10)
        self.assertEqual(updated["version"], "2.3.0")
        self.assertEqual(updated["sha512"], "new" * 10)
        # The v-prefixed tag moves in the same substitution as the bare version.
        self.assertIn("/archive/v2.3.0/", updated["url"])
        self.assertEqual(updated["filename"], "ddcutil-2.3.0.tar.gz")
        self.assertEqual(updated["fallback_urls"], [])

    def test_the_signature_url_moves_with_the_version(self):
        # cryptopp verifies a detached .sig beside its release asset; the old
        # release's signature cannot verify the new tarball.
        base = "https://github.com/cryptopp-modern/cryptopp-modern/releases/download"
        entry = {
            "name": "cryptopp",
            "version": "2026.10.0",
            "url": f"{base}/2026.10.0/cryptopp-modern-2026.10.0.tar.gz",
            "filename": "cryptopp-modern-2026.10.0.tar.gz",
            "sha512": "a" * 128,
            "signature_url": f"{base}/2026.10.0/cryptopp-modern-2026.10.0.tar.gz.sig",
            "gpg_key": "packages/cryptopp/gpgkey.gpg",
        }
        updated = forge_planned_entry(entry, "2026.11.0", "b" * 128)
        self.assertEqual(updated["signature_url"],
                         f"{base}/2026.11.0/cryptopp-modern-2026.11.0.tar.gz.sig")
        self.assertEqual(updated["url"], f"{base}/2026.11.0/cryptopp-modern-2026.11.0.tar.gz")
        # The key is the project's, not the release's: it does not move.
        self.assertEqual(updated["gpg_key"], entry["gpg_key"])

    def test_a_version_absent_from_the_url_refuses_to_substitute(self):
        # Substituting nothing would write a new version beside an old tarball.
        entry = {
            "name": "odd",
            "version": "1.0",
            "url": "https://example.invalid/odd/latest.tar.gz",
            "sha512": "x" * 8,
        }
        with self.assertRaises(ValueError):
            forge_planned_entry(entry, "1.1", "y" * 8)

    def test_a_new_version_with_the_old_digest_refuses_to_relabel(self):
        # The archive endpoint ignores the file name, so swapping the version
        # there leaves the pinned commit, and the digest, as they were.
        commit = "3f371a2fd2e8b7ba3c0793381e1a1df0d561f961"
        entry = {
            "name": "antiword",
            "version": "0.37",
            "url": f"https://github.com/grobian/antiword/archive/{commit}/antiword-0.37.tar.gz",
            "filename": "antiword-0.37.tar.gz",
            "sha512": "A" * 128,
        }
        with self.assertRaisesRegex(ValueError, "same bytes"):
            forge_planned_entry(entry, "0.38.1", "a" * 128)

    def test_swap_version_handles_strings_and_lists(self):
        self.assertEqual(swap_version("a-1.0", "1.0", "2.0"), "a-2.0")
        self.assertEqual(swap_version(["a-1.0", "b-1.0"], "1.0", "2.0"), ["a-2.0", "b-2.0"])

    def test_swap_version_replaces_only_the_whole_version(self):
        # 1.0 inside 1.0.1, and 238 inside a hex digest, are not the version.
        self.assertEqual(swap_version("a-1.0.1/a-1.0.tar", "1.0", "1.1"), "a-1.0.1/a-1.1.tar")
        self.assertEqual(swap_version("f238a/libgudev-238.tar.xz", "238", "239"),
                         "f238a/libgudev-239.tar.xz")
        self.assertEqual(swap_version("librist-v0.2.11.tar.gz", "0.2.11", "0.2.20"),
                         "librist-v0.2.20.tar.gz")
        self.assertEqual(swap_version("libmediainfo/26.05/libmediainfo_26.05.tar.xz",
                                      "26.05", "26.10"),
                         "libmediainfo/26.10/libmediainfo_26.10.tar.xz")


class ForgeLabelTests(unittest.TestCase):
    def test_labels_name_the_project_for_a_report(self):
        self.assertEqual(
            forge_label({"forge": "github", "owner": "o", "repo": "r"}),
            "github.com/o/r",
        )
        self.assertEqual(
            forge_label({"forge": "gitlab", "host": "h", "path": "a/b"}),
            "h/a/b",
        )


GTK3_LOOKASIDE = {
    "name": "gtk3",
    "version": "3.24.51",
    "url": "https://src.fedoraproject.org/repo/pkgs/rpms/gtk3/gtk-3.24.51.tar.xz/"
    "sha512/" + "e" * 128 + "/gtk-3.24.51.tar.xz",
    "filename": "gtk-3.24.51.tar.xz",
    "sha512": "e" * 128,
    "feed": "https://download.gnome.org/sources/gtk/3.24/gtk-3.24.51.tar.xz",
}
GTK_CACHE = [4, {}, {"gtk": ["3.24.51", "3.24.52", "4.24.1"]}, {}]
GTK_CACHE_URL = "https://download.gnome.org/sources/gtk/cache.json"


def lookaside_tree(tmp: str, entry: dict, spec_version: str) -> Path:
    """A scratch tree with one lookaside lock, its recipe and the ratchet."""
    root = Path(tmp)
    (root / "config").mkdir()
    (root / "config" / "upstream-sources.json").write_text(
        json.dumps({"packages": [entry]}, indent=2) + "\n"
    )
    (root / "config" / "fedora-primary-sources.txt").write_text(
        f"# header\n{entry['name']}\nzzz-other\n"
    )
    package = root / "packages" / entry["name"]
    package.mkdir(parents=True)
    (package / f"{entry['name']}.spec").write_text(
        f"Version:        {spec_version}\nRelease:        3%{{?dist}}\n"
    )
    (package / "sources").write_text(f"SHA512 ({entry['filename']}) = {entry['sha512']}\n")
    return root


class ExplicitGnomeFeedTests(unittest.TestCase):
    """An explicit GNOME feed reaches modules not named like their package."""

    def test_the_explicit_module_is_polled_not_the_package_name(self) -> None:
        found = candidates({"gtk3": dict(GTK3_LOOKASIDE)})
        self.assertEqual(found[0][2], {"forge": "gnome", "module": "gtk"})

    def test_a_full_run_reports_the_in_cycle_release_for_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = lookaside_tree(tmp, dict(GTK3_LOOKASIDE), "3.24.51")
            opener = fake_opener({GTK_CACHE_URL: json.dumps(GTK_CACHE).encode()})
            proposals = plan(root, None, opener=opener)
        self.assertEqual(len(proposals), 1)
        # In-cycle (3.24.52), not the 4.x cycle, and never a "final": there is
        # no GNOME primary for apply() to rewrite.
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(proposals[0]["latest"], "3.24.52")
        self.assertIn("--package", proposals[0]["reason"])

    def test_a_package_run_relocks_to_the_explicit_module(self) -> None:
        import hashlib

        payload = b"a plausible gtk 3 tarball"
        expected = hashlib.sha512(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = lookaside_tree(tmp, dict(GTK3_LOOKASIDE), "3.24.51")
            opener = fake_opener(
                {
                    GTK_CACHE_URL: json.dumps(GTK_CACHE).encode(),
                    "https://download.gnome.org/sources/gtk/3.24/gtk-3.24.52.tar.xz": payload,
                }
            )
            proposals = plan(root, "gtk3", opener=opener)
            self.assertEqual(proposals[0]["kind"], "relock")
            self.assertEqual(proposals[0]["module"], "gtk")
            apply(root, proposals[0], opener=opener)
            written = json.loads((root / "config" / "upstream-sources.json").read_text())[
                "packages"
            ][0]
            ratchet = (root / "config" / "fedora-primary-sources.txt").read_text()
            spec = (root / "packages" / "gtk3" / "gtk3.spec").read_text()
        self.assertEqual(
            written["url"], "https://download.gnome.org/sources/gtk/3.24/gtk-3.24.52.tar.xz"
        )
        self.assertEqual(written["sha512"], expected)
        self.assertNotIn("feed", written)
        self.assertEqual(written["fallback_urls"], [])
        # validate.py fails on a stale ratchet entry; the relock retires it.
        self.assertEqual(ratchet, "# header\nzzz-other\n")
        self.assertIn("Version:        3.24.52", spec)
        self.assertIn("Release:        1%{?dist}", spec)


class ExplicitForgeRelockTests(unittest.TestCase):
    """--package moves a lookaside lock onto the forge its explicit feed names."""

    ENTRY = {
        "name": "srt",
        "version": "1.5.7",
        "url": "https://src.fedoraproject.org/repo/pkgs/rpms/srt/srt-1.5.7.tar.gz/"
        "sha512/" + "8" * 128 + "/srt-1.5.7.tar.gz",
        "filename": "srt-1.5.7.tar.gz",
        "sha512": "8" * 128,
        "feed": "https://github.com/Haivision/srt/archive/v1.5.7/srt-1.5.7.tar.gz",
    }

    def test_relock_moves_the_primary_to_the_feed(self) -> None:
        import hashlib

        payload = b"a plausible srt tarball"
        expected = hashlib.sha512(payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = lookaside_tree(tmp, dict(self.ENTRY), "1.5.7")
            opener = fake_opener(
                {"https://github.com/Haivision/srt/archive/v1.5.8/srt-1.5.8.tar.gz": payload}
            )
            apply(
                root,
                {"name": "srt", "latest": "1.5.8", "kind": "relock",
                 "module": "github.com/Haivision/srt"},
                opener=opener,
            )
            written = json.loads((root / "config" / "upstream-sources.json").read_text())[
                "packages"
            ][0]
            ratchet = (root / "config" / "fedora-primary-sources.txt").read_text()
            manifest = (root / "packages" / "srt" / "sources").read_text()
        self.assertEqual(
            written["url"], "https://github.com/Haivision/srt/archive/v1.5.8/srt-1.5.8.tar.gz"
        )
        self.assertEqual(written["filename"], "srt-1.5.8.tar.gz")
        self.assertEqual(written["sha512"], expected)
        self.assertNotIn("feed", written)
        self.assertEqual(written["fallback_urls"], [])
        self.assertEqual(ratchet, "# header\nzzz-other\n")
        self.assertEqual(manifest, f"SHA512 (srt-1.5.8.tar.gz) = {expected}\n")

    def test_a_feed_without_the_locked_version_is_refused(self) -> None:
        # Substitution is the only template a forge feed has; a feed that does
        # not carry the locked version cannot be bumped by it.
        entry = dict(self.ENTRY, feed="https://github.com/Haivision/srt/archive/master.tar.gz")
        with tempfile.TemporaryDirectory() as tmp:
            root = lookaside_tree(tmp, entry, "1.5.7")
            opener = fake_opener(
                {"https://github.com/Haivision/srt/archive/master.tar.gz": b"x"}
            )
            with self.assertRaises(ValueError):
                apply(
                    root,
                    {"name": "srt", "latest": "1.5.8", "kind": "relock",
                     "module": "github.com/Haivision/srt"},
                    opener=opener,
                )
            # Nothing was written: the lock, recipe and ratchet are untouched.
            written = json.loads((root / "config" / "upstream-sources.json").read_text())
            self.assertEqual(written["packages"][0], entry)
            self.assertIn("srt\n", (root / "config" / "fedora-primary-sources.txt").read_text())


ANITYA_URL = "https://release-monitoring.org/api/v2/versions/?project_id=1764"


class AnityaFeedTests(unittest.TestCase):
    """release-monitoring.org reaches upstreams that publish only a listing."""

    ENTRY = {
        "name": "libX11",
        "version": "1.8.12",
        "url": "https://src.fedoraproject.org/repo/pkgs/rpms/libX11/libX11-1.8.12.tar.xz/"
        "sha512/" + "a" * 128 + "/libX11-1.8.12.tar.xz",
        "filename": "libX11-1.8.12.tar.xz",
        "sha512": "a" * 128,
        "feed": "https://release-monitoring.org/project/1764",
    }

    def test_reads_stable_versions_once_each(self) -> None:
        opener = fake_opener(
            {ANITYA_URL: json.dumps(
                {"latest_version": "1.8.13", "stable_versions": ["1.8.13", "1.8.12", "1.8.12"]}
            ).encode()}
        )
        self.assertEqual(anitya_versions({"forge": "anitya", "id": "1764"}, opener=opener),
                         ["1.8.13", "1.8.12"])

    def test_a_response_without_a_version_list_is_an_error(self) -> None:
        opener = fake_opener({ANITYA_URL: json.dumps({"error": "nope"}).encode()})
        with self.assertRaises(ValueError):
            anitya_versions({"forge": "anitya", "id": "1764"}, opener=opener)

    def test_an_anitya_feed_is_review_only_even_for_a_package_run(self) -> None:
        # Anitya names versions, not a download, so there is nothing to relock to.
        opener = fake_opener(
            {ANITYA_URL: json.dumps({"stable_versions": ["1.8.13", "1.8.12"]}).encode()}
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = lookaside_tree(tmp, dict(self.ENTRY), "1.8.12")
            for only in (None, "libX11"):
                with self.subTest(only=only):
                    proposals = plan(root, only, opener=opener)
                    self.assertEqual(len(proposals), 1)
                    self.assertEqual(proposals[0]["kind"], "review")
                    self.assertEqual(proposals[0]["latest"], "1.8.13")
                    self.assertEqual(proposals[0]["module"], "release-monitoring.org/project/1764")

    def test_an_unreachable_anitya_project_is_reported_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = lookaside_tree(tmp, dict(self.ENTRY), "1.8.12")
            proposals = plan(root, None, opener=fake_opener({}))
        self.assertEqual(len(proposals), 1)
        self.assertIn("error", proposals[0])


GBM_PIN = {
    "schema": 1,
    "source": {
        "name": "gnome-build-meta",
        "url": "https://gitlab.gnome.org/GNOME/gnome-build-meta.git",
        "release_tag": "51.0",
        "release_commit": "a" * 40,
    },
    "element_path": {"project_conf": "project.conf", "root": "elements"},
    "factory_alias": {},
    "mapping": {
        "gjs": "sdk/gjs.bst",
        "pango": "sdk/pango.bst",
        "gtk4": "sdk/gtk.bst",
        "gdm": "core/gdm.bst",
    },
}


def gbm_fixture(tmp: str, elements: dict[str, str]) -> Path:
    """A gnome-build-meta tree whose elements ship one tarball each.

    `elements` maps an element path under elements/ to the tarball url as
    gbm spells it, through the gnome_downloads alias. The tree is no git
    checkout, so load_gnome_stable() names it after its directory: 51.1.
    """
    tree = Path(tmp) / "51.1"
    (tree / "include").mkdir(parents=True)
    (tree / "include" / "aliases.yml").write_text(
        "aliases:\n  gnome_downloads: https://download.gnome.org/sources/\n"
    )
    for path, url in elements.items():
        element = tree / "elements" / path
        element.parent.mkdir(parents=True, exist_ok=True)
        element.write_text(
            f"kind: meson\nsources:\n- kind: tar\n  url: {url}\n  ref: {'0' * 64}\n"
        )
    return tree


def gnome_tree(tmp: str, locks: list[tuple[str, str, str]]) -> Path:
    """A factory tree with one GNOME-primary lock per (name, module, version)."""
    root = Path(tmp) / "factory"
    (root / "config").mkdir(parents=True)
    packages = []
    for name, module, version in locks:
        tarball = tarball_version(version)
        packages.append({
            "name": name,
            "version": version,
            "url": f"https://download.gnome.org/sources/{module}/"
            f"{release_cycle(tarball)}/{module}-{tarball}.tar.xz",
            "filename": f"{module}-{tarball}.tar.xz",
            "sha512": "d" * 128,
        })
    (root / "config" / "upstream-sources.json").write_text(
        json.dumps({"packages": packages}, indent=2) + "\n"
    )
    (root / "config" / "gnome-build-meta.json").write_text(json.dumps(GBM_PIN))
    return root


def cache_opener(caches: dict[str, list[str]]):
    return fake_opener({
        f"https://download.gnome.org/sources/{module}/cache.json":
            json.dumps([4, {}, {module: versions}, {}]).encode()
        for module, versions in caches.items()
    })


# GNOME 51.1 as gnome-build-meta defines it, trimmed to the cases below.
GBM_51 = {
    "sdk/gjs.bst": "gnome_downloads:gjs/1.90/gjs-1.90.0.tar.xz",
    "sdk/pango.bst": "gnome_downloads:pango/1.58/pango-1.58.2.tar.xz",
    "sdk/gtk.bst": "gnome_downloads:gtk/4.24/gtk-4.24.1.tar.xz",
    "sdk/gcr.bst": "gnome_downloads:gcr/4.4/gcr-4.4.1.tar.xz",
    "core/gdm.bst": "gnome_downloads:gdm/51/gdm-51.1.tar.xz",
}


class GnomeStableReleaseTests(unittest.TestCase):
    """GNOME's newest stable release is gnome-build-meta's highest plain tag."""

    TAGS = ["49.10", "49.9", "49-branchpoint", "49.alpha.1", "50.6", "51.0", "51.1",
            "52.alpha", "52.beta", "52.rc", "sam/openqa-s3-test"]

    def test_tag_selection_ignores_alpha_beta_and_rc(self) -> None:
        self.assertEqual(newest_gbm_tag(self.TAGS), "51.1")
        self.assertEqual(newest_gbm_tag(["51.1", "52.alpha", "52.beta", "52.rc"]), "51.1")
        # Numeric, not lexical: 49.10 is newer than 49.9.
        self.assertEqual(newest_gbm_tag(["49.9", "49.10", "50.alpha"]), "49.10")
        self.assertIsNone(newest_gbm_tag(["52.alpha", "52.beta"]))

    def test_ls_remote_listing_is_parsed_into_tag_names(self) -> None:
        listing = "".join(f"{'0' * 40}\trefs/tags/{tag}\n" for tag in self.TAGS)
        calls = []

        def run(argv, **_):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr="")

        self.assertEqual(gbm_tags("https://example.invalid/gbm.git", run=run), self.TAGS)
        self.assertEqual(calls[0][:4], ["git", "ls-remote", "--tags", "--refs"])

    def test_without_a_tree_the_newest_stable_tag_is_cloned_shallowly(self) -> None:
        calls = []

        def run(argv, **_):
            calls.append(argv)
            if "ls-remote" in argv:
                listing = "".join(f"{'0' * 40}\trefs/tags/{t}\n" for t in self.TAGS)
                return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr="")
            if "clone" in argv:
                (Path(argv[-1]) / "elements").mkdir(parents=True)
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            root = gnome_tree(tmp, [])
            with contextlib.redirect_stdout(io.StringIO()):
                stable = load_gnome_stable(root, None, Path(tmp), run=run)
        self.assertEqual(stable.release, "51.1")
        clone = next(argv for argv in calls if "clone" in argv)
        self.assertIn("--depth", clone)
        self.assertEqual(clone[clone.index("--branch") + 1], "51.1")

    def test_a_supplied_tree_is_used_without_the_network(self) -> None:
        def run(argv, **_):
            raise AssertionError(f"no git call expected, got {argv}")

        with tempfile.TemporaryDirectory() as tmp:
            root = gnome_tree(tmp, [])
            tree = gbm_fixture(tmp, GBM_51)
            with contextlib.redirect_stdout(io.StringIO()):
                stable = load_gnome_stable(root, tree, Path(tmp), run=run)
            self.assertEqual(stable.version("gjs", "gjs"), "1.90.0")

    def test_a_checkout_at_a_development_tag_is_refused(self) -> None:
        def run(argv, **_):
            return subprocess.CompletedProcess(argv, 0, stdout="52.beta\n", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            (tree / ".git").mkdir()
            with self.assertRaises(ValueError):
                checkout_release(tree, run=run)


class GnomeStablePlanTests(unittest.TestCase):
    """GNOME locks follow the series GNOME's newest stable release ships."""

    def plan_with_gbm(self, tmp, locks, caches, only=None, cycle=None):
        root = gnome_tree(tmp, locks)
        tree = gbm_fixture(tmp, GBM_51)
        return plan(
            root, only, opener=cache_opener(caches), cycle=cycle,
            gnome_stable=lambda: GnomeStable(tree, "51.1", GBM_PIN),
        )

    def test_gjs_moves_off_the_development_series_gnome_left_behind(self) -> None:
        # gjs was imported mid-cycle at 1.89.2 and stayed there after 1.90.0
        # and 1.90.1 shipped: GNOME 51.1 ships 1.90.x, so the lock moves to
        # that series' newest final, past the 1.89.90 beta.
        with tempfile.TemporaryDirectory() as tmp:
            proposals = self.plan_with_gbm(
                tmp, [("gjs", "gjs", "1.89.2")],
                {"gjs": ["1.88.0", "1.89.1", "1.89.2", "1.89.90", "1.90.0", "1.90.1"]},
            )
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "stable")
        self.assertEqual(proposals[0]["current"], "1.89.2")
        self.assertEqual(proposals[0]["latest"], "1.90.1")

    def test_gjs_stable_move_is_applied_by_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = gnome_tree(tmp, [("gjs", "gjs", "1.89.2")])
            tree = gbm_fixture(tmp, GBM_51)
            code, applied, out, _ = run_main_with_gbm(
                root, tree, {"gjs": ["1.89.2", "1.89.90", "1.90.0", "1.90.1"]}
            )
        self.assertEqual(code, 0)
        self.assertEqual(applied, [("gjs", "1.90.1")])
        self.assertIn("gjs: 1.89.2 -> 1.90.1 (GNOME 51.1 ships the 1.90 series)", out)

    def test_pango_stays_on_the_series_gnome_ships_not_its_development_line(self) -> None:
        # 1.90 is pango's development line toward 2.0; GNOME 51.1 ships 1.58.
        with tempfile.TemporaryDirectory() as tmp:
            proposals = self.plan_with_gbm(
                tmp, [("pango", "pango", "1.58.2")],
                {"pango": CycleScopeTests.PANGO},
            )
        for proposal in proposals:
            self.assertNotIn(proposal.get("kind"), ("final", "stable", "update", "relock"))
        self.assertEqual([p["kind"] for p in proposals], ["note"])

    def test_a_lock_ahead_of_gnome_takes_point_releases_never_a_newer_series(self) -> None:
        # A human moved gtk4 to 4.26 with --cycle; GNOME 51.1 still ships
        # 4.24. The lock is never frozen: 4.26.1 is applied as an in-cycle
        # final. 4.27.0 is a series GNOME does not ship, so it is never taken,
        # and nothing moves the lock back to 4.24.
        with tempfile.TemporaryDirectory() as tmp:
            proposals = self.plan_with_gbm(
                tmp, [("gtk4", "gtk", "4.26.0")],
                {"gtk": ["4.24.0", "4.24.1", "4.26.0", "4.26.1", "4.27.0"]},
            )
        self.assertEqual(
            [(p["kind"], p["latest"]) for p in proposals],
            [("note", None), ("final", "4.26.1")],
        )
        self.assertIn("ahead of GNOME 51.1", proposals[0]["reason"])
        self.assertNotIn("4.27.0", [p["latest"] for p in proposals])

    def test_an_in_series_point_release_is_still_final(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proposals = self.plan_with_gbm(
                tmp, [("gtk4", "gtk", "4.24.0")],
                {"gtk": ["4.24.0", "4.24.1", "4.25.1"]},
            )
        self.assertEqual([(p["kind"], p["latest"]) for p in proposals], [("final", "4.24.1")])

    def test_an_unmapped_app_scheme_module_moves_across_majors_never_to_a_beta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proposals = self.plan_with_gbm(
                tmp, [("decibels", "decibels", "50.2")],
                {"decibels": ["50.1", "50.2", "51.alpha", "51.0", "51.1", "52.alpha", "52.beta"]},
            )
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "stable")
        self.assertEqual(proposals[0]["latest"], "51.1")

    def test_an_unmapped_library_scheme_module_is_still_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proposals = self.plan_with_gbm(
                tmp, [("libfoo", "libfoo", "2.4.1")],
                {"libfoo": ["2.4.0", "2.4.1", "2.5.1", "2.6.0"]},
            )
        self.assertEqual([(p["kind"], p["latest"]) for p in proposals], [("review", "2.6.0")])

    def test_an_element_on_another_library_major_is_another_api(self) -> None:
        # gbm builds gcr 4.x; the gcr3 lock is the 3.x API, not its predecessor.
        with tempfile.TemporaryDirectory() as tmp:
            proposals = self.plan_with_gbm(
                tmp, [("gcr3", "gcr", "3.41.2")],
                {"gcr": ["3.41.2", "4.4.0", "4.4.1"]},
            )
        self.assertEqual([(p["kind"], p["latest"]) for p in proposals], [("review", "4.4.1")])

    def test_a_review_only_package_is_still_not_applied(self) -> None:
        from tools.bump_gate import REVIEW_ONLY

        with tempfile.TemporaryDirectory() as tmp:
            root = gnome_tree(tmp, [("gdm", "gdm", "50.2")])
            (root / REVIEW_ONLY).write_text("# runs as root\ngdm\n")
            tree = gbm_fixture(tmp, GBM_51)
            code, applied, _, err = run_main_with_gbm(
                root, tree, {"gdm": ["50.2", "51.0", "51.1"]}
            )
        self.assertEqual(code, 0)
        self.assertEqual(applied, [])
        self.assertIn("needs review  gdm: 50.2 -> 51.1", err)
        self.assertIn(REVIEW_ONLY, err)

    def test_an_unavailable_gbm_falls_back_to_review(self) -> None:
        def unavailable():
            raise ValueError("git ls-remote: could not resolve host")

        with tempfile.TemporaryDirectory() as tmp:
            root = gnome_tree(tmp, [("gjs", "gjs", "1.89.2")])
            proposals = plan(
                root, None, opener=cache_opener({"gjs": ["1.89.2", "1.90.0", "1.90.1"]}),
                gnome_stable=unavailable,
            )
        self.assertEqual(
            [(p.get("kind"), p["name"]) for p in proposals],
            [(None, "gnome-build-meta"), ("review", "gjs")],
        )

    def test_an_explicit_cycle_never_reads_gbm(self) -> None:
        def unexpected():
            raise AssertionError("--cycle is the manual override")

        with tempfile.TemporaryDirectory() as tmp:
            root = gnome_tree(tmp, [("gjs", "gjs", "1.89.2")])
            proposals = plan(
                root, None, opener=cache_opener({"gjs": ["1.89.2", "1.90.0", "1.90.1"]}),
                cycle="1.90", gnome_stable=unexpected,
            )
        self.assertEqual([(p["kind"], p["latest"]) for p in proposals], [("final", "1.90.1")])


def run_main_with_gbm(root: Path, tree: Path, caches: dict[str, list[str]]):
    """main() --apply end to end on a fixture gbm tree, with no network.

    cache.json comes from `caches`; apply() is mocked, so what main() would
    write is returned as (name, version) pairs.
    """
    from unittest import mock

    from tools import upstream_bump

    out, err = io.StringIO(), io.StringIO()
    argv = ["upstream_bump.py", "--apply", "--root", str(root), "--gbm-dir", str(tree)]
    with mock.patch.object(sys, "argv", argv), \
            mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch.object(upstream_bump, "releases",
                              side_effect=lambda module, opener=None: caches[module]), \
            mock.patch.object(upstream_bump, "apply", return_value={}) as applied, \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        os.environ.pop("GITHUB_OUTPUT", None)
        out.reconfigure = lambda **_: None
        code = upstream_bump.main()
    moved = [(c.args[1]["name"], c.args[1]["latest"]) for c in applied.call_args_list]
    return code, moved, out.getvalue(), err.getvalue()


MESA_ANITYA_URL = "https://release-monitoring.org/api/v2/versions/?project_id=1970"


def explicit_feed_tree(tmp: str, entry: dict) -> Path:
    """A scratch tree with one lock on a project download, its recipe and manifest."""
    root = Path(tmp)
    (root / "config").mkdir()
    (root / "config" / "upstream-sources.json").write_text(
        json.dumps({"packages": [entry]}, indent=2) + "\n"
    )
    package = root / "packages" / entry["name"]
    package.mkdir(parents=True)
    (package / f"{entry['name']}.spec").write_text(
        f"Version:        {entry['version']}\nRelease:        2%{{?dist}}\n"
    )
    (package / "sources").write_text(f"SHA512 ({entry['filename']}) = {entry['sha512']}\n")
    return root


class FallbackRewriteTests(unittest.TestCase):
    def test_forge_keeps_same_bytes_and_drops_changed_fedora_urls(self) -> None:
        entry = {
            "name": "mesa",
            "version": "26.2.1",
            "url": "https://archive.mesa3d.org/mesa-26.2.1.tar.xz",
            "sha512": "a" * 128,
            "fallback_urls": [
                "https://src.fedoraproject.org/repo/pkgs/rpms/mesa/mesa-26.2.1.tar.xz/"
                + "b" * 32 + "/mesa-26.2.1.tar.xz",
                "https://mirror.example/mesa-26.2.1.tar.xz",
            ],
        }
        self.assertEqual(forge_planned_entry(entry, "26.2.1", entry["sha512"])["fallback_urls"],
                         entry["fallback_urls"])
        self.assertEqual(forge_planned_entry(entry, "26.2.6", "c" * 128)["fallback_urls"],
                         ["https://mirror.example/mesa-26.2.6.tar.xz"])
        self.assertEqual(forge_planned_entry(entry, "26.2.1", "c" * 128)["fallback_urls"],
                         [entry["fallback_urls"][1]])


class ExplicitFeedMoveTests(unittest.TestCase):
    """A same-major release read from an explicit feed moves the lock's own primary.

    The daily run used to report every one of these as "the new bytes must be
    ingested through the primary first" -- mesa 26.2.1 -> 26.2.6, gstreamer
    1.28.6 -> 1.28.9, bluez 5.87 -> 5.88 -- although the primary was the
    project's own download and only needed the version swapped.
    """

    MESA = {
        "name": "mesa",
        "version": "26.2.1",
        "url": "https://archive.mesa3d.org/mesa-26.2.1.tar.xz",
        "filename": "mesa-26.2.1.tar.xz",
        "sha512": "a" * 128,
        "feed": "https://release-monitoring.org/project/1970",
        "fallback_urls": [
            "https://src.fedoraproject.org/repo/pkgs/rpms/mesa/mesa-26.2.1.tar.xz/"
            "sha512/" + "a" * 128 + "/mesa-26.2.1.tar.xz",
            # A legacy md5 lookaside pin, filed with no algorithm segment: its
            # hash cannot be substituted.
            "https://src.fedoraproject.org/repo/pkgs/rpms/mesa/mesa-26.2.1.tar.xz/"
            + "b" * 32 + "/mesa-26.2.1.tar.xz",
        ],
    }

    def anitya(self, versions, project="1970"):
        url = f"https://release-monitoring.org/api/v2/versions/?project_id={project}"
        return {url: json.dumps({"stable_versions": versions}).encode()}

    def test_mesa_same_series_release_is_applied_with_a_derived_url_and_digest(self) -> None:
        tarball = b"mesa 26.2.6 bytes"
        new_url = "https://archive.mesa3d.org/mesa-26.2.6.tar.xz"
        opener = fake_opener({**self.anitya(["27.0.0", "26.2.6", "26.2.1"]), new_url: tarball})
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, dict(self.MESA))
            proposals = plan(root, None, opener=opener)
            self.assertEqual([(p["kind"], p["latest"]) for p in proposals],
                             [("update", "26.2.6")])
            updated = apply(root, proposals[0], opener=opener)
            written = json.loads((root / "config" / "upstream-sources.json").read_text())
            spec = (root / "packages" / "mesa" / "mesa.spec").read_text()
            manifest = (root / "packages" / "mesa" / "sources").read_text()
        digest = hashlib.sha512(tarball).hexdigest()
        self.assertEqual(written["packages"][0], updated)
        self.assertEqual(updated["url"], new_url)
        self.assertEqual(updated["filename"], "mesa-26.2.6.tar.xz")
        self.assertEqual(updated["version"], "26.2.6")
        self.assertEqual(updated["sha512"], digest)
        # The feed stays, but Fedora has not been verified to have these bytes.
        self.assertEqual(updated["feed"], self.MESA["feed"])
        self.assertEqual(updated["fallback_urls"], [])
        self.assertIn("Version:        26.2.6", spec)
        self.assertIn("Release:        1%{?dist}", spec)
        self.assertEqual(manifest, f"SHA512 (mesa-26.2.6.tar.xz) = {digest}\n")

    def test_verified_fallback_uses_dist_git_name(self) -> None:
        tarball = b"mesa 26.2.6 bytes"
        digest = hashlib.sha512(tarball).hexdigest()
        primary = "https://archive.mesa3d.org/mesa-26.2.6.tar.xz"
        fallback = (
            "https://src.fedoraproject.org/repo/pkgs/rpms/mesa-upstream/"
            f"mesa-26.2.6.tar.xz/sha512/{digest}/mesa-26.2.6.tar.xz"
        )
        entry = {**self.MESA, "dist_git_name": "mesa-upstream"}
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, entry)
            updated = apply(root, {"name": "mesa", "latest": "26.2.6"},
                            opener=fake_opener({primary: tarball, fallback: tarball}))
        self.assertEqual(updated["fallback_urls"], [fallback])

    def test_a_cross_major_release_is_still_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, dict(self.MESA))
            proposals = plan(root, None, opener=fake_opener(self.anitya(["27.0.0", "26.2.1"])))
        self.assertEqual([(p["kind"], p["latest"]) for p in proposals], [("review", "27.0.0")])

    def test_a_primary_without_its_version_gets_its_own_reason(self) -> None:
        entry = {**self.MESA, "url": "https://archive.mesa3d.org/mesa-latest.tar.xz",
                 "filename": "mesa-latest.tar.xz"}
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, entry)
            proposals = plan(root, None, opener=fake_opener(self.anitya(["26.2.6", "26.2.1"])))
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(
            proposals[0]["reason"],
            "the primary https://archive.mesa3d.org/mesa-latest.tar.xz does not carry "
            "the version 26.2.1, so no 26.2.6 download can be derived from it",
        )

    def test_a_content_addressed_primary_gets_its_own_reason(self) -> None:
        # PyPI files each release under its own blake2b path.
        url = ("https://files.pythonhosted.org/packages/38/61/"
               "0b9ae6399dd4a58d8c1b1dc5a27d6f2808023d0b5dd3104bb99f45a33ff6/"
               "argcomplete-3.6.3.tar.gz")
        entry = {"name": "python-argcomplete", "version": "3.6.3", "url": url,
                 "filename": "argcomplete-3.6.3.tar.gz", "sha512": "e" * 128,
                 "feed": "https://release-monitoring.org/project/1970"}
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, entry)
            proposals = plan(root, None, opener=fake_opener(self.anitya(["3.7.2", "3.6.3"])))
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertIn("filed under a content hash", proposals[0]["reason"])

    def test_a_lookaside_primary_is_never_derived_and_says_why(self) -> None:
        entry = dict(AnityaFeedTests.ENTRY)
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, entry)
            proposals = plan(root, None,
                             opener=fake_opener(self.anitya(["1.8.13", "1.8.12"], "1764")))
            with self.assertRaises(ValueError):
                apply(root, {"name": "libX11", "kind": "update", "latest": "1.8.13"},
                      opener=fake_opener({}))
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertIn("Fedora's lookaside", proposals[0]["reason"])
        self.assertIn("names no download", proposals[0]["reason"])

    def test_a_derived_url_that_is_not_served_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, dict(self.MESA))
            with self.assertRaisesRegex(ValueError, "mesa-26.2.6.tar.xz"):
                apply(root, {"name": "mesa", "kind": "update", "latest": "26.2.6"},
                      opener=fake_opener({}))

    def test_a_review_only_package_is_still_not_applied(self) -> None:
        import contextlib
        from unittest import mock

        from tools import upstream_bump
        from tools.bump_gate import REVIEW_ONLY

        # The boot chain: grub2 is on the real list, so the gate refuses it too.
        self.assertIn("grub2", load_review_only(ROOT))
        grub = {
            "name": "grub2",
            "version": "2.12",
            "url": "https://ftp.gnu.org/gnu/grub/grub-2.12.tar.xz",
            "filename": "grub-2.12.tar.xz",
            "sha512": "c" * 128,
            "feed": "https://release-monitoring.org/project/1257",
        }
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, grub)
            (root / REVIEW_ONLY).write_text("grub2\n")
            argv = ["upstream_bump.py", "--apply", "--root", str(root)]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.dict(os.environ, {}, clear=False), \
                    mock.patch.object(upstream_bump, "anitya_versions",
                                      return_value=["2.16", "2.12"]), \
                    mock.patch.object(upstream_bump, "apply") as applied, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                os.environ.pop("GITHUB_OUTPUT", None)
                out.reconfigure = lambda **_: None
                code = upstream_bump.main()
        self.assertEqual(code, 0)
        applied.assert_not_called()
        self.assertIn("needs review  grub2: 2.12 -> 2.16", err.getvalue())
        self.assertIn(REVIEW_ONLY, err.getvalue())

    def test_a_generated_source_with_an_anitya_feed_is_review_only(self) -> None:
        entry = {
            "name": "noopenh264",
            "version": "2.6.0",
            "filename": "noopenh264-2.6.0.tar.gz",
            "feed": "https://release-monitoring.org/project/386644",
            "sha512": "a" * 128,
            "generate": {"script": "tools/generated_sources.py"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = explicit_feed_tree(tmp, entry)
            proposals = plan(root, None, opener=fake_opener(self.anitya(["2.7.0", "2.6.0"], "386644")))
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["kind"], "review")
        self.assertEqual(proposals[0]["latest"], "2.7.0")
        self.assertIn("update the generator inputs", proposals[0]["reason"])
