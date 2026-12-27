"""Tests for tools/konflux_factory_repo.py (digest-pinned, cosign-verified factory sync)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import konflux_factory_repo as sync

ROOT = Path(__file__).resolve().parents[1]
LOAD_ACTION = ROOT / ".github" / "actions" / "load-factory-repo" / "action.yml"
KONFLUX_TOOLS_CONTAINERFILE = ROOT / "containers" / "konflux-tools" / "Containerfile"


def make_tar_gz(entries: dict[str, bytes | tuple[str, str]]) -> bytes:
    """Build a tar.gz blob. Values are bytes (file) or ('symlink'|'hardlink'|'fifo', target)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, spec in entries.items():
            info = tarfile.TarInfo(name=name)
            if isinstance(spec, bytes):
                info.size = len(spec)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(spec))
            else:
                kind, target = spec
                if kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = target
                    tar.addfile(info)
                elif kind == "hardlink":
                    info.type = tarfile.LNKTYPE
                    info.linkname = target
                    tar.addfile(info)
                elif kind == "fifo":
                    info.type = tarfile.FIFOTYPE
                    tar.addfile(info)
                else:
                    raise ValueError(kind)
    return buf.getvalue()


def sha256_digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


class FakeRegistry:
    """In-memory OCI registry served by fake cosign and oras executables."""

    def __init__(self, tmp: Path):
        self.root = tmp / "fake-registry"
        self.root.mkdir()
        self.manifests: dict[str, bytes] = {}
        self.blobs: dict[str, bytes] = {}
        self.tags: dict[str, str] = {}
        self.log_path = self.root / "calls.log"
        self.cosign_state = self.root / "cosign-state.json"
        self.oras_bin = self.root / "oras"
        self.cosign_bin = self.root / "cosign"
        self._write_bins()

    def add_image(self, repo: str, layers: list[bytes], *, tag: str | None = None) -> str:
        layer_descs = []
        for blob in layers:
            digest = sha256_digest(blob)
            self.blobs[f"{repo}@{digest}"] = blob
            layer_descs.append(
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": digest,
                    "size": len(blob),
                }
            )
        manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "layers": layer_descs,
            },
            sort_keys=True,
        ).encode()
        m_digest = sha256_digest(manifest)
        self.manifests[f"{repo}@{m_digest}"] = manifest
        if tag:
            self.tags[f"{repo}:{tag}"] = m_digest
        self._flush_store()
        return m_digest

    def add_index(self, repo: str, child_digest: str, *, tag: str | None = None) -> str:
        index = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": "sha256:" + "f" * 64,
                        "platform": {"os": "unknown", "architecture": "unknown"},
                        "annotations": {
                            "vnd.docker.reference.type": "attestation-manifest",
                        },
                    },
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": child_digest,
                        "platform": {"os": "linux", "architecture": "amd64"},
                    },
                ],
            },
            sort_keys=True,
        ).encode()
        idx_digest = sha256_digest(index)
        self.manifests[f"{repo}@{idx_digest}"] = index
        if tag:
            self.tags[f"{repo}:{tag}"] = idx_digest
        self._flush_store()
        return idx_digest

    def set_cosign_behavior(self, responses: list[dict]) -> None:
        self.cosign_state.write_text(json.dumps({"responses": responses, "index": 0}))

    def _flush_store(self) -> None:
        store = self.root / "store"
        store.mkdir(exist_ok=True)
        for key, data in self.manifests.items():
            name = hashlib.sha256(key.encode()).hexdigest()
            (store / f"manifest-{name}").write_bytes(data)
        for key, data in self.blobs.items():
            name = hashlib.sha256(key.encode()).hexdigest()
            (store / f"blob-{name}").write_bytes(data)
        (store / "tags.json").write_text(json.dumps(self.tags))

    def calls(self) -> list[list[str]]:
        if not self.log_path.is_file():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line]

    def _write_bins(self) -> None:
        self.set_cosign_behavior([{"code": 0, "stdout": "Verified OK\n", "stderr": ""}])
        self._flush_store()

        oras_script = f"""#!{sys.executable}
import hashlib, json, sys
from pathlib import Path

root = Path({str(self.root)!r})
store = root / "store"
with (root / "calls.log").open("a") as log:
    log.write(json.dumps(["oras", *sys.argv[1:]]) + "\\n")

args = sys.argv[1:]
if args[0] == "resolve":
    tags = json.loads((store / "tags.json").read_text())
    ref = args[1]
    if ref not in tags:
        print(f"not found: {{ref}}", file=sys.stderr)
        sys.exit(1)
    print(tags[ref])
elif args[:2] == ["manifest", "fetch"]:
    ref = args[2]
    path = store / ("manifest-" + hashlib.sha256(ref.encode()).hexdigest())
    if not path.is_file():
        print(f"manifest not found: {{ref}}", file=sys.stderr)
        sys.exit(1)
    sys.stdout.buffer.write(path.read_bytes())
elif args[:2] == ["blob", "fetch"]:
    assert args[2] == "--output"
    out, ref = Path(args[3]), args[4]
    path = store / ("blob-" + hashlib.sha256(ref.encode()).hexdigest())
    if not path.is_file():
        print(f"blob not found: {{ref}}", file=sys.stderr)
        sys.exit(1)
    out.write_bytes(path.read_bytes())
else:
    print(f"unexpected oras args: {{args}}", file=sys.stderr)
    sys.exit(2)
"""
        self.oras_bin.write_text(oras_script)
        self.oras_bin.chmod(0o755)

        cosign_script = f"""#!{sys.executable}
import json, sys
from pathlib import Path

root = Path({str(self.root)!r})
with (root / "calls.log").open("a") as log:
    log.write(json.dumps(["cosign", *sys.argv[1:]]) + "\\n")

state_path = root / "cosign-state.json"
state = json.loads(state_path.read_text())
responses = state["responses"]
idx = min(state["index"], len(responses) - 1)
resp = responses[idx]
state["index"] = state["index"] + 1
state_path.write_text(json.dumps(state))
if resp.get("stdout"):
    sys.stdout.write(resp["stdout"])
if resp.get("stderr"):
    sys.stderr.write(resp["stderr"])
sys.exit(resp.get("code", 0))
"""
        self.cosign_bin.write_text(cosign_script)
        self.cosign_bin.chmod(0o755)


