"""Tests for bundled-library vulnerability reporting (#1765)."""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import io
import json
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import yaml

from tools import generated_sources
from tools import generated_vulns as module
from tools.generated_vulns import (
    BREW_RUBY_VERSION_MEMBER,
    COVERED_SOURCES,
    OSV_BATCH_URL,
    brew_ruby_version,
    covered_packages,
    decide,
    extract_dependencies,
    fixed_versions,
    is_unmaintained,
    main,
    merged_affected,
    osv_query_batch,
    previous_state,
    query_osv,
    render,
    scan,
)
from tools.package_inventory import load_source_locks

ROOT = Path(__file__).resolve().parent.parent

SAMPLE_LOCK = """\
version = 3

[[package]]
name = "oo7-workspace"
version = "0.7.0"

[[package]]
name = "zbus"
version = "5.19.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

[[package]]
name = "zvariant"
version = "5.15.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
"""

LOCKS = {
    "oo7": {"version": "0.7.0~beta^1.e91b98a", "generate": {}},
    "tealdeer": {"version": "1.9.1", "generate": {}},
    "brew-tarball": {"version": "7.0.11", "generate": {}},
    "gpm": {"version": "1.20.7", "generate": {}},
    "plain": {"version": "1.0", "url": "https://example.invalid/plain.tar.gz"},
}


def make_tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def make_tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FakeResponse:
    def __init__(self, document):
        self.document = document

    def __enter__(self):
        return io.StringIO(json.dumps(self.document))

    def __exit__(self, *args):
        return False


def fake_osv_opener(batch_map: dict[tuple[str, str, str], list[str]], vulns: dict[str, dict], calls=None):
    """Route OSV querybatch and vuln detail requests to in-memory fixtures."""
    def opener(request, timeout=30):
        if calls is not None:
            calls.append(request.full_url)
        if request.full_url == OSV_BATCH_URL:
            payload = json.loads(request.data.decode("utf-8"))
            results = []
            for query in payload["queries"]:
                pkg = query["package"]
                key = (pkg["ecosystem"], pkg["name"], query["version"])
                ids = batch_map.get(key, [])
                results.append({"vulns": [{"id": vid, "modified": "2027-01-01T00:00:00Z"} for vid in ids]} if ids else {})
            return FakeResponse({"results": results})
        vuln_id = request.full_url.rsplit("/", 1)[-1]
        if vuln_id not in vulns:
            raise OSError(f"unexpected vuln lookup {vuln_id}")
        return FakeResponse(vulns[vuln_id])
    return opener