class ParsingAndPolicyTests(unittest.TestCase):
    def test_parse_pinned_image_accepts_digest_refs_and_strips_tag(self):
        digest = "sha256:" + "a" * 64
        self.assertEqual(
            sync.parse_pinned_image(f"ghcr.io/projectbluefin/utah-packages@{digest}"),
            ("ghcr.io/projectbluefin/utah-packages", digest),
        )
        self.assertEqual(
            sync.parse_pinned_image(f"ghcr.io/projectbluefin/utah-packages:latest@{digest}"),
            ("ghcr.io/projectbluefin/utah-packages", digest),
        )
        self.assertEqual(
            sync.parse_pinned_image(f"localhost:5000/utah-packages:latest@{digest}"),
            ("localhost:5000/utah-packages", digest),
        )
        self.assertEqual(
            sync.parse_pinned_image(f"localhost:5000/utah-packages@{digest}"),
            ("localhost:5000/utah-packages", digest),
        )

    def test_parse_pinned_image_rejects_mutable_tags_and_bad_digests(self):
        for bad in (
            "",
            "ghcr.io/projectbluefin/utah-packages:latest",
            "ghcr.io/projectbluefin/utah-packages",
            "ghcr.io/projectbluefin/utah-packages@sha256:1234",
            "ghcr.io/projectbluefin/utah-packages@sha256:" + "A" * 64,
            "ghcr.io/projectbluefin/utah-packages@sha512:" + "a" * 128,
            "ghcr.io/projectbluefin/utah-packages@sha256:" + "a" * 64 + "@extra",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sync.parse_pinned_image(bad)

    def test_signer_identity_regexp_matches_load_factory_repo(self):
        self.assertEqual(
            sync.signer_identity_regexp("projectbluefin/utah-packages", "refs/heads/main"),
            "^https://github[.]com/projectbluefin/utah-packages/[.]github/workflows/"
            "(rebuild-rpms|publish-repository)[.]yml@refs/heads/main$",
        )
        self.assertEqual(
            sync.signer_identity_regexp("org.example/repo+1", "refs/heads/release.1"),
            "^https://github[.]com/org[.]example/repo\\+1/[.]github/workflows/"
            "(rebuild-rpms|publish-repository)[.]yml@refs/heads/release[.]1$",
        )
        for bad_ref in ("", "main", "refs/heads/main extra"):
            with self.subTest(bad_ref=bad_ref), self.assertRaises(ValueError):
                sync.signer_identity_regexp("projectbluefin/utah-packages", bad_ref)

    def test_cosign_pin_and_oidc_match_load_factory_repo_and_step_image(self):
        action = LOAD_ACTION.read_text()
        self.assertIn(sync.COSIGN_URL, action)
        self.assertIn(sync.COSIGN_SHA256, action)
        self.assertIn(sync.OIDC_ISSUER, action)

        containerfile = KONFLUX_TOOLS_CONTAINERFILE.read_text()
        self.assertIn(sync.COSIGN_URL, containerfile)
        self.assertIn(sync.COSIGN_SHA256, containerfile)

    def test_blob_fetch_timeout_scales_with_layer_size_and_bounds(self):
        for bad_or_small in (None, 0, -1, True, "3818394035", 50 * 1024 * 1024):
            with self.subTest(size=bad_or_small):
                self.assertEqual(
                    sync.blob_fetch_timeout(bad_or_small),  # type: ignore[arg-type]
                    sync.BLOB_FETCH_MIN_TIMEOUT_SECONDS,
                )

        # Current ~3.82 GB main factory layer scales well above the 30-minute floor.
        self.assertEqual(sync.blob_fetch_timeout(3_818_394_035), 3642)
        self.assertEqual(
            sync.blob_fetch_timeout(10**18),
            sync.BLOB_FETCH_MAX_TIMEOUT_SECONDS,
        )


class SyncFactoryRepoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.registry = FakeRegistry(self.tmp)
        self.repo = "ghcr.io/projectbluefin/utah-packages"
        self.output = self.tmp / "cache" / "factory"

    def _standard_layers(self, rpm_name: str = "demo-1.0-1.hum1.bfin.x86_64.rpm") -> list[bytes]:
        # Mirrors publish-repository.yml: repodata first, full repository second.
        layer1 = make_tar_gz({
            "repository/repodata/repomd.xml": b"<repomd>old</repomd>",
        })
        layer2 = make_tar_gz({
            "repository/repodata/repomd.xml": b"<repomd>current</repomd>",
            f"repository/{rpm_name}": b"fake-rpm-bytes",
            "etc/ignored.txt": b"outside repository must be skipped",
        })
        return [layer1, layer2]

    def test_verifies_signature_before_pulling_and_extracts_atomically(self):
        digest = self.registry.add_image(self.repo, self._standard_layers())
        pinned = f"{self.repo}@{digest}"
        digest_file = self.tmp / "result-digest"

        code = sync.main([
            "--image", f"{self.repo}:latest@{digest}",
            "--output", str(self.output),
            "--cosign", str(self.registry.cosign_bin),
            "--oras", str(self.registry.oras_bin),
            "--digest-file", str(digest_file),
        ])
        self.assertEqual(code, 0)
        self.assertTrue(self.output.is_symlink())
        self.assertEqual(
            os.readlink(self.output),
            f"factory-releases/{digest.removeprefix('sha256:')}",
        )
        self.assertEqual((self.output / "repodata" / "repomd.xml").read_bytes(), b"<repomd>current</repomd>")
        self.assertTrue((self.output / "demo-1.0-1.hum1.bfin.x86_64.rpm").is_file())
        self.assertFalse((self.output / "etc").exists())
        # Tekton results carry no trailing newline.
        self.assertEqual(digest_file.read_text(), pinned)

        calls = self.registry.calls()
        self.assertEqual(calls[0][0], "cosign")
        self.assertEqual(calls[0][1:3], ["verify", pinned])
        self.assertIn(sync.OIDC_ISSUER, calls[0])
        self.assertIn(sync.signer_identity_regexp(), calls[0])
        self.assertEqual(calls[1][:3], ["oras", "manifest", "fetch"])
        self.assertEqual(calls[1][3], pinned)

    def test_failed_cosign_verification_never_fetches_image(self):
        digest = self.registry.add_image(self.repo, self._standard_layers())
        self.registry.set_cosign_behavior([
            {"code": 1, "stderr": "Error: no signatures found"},
        ])

        with patch.object(sync.time, "sleep") as sleep_mock:
            with self.assertRaisesRegex(RuntimeError, "cosign verification failed"):
                sync.sync_factory_repo(
                    output=self.output,
                    image=f"{self.repo}@{digest}",
                    cosign_path=str(self.registry.cosign_bin),
                    oras=str(self.registry.oras_bin),
                )
        sleep_mock.assert_not_called()
        calls = self.registry.calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "cosign")
        self.assertFalse(self.output.exists())

    def test_transient_cosign_error_retries_and_succeeds(self):
        digest = self.registry.add_image(self.repo, self._standard_layers())
        self.registry.set_cosign_behavior([
            {"code": 1, "stderr": "503 Service Unavailable"},
            {"code": 0, "stdout": "Verified OK\n"},
        ])

        with patch.object(sync.time, "sleep") as sleep_mock:
            pinned, count = sync.sync_factory_repo(
                output=self.output,
                image=f"{self.repo}@{digest}",
                cosign_path=str(self.registry.cosign_bin),
                oras=str(self.registry.oras_bin),
            )
        sleep_mock.assert_called_once()
        self.assertEqual(pinned, f"{self.repo}@{digest}")
        self.assertEqual(count, 1)

    def test_resolve_tag_verifies_and_fetches_resolved_digest_only(self):
        digest = self.registry.add_image(self.repo, self._standard_layers(), tag="latest")
        pinned = f"{self.repo}@{digest}"

        got_ref, count = sync.sync_factory_repo(
            output=self.output,
            resolve_tag_ref=f"{self.repo}:latest",
            cosign_path=str(self.registry.cosign_bin),
            oras=str(self.registry.oras_bin),
        )
        self.assertEqual(got_ref, pinned)
        self.assertEqual(count, 1)

        calls = self.registry.calls()
        self.assertEqual(calls[0], ["oras", "resolve", f"{self.repo}:latest"])
        self.assertEqual(calls[1][0:3], ["cosign", "verify", pinned])
        self.assertEqual(calls[2], ["oras", "manifest", "fetch", pinned])

    def test_repeat_sync_of_same_verified_digest_skips_reextraction(self):
        digest = self.registry.add_image(self.repo, self._standard_layers())
        pinned = f"{self.repo}@{digest}"

        sync.sync_factory_repo(
            output=self.output,
            image=pinned,
            cosign_path=str(self.registry.cosign_bin),
            oras=str(self.registry.oras_bin),
        )
        first_count = len(self.registry.calls())

        sync.sync_factory_repo(
            output=self.output,
            image=pinned,
            cosign_path=str(self.registry.cosign_bin),
            oras=str(self.registry.oras_bin),
        )
        new_calls = self.registry.calls()[first_count:]
        # Still verifies the signature, but fetches neither manifest nor blobs again.
        self.assertEqual(len(new_calls), 1)
        self.assertEqual(new_calls[0][:3], ["cosign", "verify", pinned])

    def test_image_index_selects_linux_amd64_and_skips_attestations(self):
        child = self.registry.add_image(self.repo, self._standard_layers())
        index = self.registry.add_index(self.repo, child, tag="latest")

        pinned, count = sync.sync_factory_repo(
            output=self.output,
            resolve_tag_ref=f"{self.repo}:latest",
            cosign_path=str(self.registry.cosign_bin),
            oras=str(self.registry.oras_bin),
        )
        self.assertEqual(pinned, f"{self.repo}@{index}")
        self.assertEqual(count, 1)
        self.assertTrue((self.output / "demo-1.0-1.hum1.bfin.x86_64.rpm").is_file())

    def test_manifest_and_blob_digest_mismatches_fail_closed(self):
        digest = self.registry.add_image(self.repo, self._standard_layers())
        pinned = f"{self.repo}@{digest}"

        # Corrupt stored manifest bytes for that digest.
        self.registry.manifests[pinned] = b'{"tampered": true}'
        self.registry._flush_store()
        with self.assertRaisesRegex(RuntimeError, "manifest digest mismatch"):
            sync.sync_factory_repo(
                output=self.output,
                image=pinned,
                cosign_path=str(self.registry.cosign_bin),
                oras=str(self.registry.oras_bin),
            )
        self.assertFalse(self.output.exists())

        # Restore manifest, corrupt a layer blob instead.
        layers = self._standard_layers("good-1.rpm")
        digest2 = self.registry.add_image(self.repo, layers)
        first_blob_key = f"{self.repo}@{sha256_digest(layers[0])}"
        self.registry.blobs[first_blob_key] = b"corrupted-layer"
        self.registry._flush_store()
        with self.assertRaisesRegex(RuntimeError, "layer blob digest mismatch"):
            sync.sync_factory_repo(
                output=self.output,
                image=f"{self.repo}@{digest2}",
                cosign_path=str(self.registry.cosign_bin),
                oras=str(self.registry.oras_bin),
            )
        self.assertFalse(self.output.exists())

    def test_migrates_plain_directory_and_prunes_old_releases(self):
        # Simulate pre-existing trial directory on the PVC.
        (self.output / "repodata").mkdir(parents=True)
        (self.output / "repodata" / "repomd.xml").write_text("legacy")

        d1 = self.registry.add_image(self.repo, self._standard_layers("pkg-1.rpm"))
        d2 = self.registry.add_image(self.repo, self._standard_layers("pkg-2.rpm"))
        d3 = self.registry.add_image(self.repo, self._standard_layers("pkg-3.rpm"))

        releases = self.output.parent / sync.RELEASES_DIR_NAME
        for idx, digest in enumerate((d1, d2, d3), start=1):
            sync.sync_factory_repo(
                output=self.output,
                image=f"{self.repo}@{digest}",
                cosign_path=str(self.registry.cosign_bin),
                oras=str(self.registry.oras_bin),
                keep=2,
            )
            # Ensure strictly increasing mtimes even on coarse filesystems.
            rel_dir = releases / digest.removeprefix("sha256:")
            os.utime(rel_dir, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))

        self.assertTrue(self.output.is_symlink())
        self.assertTrue((self.output / "pkg-3.rpm").is_file())
        present = sorted(p.name for p in releases.iterdir() if p.is_dir())
        self.assertEqual(
            present,
            sorted([d2.removeprefix("sha256:"), d3.removeprefix("sha256:")]),
        )

    def test_missing_repodata_or_zero_rpms_fails_without_replacing_output(self):
        good = self.registry.add_image(self.repo, self._standard_layers())
        sync.sync_factory_repo(
            output=self.output,
            image=f"{self.repo}@{good}",
            cosign_path=str(self.registry.cosign_bin),
            oras=str(self.registry.oras_bin),
        )
        before_target = os.readlink(self.output)

        no_repodata = self.registry.add_image(
            self.repo, [make_tar_gz({"repository/demo.rpm": b"rpm"})]
        )
        with self.assertRaisesRegex(RuntimeError, "no repodata/repomd.xml"):
            sync.sync_factory_repo(
                output=self.output,
                image=f"{self.repo}@{no_repodata}",
                cosign_path=str(self.registry.cosign_bin),
                oras=str(self.registry.oras_bin),
            )
        self.assertEqual(os.readlink(self.output), before_target)

        no_rpms = self.registry.add_image(
            self.repo, [make_tar_gz({"repository/repodata/repomd.xml": b"<repomd/>"})]
        )
        with self.assertRaisesRegex(RuntimeError, "contains no RPMs"):
            sync.sync_factory_repo(
                output=self.output,
                image=f"{self.repo}@{no_rpms}",
                cosign_path=str(self.registry.cosign_bin),
                oras=str(self.registry.oras_bin),
            )
        self.assertEqual(os.readlink(self.output), before_target)

    def test_tar_extraction_rejects_unsafe_entries_and_honors_whiteouts(self):
        for bad_entries, pattern in (
            ({"repository/../escape.txt": b"x"}, "parent traversal"),
            ({"repository/link": ("symlink", "/etc/passwd")}, "absolute symlink"),
            ({"repository/link": ("symlink", "../../escape")}, "escaping symlink"),
            ({"repository/pipe": ("fifo", "")}, "unsupported tar entry"),
        ):
            with self.subTest(pattern=pattern):
                blob = self.tmp / "bad.tar.gz"
                blob.write_bytes(make_tar_gz(bad_entries))
                target = self.tmp / "extract-bad"
                target.mkdir(exist_ok=True)
                with self.assertRaisesRegex(RuntimeError, pattern):
                    sync.extract_repository_layer(blob, target)

        layer1 = make_tar_gz({
            "repository/repodata/repomd.xml": b"<repomd/>",
            "repository/old.rpm": b"old",
            "repository/keep.rpm": b"keep",
        })
        layer2 = make_tar_gz({
            "repository/.wh.old.rpm": b"",
            "repository/new.rpm": b"new",
        })
        target = self.tmp / "extract-wh"
        target.mkdir()
        for idx, data in enumerate((layer1, layer2)):
            blob = self.tmp / f"wh-{idx}.tar.gz"
            blob.write_bytes(data)
            sync.extract_repository_layer(blob, target)
        self.assertFalse((target / "old.rpm").exists())
        self.assertTrue((target / "keep.rpm").is_file())
        self.assertTrue((target / "new.rpm").is_file())

    def test_ensure_cosign_downloads_and_verifies_sha256(self):
        payload = b"fake-cosign-binary"
        expected = hashlib.sha256(payload).hexdigest()

        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        with patch.object(sync.shutil, "which", return_value=None), \
                patch.object(sync, "COSIGN_SHA256", expected), \
                patch.object(sync.urllib.request, "urlopen", return_value=FakeResponse(payload)):
            path = Path(sync.ensure_cosign(None, self.tmp / "dl-ok"))
            self.assertEqual(path.read_bytes(), payload)
            self.assertTrue(os.access(path, os.X_OK))

        with patch.object(sync.shutil, "which", return_value=None), \
                patch.object(sync, "COSIGN_SHA256", "0" * 64), \
                patch.object(sync.urllib.request, "urlopen", return_value=FakeResponse(payload)):
            with self.assertRaisesRegex(RuntimeError, "cosign checksum mismatch"):
                sync.ensure_cosign(None, self.tmp / "dl-bad")
            self.assertFalse((self.tmp / "dl-bad" / "cosign").exists())

    def test_fetch_blob_uses_manifest_layer_size_for_oras_timeout(self):
        layers = self._standard_layers()
        digest = self.registry.add_image(self.repo, layers)
        pinned = f"{self.repo}@{digest}"

        # Simulate a manifest whose second layer reports the ~3.82 GB published size.
        manifest_doc = json.loads(self.registry.manifests[pinned].decode())
        manifest_doc["layers"][1]["size"] = 3_818_394_035
        manifest_bytes = json.dumps(manifest_doc, sort_keys=True).encode()
        sized_digest = sha256_digest(manifest_bytes)
        self.registry.manifests[f"{self.repo}@{sized_digest}"] = manifest_bytes
        self.registry._flush_store()

        recorded_timeouts: list[int] = []
        real_run_with_retries = sync._run_with_retries

        def spy_run_with_retries(cmd, *, timeout, **kwargs):
            if cmd[1:3] == ["blob", "fetch"]:
                recorded_timeouts.append(timeout)
            return real_run_with_retries(cmd, timeout=timeout, **kwargs)

        with patch.object(sync, "_run_with_retries", side_effect=spy_run_with_retries):
            sync.sync_factory_repo(
                output=self.output,
                image=f"{self.repo}@{sized_digest}",
                cosign_path=str(self.registry.cosign_bin),
                oras=str(self.registry.oras_bin),
            )

        self.assertEqual(
            recorded_timeouts,
            [sync.BLOB_FETCH_MIN_TIMEOUT_SECONDS, 3642],
        )

        with self.assertRaises(ValueError):
            sync.fetch_blob(
                self.repo,
                sha256_digest(layers[0]),
                self.tmp / "unused.blob",
                oras=str(self.registry.oras_bin),
                timeout=0,
            )


if __name__ == "__main__":
    unittest.main()