class OsvQueryTests(unittest.TestCase):
    def test_hit_returns_advisory_with_aliases_and_fixed_versions(self):
        deps = [
            {"name": "zbus", "version": "5.19.0", "ecosystem": "crates.io"},
            {"name": "ruby", "version": "4.0.9", "ecosystem": "Bitnami"},
        ]
        opener = fake_osv_opener(
            {
                ("crates.io", "zbus", "5.19.0"): ["RUSTSEC-2026-0740"],
                ("Bitnami", "ruby", "4.0.9"): ["BIT-ruby-2026-132825"],
            },
            {
                "RUSTSEC-2026-0740": {
                    "id": "RUSTSEC-2026-0740",
                    "summary": "D-Bus DoS",
                    "aliases": ["GHSA-v9rf-3vmw-55xv"],
                    "affected": [{
                        "package": {"name": "zbus", "ecosystem": "crates.io"},
                        "ranges": [{"type": "SEMVER", "events": [
                            {"introduced": "0"}, {"fixed": "5.19.2"}, {"fixed": "6.10.0"},
                        ]}],
                        "database_specific": {"categories": ["denial-of-service"]},
                    }],
                },
                "BIT-ruby-2026-132825": {
                    "id": "BIT-ruby-2026-132825",
                    "aliases": ["CVE-2026-132825", "GHSA-34m4-m9fh-gqp5"],
                    "affected": [{
                        "package": {"name": "ruby", "ecosystem": "Bitnami"},
                        "ranges": [{"type": "SEMVER", "events": [
                            {"introduced": "4.0.0"}, {"fixed": "4.0.10"},
                        ]}],
                    }],
                },
            },
        )
        findings = query_osv(deps, opener=opener)
        self.assertEqual(len(findings), 2)
        self.assertEqual(findings[0]["library"], "ruby")
        self.assertEqual(findings[0]["id"], "BIT-ruby-2026-132825")
        self.assertEqual(findings[0]["fixed"], ["4.0.10"])
        self.assertEqual(findings[0]["aliases"], ["CVE-2026-132825", "GHSA-34m4-m9fh-gqp5"])
        self.assertEqual(findings[1]["library"], "zbus")
        self.assertEqual(findings[1]["fixed"], ["5.19.2", "6.10.0"])

    def test_clean_result_returns_no_findings(self):
        deps = [{"name": "ruby", "version": "4.0.10", "ecosystem": "Bitnami"}]
        opener = fake_osv_opener({}, {})
        self.assertEqual(query_osv(deps, opener=opener), [])
        self.assertEqual(query_osv([], opener=opener), [])

    def test_unmaintained_advisories_are_left_out(self):
        deps = [
            {"name": "zvariant", "version": "5.15.1", "ecosystem": "crates.io"},
            {"name": "fxhash", "version": "0.2.1", "ecosystem": "crates.io"},
        ]
        opener = fake_osv_opener(
            {
                ("crates.io", "zvariant", "5.15.1"): ["RUSTSEC-2026-0370", "RUSTSEC-2026-0741"],
                ("crates.io", "fxhash", "0.2.1"): ["RUSTSEC-2025-0057"],
            },
            {
                "RUSTSEC-2026-0370": {
                    "id": "RUSTSEC-2026-0370",
                    "summary": "zvariant is unmaintained",
                    "affected": [{
                        "package": {"name": "zvariant", "ecosystem": "crates.io"},
                        "database_specific": {"informational": "unmaintained"},
                    }],
                },
                "RUSTSEC-2026-0741": {
                    "id": "RUSTSEC-2026-0741",
                    "summary": "Real flaw",
                    "affected": [{
                        "package": {"name": "zvariant", "ecosystem": "crates.io"},
                        "ranges": [{"type": "SEMVER", "events": [{"fixed": "5.15.2"}]}],
                        "database_specific": {},
                    }],
                },
                "RUSTSEC-2025-0057": {
                    "id": "RUSTSEC-2025-0057",
                    "database_specific": {"informational": "unmaintained"},
                },
            },
        )
        findings = query_osv(deps, opener=opener)
        self.assertEqual([item["id"] for item in findings], ["RUSTSEC-2026-0741"])
        self.assertTrue(is_unmaintained({"database_specific": {"informational": "unmaintained"}}))
        self.assertFalse(is_unmaintained({"affected": []}))
        self.assertEqual(fixed_versions({"affected": []}, "x", "crates.io"), [])

    def test_osv_batch_chunks_and_paginates_and_caches_vulns(self):
        calls = []

        def opener(request, timeout=30):
            calls.append(request.full_url)
            if request.full_url == OSV_BATCH_URL:
                payload = json.loads(request.data.decode("utf-8"))
                results = []
                for query in payload["queries"]:
                    if query.get("page_token") == "page-2":
                        results.append({"vulns": [{"id": "V-2"}]})
                    else:
                        results.append({"vulns": [{"id": "V-1"}], "next_page_token": "page-2"})
                return FakeResponse({"results": results})
            vid = request.full_url.rsplit("/", 1)[-1]
            return FakeResponse({"id": vid, "affected": []})

        deps = [
            {"name": "a", "version": "1.0.0", "ecosystem": "crates.io"},
            {"name": "b", "version": "1.0.0", "ecosystem": "crates.io"},
        ]
        cache = {}
        with mock.patch.object(module, "OSV_BATCH_SIZE", 1):
            findings = query_osv(deps, opener=opener, cache=cache)
        self.assertEqual([(f["library"], f["id"]) for f in findings], [
            ("a", "V-1"), ("a", "V-2"), ("b", "V-1"), ("b", "V-2"),
        ])
        # Each unique vulnerability ID is fetched only once into the shared cache.
        vuln_calls = [url for url in calls if "/v1/vulns/" in url]
        self.assertEqual(len(vuln_calls), 2)

    def test_merges_aliased_rustsec_and_ghsa_for_same_library_and_version(self):
        deps = [
            {"name": "rustls", "version": "0.22.4", "ecosystem": "crates.io"},
            {"name": "zbus", "version": "5.19.0", "ecosystem": "crates.io"},
            {"name": "zvariant", "version": "5.15.1", "ecosystem": "crates.io"},
        ]
        opener = fake_osv_opener(
            {
                ("crates.io", "rustls", "0.22.4"): ["GHSA-c8m5-c952-6cm4", "RUSTSEC-2026-0346"],
                ("crates.io", "zbus", "5.19.0"): ["RUSTSEC-2026-0740"],
                ("crates.io", "zvariant", "5.15.1"): ["RUSTSEC-2026-0741"],
            },
            {
                "GHSA-c8m5-c952-6cm4": {
                    "id": "GHSA-c8m5-c952-6cm4",
                    "summary": "Rustls GHSA summary",
                    "aliases": ["CVE-2026-123609", "RUSTSEC-2026-0346"],
                    "affected": [{
                        "package": {"name": "rustls", "ecosystem": "crates.io"},
                        "ranges": [{"type": "SEMVER", "events": [
                            {"fixed": "0.23.46"}, {"fixed": "0.24.0-dev.2"},
                        ]}],
                    }],
                },
                "RUSTSEC-2026-0346": {
                    "id": "RUSTSEC-2026-0346",
                    "summary": "Rustls RUSTSEC summary",
                    "aliases": ["CVE-2026-123609", "GHSA-c8m5-c952-6cm4"],
                    "affected": [{
                        "package": {"name": "rustls", "ecosystem": "crates.io"},
                        "ranges": [{"type": "SEMVER", "events": [{"fixed": "0.23.46"}]}],
                    }],
                },
                "RUSTSEC-2026-0740": {
                    "id": "RUSTSEC-2026-0740",
                    "aliases": ["GHSA-v9rf-3vmw-55xv"],
                    "affected": [{
                        "package": {"name": "zbus", "ecosystem": "crates.io"},
                        "ranges": [{"type": "SEMVER", "events": [{"fixed": "5.19.2"}]}],
                    }],
                },
                "RUSTSEC-2026-0741": {
                    "id": "RUSTSEC-2026-0741",
                    "aliases": ["GHSA-v9rf-3vmw-55xv"],
                    "affected": [{
                        "package": {"name": "zvariant", "ecosystem": "crates.io"},
                        "ranges": [{"type": "SEMVER", "events": [{"fixed": "5.15.2"}]}],
                    }],
                },
            },
        )
        findings = query_osv(deps, opener=opener)
        self.assertEqual([(f["library"], f["id"]) for f in findings], [
            ("rustls", "RUSTSEC-2026-0346"),
            ("zbus", "RUSTSEC-2026-0740"),
            ("zvariant", "RUSTSEC-2026-0741"),
        ])
        rustls = findings[0]
        self.assertEqual(rustls["aliases"], ["CVE-2026-123609", "GHSA-c8m5-c952-6cm4"])
        self.assertEqual(rustls["fixed"], ["0.23.46", "0.24.0-dev.2"])
        self.assertEqual(rustls["summary"], "Rustls RUSTSEC summary")

    def test_merges_transitive_aliases_regardless_of_order(self):
        deps = [{"name": "rsa", "version": "0.9.10", "ecosystem": "crates.io"}]
        opener = fake_osv_opener(
            {("crates.io", "rsa", "0.9.10"): ["GHSA-a", "GHSA-b", "RUSTSEC-2023-0071"]},
            {
                "GHSA-a": {"id": "GHSA-a", "aliases": ["CVE-2023-49092"], "affected": []},
                "GHSA-b": {"id": "GHSA-b", "aliases": ["GHSA-c"], "affected": []},
                "RUSTSEC-2023-0071": {
                    "id": "RUSTSEC-2023-0071",
                    "aliases": ["CVE-2023-49092", "GHSA-c"],
                    "affected": [],
                },
            },
        )
        findings = query_osv(deps, opener=opener)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["id"], "RUSTSEC-2023-0071")
        self.assertEqual(findings[0]["aliases"], ["CVE-2023-49092", "GHSA-a", "GHSA-b", "GHSA-c"])

    def test_osv_failures_raise_instead_of_looking_clean(self):
        deps = [{"name": "zbus", "version": "5.19.0", "ecosystem": "crates.io"}]

        def failing_opener(request, timeout=30):
            raise OSError("osv unreachable")

        with self.assertRaises(OSError):
            osv_query_batch(deps, opener=failing_opener)

        # Mismatched batch length or malformed payload must raise ValueError.
        with self.assertRaises(ValueError):
            osv_query_batch(deps, opener=lambda req, timeout=30: FakeResponse({"results": []}))
        with self.assertRaises(ValueError):
            osv_query_batch(deps, opener=lambda req, timeout=30: FakeResponse({"results": ["bad"]}))
        with self.assertRaises(ValueError):
            osv_query_batch(deps, opener=lambda req, timeout=30: FakeResponse("not-a-dict"))
        with self.assertRaises(ValueError):
            query_osv(
                deps,
                opener=lambda req, timeout=30: (
                    FakeResponse({"results": [{"vulns": [{"id": "V-1"}]}]})
                    if req.full_url == OSV_BATCH_URL
                    else FakeResponse(["bad"])
                ),
            )


class BrewRubyExtractionTests(unittest.TestCase):
    def test_reads_portable_ruby_version_via_zstandard_module(self):
        raw_tar = make_tar_bytes({BREW_RUBY_VERSION_MEMBER: b"4.0.9\n"})

        class FakeDecompressor:
            def stream_reader(self, bio):
                return io.BytesIO(bio.read())

        fake_mod = types.SimpleNamespace(ZstdDecompressor=FakeDecompressor)
        with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": fake_mod}):
            self.assertEqual(brew_ruby_version(raw_tar), "4.0.9")

    def test_reads_portable_ruby_version_via_zstd_cli_fallback(self):
        raw_tar = make_tar_bytes({BREW_RUBY_VERSION_MEMBER: b"4.0.10\n"})
        with tempfile.TemporaryDirectory() as directory:
            fake_zstd = Path(directory) / "zstd"
            fake_zstd.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(open(sys.argv[2], 'rb').read())\n")
            fake_zstd.chmod(0o755)
            with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": None}), \
                 mock.patch.dict("os.environ", {"PATH": directory}):
                self.assertEqual(brew_ruby_version(raw_tar), "4.0.10")

    def test_reads_portable_ruby_version_via_stdlib_compression_zstd(self):
        raw_tar = make_tar_bytes({BREW_RUBY_VERSION_MEMBER: b"4.0.11\n"})
        fake_zstd = types.SimpleNamespace(open=lambda bio, mode="rb": io.BytesIO(bio.read()))
        fake_compression = types.SimpleNamespace(zstd=fake_zstd)
        with mock.patch.dict(sys.modules, {"compression": fake_compression, "compression.zstd": fake_zstd}):
            self.assertEqual(brew_ruby_version(raw_tar), "4.0.11")

    def test_missing_or_failing_zstd_and_missing_member_fail_closed(self):
        empty_tar = make_tar_bytes({"other/file": b"x"})
        empty_ver_tar = make_tar_bytes({BREW_RUBY_VERSION_MEMBER: b"   \n"})

        class FakeDecompressor:
            def stream_reader(self, bio):
                return io.BytesIO(bio.read())

        fake_mod = types.SimpleNamespace(ZstdDecompressor=FakeDecompressor)
        with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": fake_mod}):
            with self.assertRaisesRegex(RuntimeError, "archive lacks"):
                brew_ruby_version(empty_tar)
            with self.assertRaisesRegex(RuntimeError, "is empty"):
                brew_ruby_version(empty_ver_tar)

        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": None}), \
                 mock.patch.dict("os.environ", {"PATH": directory}):
                with self.assertRaisesRegex(RuntimeError, "cannot decompress zstd"):
                    brew_ruby_version(b"not-zstd")
            bad_zstd = Path(directory) / "zstd"
            bad_zstd.write_text("#!/bin/sh\necho corrupt >&2\nexit 1\n")
            bad_zstd.chmod(0o755)
            with mock.patch.dict(sys.modules, {"compression": None, "compression.zstd": None, "zstandard": None}), \
                 mock.patch.dict("os.environ", {"PATH": directory}):
                with self.assertRaisesRegex(RuntimeError, "zstd decompression failed: corrupt"):
                    brew_ruby_version(b"not-zstd")


class DependencyReaderTests(unittest.TestCase):
    def test_extract_dependencies_reads_cargo_lock_and_skips_workspace_root(self):
        with mock.patch.dict(module.CARGO_LOCK_READERS, {"oo7": lambda package_dir: SAMPLE_LOCK}):
            deps = extract_dependencies("oo7", Path("/unused"))
        self.assertEqual(deps, [
            {"name": "zbus", "version": "5.19.0", "ecosystem": "crates.io"},
            {"name": "zvariant", "version": "5.15.1", "ecosystem": "crates.io"},
        ])

    def test_extract_dependencies_reads_brew_tarball_ruby(self):
        with mock.patch.object(module, "_brew_tarball_fetch", return_value=b"zst"), \
             mock.patch.object(module, "brew_ruby_version", return_value="4.0.9"):
            deps = extract_dependencies("brew-tarball", Path("/unused"))
        self.assertEqual(deps, [{"name": "ruby", "version": "4.0.9", "ecosystem": "Bitnami"}])

    def test_cargo_lock_reader_verifies_sha512_pin(self):
        archive = make_tar_gz_bytes({"kanata-1.0.0/Cargo.lock": SAMPLE_LOCK.encode()})
        pin = hashlib.sha512(archive).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            pkg_dir = Path(directory)
            (pkg_dir / "kanata.spec").write_text("Name: kanata\nVersion: 1.0.0\n")
            with mock.patch.dict("tools.generated_sources_vendored.KANATA_INPUT_SHA512", {"1.0.0": pin}), \
                 mock.patch("tools.generated_sources_vendored._fetch", return_value=archive):
                self.assertEqual(generated_sources._kanata_cargo_lock(pkg_dir), SAMPLE_LOCK)
            with mock.patch.dict("tools.generated_sources_vendored.KANATA_INPUT_SHA512", {"1.0.0": "0" * 128}), \
                 mock.patch("tools.generated_sources_vendored._fetch", return_value=archive):
                with self.assertRaisesRegex(RuntimeError, "input archive mismatch"):
                    generated_sources._kanata_cargo_lock(pkg_dir)

    def test_oo7_cargo_lock_and_generate_apply_recipe_patches(self):
        commit = "e91b98a7235a4971c6cbb7f0533034afc8a8f618"
        crate_payload = make_tar_gz_bytes({"zbus-6.12.0/src/lib.rs": b"//"})
        crate_sha = hashlib.sha256(crate_payload).hexdigest()
        released_lock = (
            'version = 3\n\n'
            '[[package]]\nname = "zbus"\nversion = "5.19.0"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
            f'checksum = "{"0" * 64}"\n'
        )
        patched_lock = (
            'version = 3\n\n'
            '[[package]]\nname = "zbus"\nversion = "6.12.0"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
            f'checksum = "{crate_sha}"\n'
        )
        patch_text = "".join(
            difflib.unified_diff(
                released_lock.splitlines(keepends=True),
                patched_lock.splitlines(keepends=True),
                fromfile="a/Cargo.lock",
                tofile="b/Cargo.lock",
            )
        )
        archive = make_tar_gz_bytes({f"oo7-{commit}/Cargo.lock": released_lock.encode()})
        pin = hashlib.sha512(archive).hexdigest()
        crate_url = "https://static.crates.io/crates/zbus/zbus-6.12.0.crate"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pkg_dir = root / "oo7"
            out_dir = root / "out"
            pkg_dir.mkdir()
            out_dir.mkdir()
            (pkg_dir / "oo7.spec").write_text(
                f"%global commit {commit}\n"
                "Name: oo7\n"
                "Version: 0.7.0~beta^1.%{shortcommit}\n"
                "Patch: 0005-security-updates.patch\n"
            )
            (pkg_dir / "0005-security-updates.patch").write_text(patch_text)

            def fake_fetch(url):
                if url == crate_url:
                    return crate_payload
                return archive

            with mock.patch.dict("tools.generated_sources_vendored.OO7_INPUT_SHA512", {commit: pin}), \
                 mock.patch("tools.generated_sources_vendored._fetch", side_effect=fake_fetch):
                lock_text = generated_sources._oo7_cargo_lock(pkg_dir)
                target = generated_sources.generate("oo7", pkg_dir, out_dir)
            self.assertIn('version = "6.12.0"', lock_text)
            self.assertNotIn('version = "5.19.0"', lock_text)
            with tarfile.open(target) as generated:
                self.assertEqual(
                    generated.extractfile(f"oo7-{commit}/Cargo.lock").read().decode(),
                    released_lock,
                )
                self.assertIn(f"oo7-{commit}/vendor/zbus-6.12.0/src/lib.rs", generated.getnames())


class ScanAndLifecycleTests(unittest.TestCase):
    def test_scan_classifies_hit_clean_and_osv_failure(self):
        def reader(name, package_dir):
            if name == "oo7":
                return [{"name": "zbus", "version": "5.19.0", "ecosystem": "crates.io"}]
            if name == "tealdeer":
                return [{"name": "clap", "version": "4.5.0", "ecosystem": "crates.io"}]
            if name == "brew-tarball":
                return [{"name": "ruby", "version": "4.0.9", "ecosystem": "Bitnami"}]
            raise AssertionError(name)

        def osv_lookup(deps):
            if deps[0]["name"] == "zbus":
                return [{
                    "library": "zbus",
                    "version": "5.19.0",
                    "ecosystem": "crates.io",
                    "id": "RUSTSEC-2026-0740",
                    "aliases": ["GHSA-v9rf-3vmw-55xv"],
                    "fixed": ["5.19.2"],
                    "summary": "DoS",
                }]
            if deps[0]["name"] == "ruby":
                raise OSError("OSV returned 503")
            return []

        results = scan(LOCKS, Path("packages"), reader=reader, osv_lookup=osv_lookup)
        self.assertEqual(sorted(results), ["brew-tarball", "oo7", "tealdeer"])
        self.assertEqual(results["oo7"]["state"], "vulnerable")
        self.assertEqual(results["tealdeer"]["state"], "clean")
        self.assertEqual(results["brew-tarball"]["state"], "not_checked")
        self.assertIn("503", results["brew-tarball"]["error"])

        affected = merged_affected(results, {"brew-tarball": ["BIT-ruby-2026-132825"]})
        self.assertEqual(affected, {
            "brew-tarball": ["BIT-ruby-2026-132825"],
            "oo7": ["RUSTSEC-2026-0740"],
        })
        body = render(results, affected, "https://example.invalid/runs/1")
        self.assertIn("## Affected", body)
        self.assertIn("RUSTSEC-2026-0740", body)
        self.assertIn("GHSA-v9rf-3vmw-55xv", body)
        self.assertIn("found by an earlier run; this run could not check it", body)
        self.assertIn("## Not checked", body)
        self.assertIn("`brew-tarball`: OSV returned 503", body)
        self.assertIn("## Clean", body)
        self.assertIn("`tealdeer` (1)", body)
        self.assertNotIn("`brew-tarball` (0)", body)
        self.assertEqual(previous_state(body), affected)

    def test_decide_actions_and_never_closes_on_osv_failure(self):
        self.assertEqual(decide({}, {}, False, False), "none")
        self.assertEqual(decide({}, {}, True, False), "none")
        self.assertEqual(decide({"oo7": ["V1"]}, {}, False, False), "open")
        self.assertEqual(decide({"oo7": ["V1"]}, {"oo7": ["V1"]}, False, True), "update")
        self.assertEqual(decide({"oo7": ["V1", "V2"]}, {"oo7": ["V1"]}, False, True), "comment")
        self.assertEqual(decide({}, {"oo7": ["V1"]}, False, True), "close")
        # Any not_checked package blocks closing even when checked packages are clean.
        self.assertEqual(decide({}, {"oo7": ["V1"]}, True, True), "none")
        self.assertEqual(decide({"oo7": ["V1"]}, {"oo7": ["V1"]}, True, True), "none")
        # A brand-new advisory still comments even if another package failed OSV.
        self.assertEqual(decide({"oo7": ["V1", "V2"]}, {"oo7": ["V1"]}, True, True), "comment")

    def test_late_aliased_record_updates_without_spurious_comment(self):
        # Day 1 reported only the GHSA record; day 2 merges in RUSTSEC as primary.
        previous = {"gstreamer-plugins-rs": ["GHSA-c8m5-c952-6cm4"]}
        results = {
            "gstreamer-plugins-rs": {
                "shipped": "0.15.4",
                "state": "vulnerable",
                "checked_count": 10,
                "findings": [{
                    "library": "rustls",
                    "version": "0.22.4",
                    "ecosystem": "crates.io",
                    "id": "RUSTSEC-2026-0346",
                    "aliases": ["CVE-2026-123609", "GHSA-c8m5-c952-6cm4"],
                    "fixed": ["0.23.46"],
                    "summary": "Session Debug leak",
                }],
            },
        }
        affected = merged_affected(results, previous)
        self.assertEqual(affected, previous)
        self.assertEqual(decide(affected, previous, False, True), "update")

        # Day 1 reported only RUSTSEC; day 2 merges in GHSA as an alias.
        previous_rustsec = {"gstreamer-plugins-rs": ["RUSTSEC-2026-0346"]}
        affected_rustsec = merged_affected(results, previous_rustsec)
        self.assertEqual(affected_rustsec, previous_rustsec)
        self.assertEqual(decide(affected_rustsec, previous_rustsec, False, True), "update")

        # A new sibling-crate advisory sharing an alias with an already-active ID still comments.
        sibling_previous = {"oo7": ["RUSTSEC-2026-0740"]}
        sibling_results = {
            "oo7": {
                "shipped": "0.7.0",
                "state": "vulnerable",
                "checked_count": 2,
                "findings": [
                    {
                        "library": "zbus",
                        "version": "5.19.0",
                        "ecosystem": "crates.io",
                        "id": "RUSTSEC-2026-0740",
                        "aliases": ["GHSA-v9rf-3vmw-55xv", "RUSTSEC-2026-0741"],
                        "fixed": ["5.19.2"],
                        "summary": "zbus DoS",
                    },
                    {
                        "library": "zvariant",
                        "version": "5.15.1",
                        "ecosystem": "crates.io",
                        "id": "RUSTSEC-2026-0741",
                        "aliases": ["GHSA-v9rf-3vmw-55xv", "RUSTSEC-2026-0740"],
                        "fixed": ["5.15.2"],
                        "summary": "zvariant DoS",
                    },
                ],
            },
        }
        sibling_affected = merged_affected(sibling_results, sibling_previous)
        self.assertEqual(sibling_affected, {"oo7": ["RUSTSEC-2026-0740", "RUSTSEC-2026-0741"]})
        self.assertEqual(decide(sibling_affected, sibling_previous, False, True), "comment")

    def test_covered_packages_rejects_unknown_selection(self):
        self.assertEqual(covered_packages(LOCKS, ["oo7"]), ["oo7"])
        with self.assertRaisesRegex(ValueError, "not a covered generated source"):
            covered_packages(LOCKS, ["gpm"])


class MainTests(unittest.TestCase):
    def _write_config(self, root: Path) -> Path:
        config = root / "upstream-sources.json"
        config.write_text(json.dumps({"schema": 1, "packages": [
            {"name": "oo7", "version": "0.7.0", "filename": "o", "sha512": "0" * 128,
             "generate": {"script": "s", "input": "Cargo.lock", "method": "m"}},
            {"name": "tealdeer", "version": "1.9.1", "filename": "t", "sha512": "0" * 128,
             "generate": {"script": "s", "input": "Cargo.lock", "method": "m"}},
        ]}))
        return config

    def test_main_open_update_comment_close_and_osv_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self._write_config(root)
            body_path = root / "body.md"
            prev_path = root / "prev.md"

            # 1. Hit opens a tracking issue.
            hit = {
                "oo7": {"shipped": "0.7.0", "state": "vulnerable", "checked_count": 2, "findings": [{
                    "library": "zbus", "version": "5.19.0", "ecosystem": "crates.io",
                    "id": "RUSTSEC-2026-0740", "aliases": [], "fixed": ["5.19.2"], "summary": "DoS",
                }]},
                "tealdeer": {"shipped": "1.9.1", "state": "clean", "checked_count": 10, "findings": []},
            }
            with mock.patch.object(module, "scan", return_value=hit):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = main(["--config", str(config), "--run-url", "https://run/1", "--output", str(body_path)])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue().strip(), "open")
            prev_path.write_text(body_path.read_text())

            # 2. OSV failure shows as Not checked and never closes the open issue.
            failed = {
                "oo7": {"shipped": "0.7.0", "state": "not_checked", "checked_count": 0,
                        "findings": [], "error": "OSV down"},
                "tealdeer": {"shipped": "1.9.1", "state": "clean", "checked_count": 10, "findings": []},
            }
            with mock.patch.object(module, "scan", return_value=failed):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    main(["--config", str(config), "--previous", str(prev_path),
                          "--run-url", "https://run/2", "--output", str(body_path)])
            self.assertEqual(out.getvalue().strip(), "none")
            failed_body = body_path.read_text()
            self.assertIn("## Not checked", failed_body)
            self.assertIn("`oo7`: OSV down", failed_body)
            self.assertEqual(previous_state(failed_body), {"oo7": ["RUSTSEC-2026-0740"]})

            # 3. Clean run closes the open issue.
            clean = {
                "oo7": {"shipped": "0.7.0", "state": "clean", "checked_count": 2, "findings": []},
                "tealdeer": {"shipped": "1.9.1", "state": "clean", "checked_count": 10, "findings": []},
            }
            with mock.patch.object(module, "scan", return_value=clean):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    main(["--config", str(config), "--previous", str(prev_path),
                          "--run-url", "https://run/3", "--output", str(body_path)])
            self.assertEqual(out.getvalue().strip(), "close")
            self.assertNotIn("## Affected", body_path.read_text())
            self.assertIn("## Clean", body_path.read_text())

            # 4. Omitting --output prints the markdown report directly to stdout.
            with mock.patch.object(module, "scan", return_value=clean):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    main(["--config", str(config)])
            self.assertIn("## Clean", out.getvalue())


class InventoryAndWorkflowContractTests(unittest.TestCase):
    def test_every_cargo_lock_generated_source_and_brew_tarball_is_covered(self):
        locks = load_source_locks(ROOT / "config" / "upstream-sources.json")
        cargo_locks = {
            name for name, entry in locks.items()
            if "generate" in entry and "Cargo.lock" in entry["generate"].get("input", "")
        }
        self.assertTrue(cargo_locks, "expected Cargo.lock generated sources in upstream-sources.json")
        self.assertEqual(set(generated_sources.CARGO_LOCK_READERS), cargo_locks)
        self.assertIn("brew-tarball", locks)
        self.assertIn("brew-tarball", COVERED_SOURCES)

    def test_workflow_matches_generated_behind_schedule_and_permissions(self):
        behind = yaml.safe_load((ROOT / ".github" / "workflows" / "generated-behind.yml").read_text())
        vulns = yaml.safe_load((ROOT / ".github" / "workflows" / "generated-vulns.yml").read_text())
        behind_on = behind.get("on", behind.get(True))
        vulns_on = vulns.get("on", vulns.get(True))
        self.assertEqual(vulns_on["schedule"], behind_on["schedule"])
        self.assertIn("workflow_dispatch", vulns_on)
        self.assertEqual(vulns["permissions"], {"contents": "read"})
        job = vulns["jobs"]["report"]
        self.assertEqual(job["permissions"], {"contents": "read", "issues": "write"})
        self.assertIn("tools/generated_vulns.py", job["steps"][-1]["run"])


if __name__ == "__main__":
    unittest.main()
