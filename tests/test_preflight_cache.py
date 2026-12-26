"""The preflight cache check and the shared minimal root (Konflux lane)."""

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import mock_config  # noqa: E402
import preflight_key  # noqa: E402
import repo_snapshot  # noqa: E402

A, B = "a" * 64, "b" * 64
METALINK = """<?xml version="1.0"?>
<metalink version="3.0" xmlns="http://www.metalinker.org/"
  xmlns:mm0="http://fedorahosted.org/mirrormanager" generator="mirrormanager">
 <files><file name="repomd.xml">
  <mm0:timestamp>2</mm0:timestamp>
  <verification><hash type="md5">x</hash><hash type="sha256">{new}</hash></verification>
  <mm0:alternates><mm0:alternate><mm0:timestamp>1</mm0:timestamp>
   <verification><hash type="sha256">{old}</hash></verification></mm0:alternate></mm0:alternates>
 </file></files></metalink>"""


class SnapshotTests(unittest.TestCase):
    config = mock_config.render(factory_repo="file:///work/factory", bootstrap_image="x")

    def digest(self, fedora=A, other=b"repomd"):
        def read(url):
            return METALINK.format(new=fedora, old=B).encode() if "metalink" in url else other
        return repo_snapshot.snapshot(self.config, read)

    def test_every_repository_of_the_rendered_config_counts(self):
        self.assertEqual(
            {name: kind for name, (kind, _) in repo_snapshot.repositories(self.config).items()},
            {"fedora": "metalink", "updates": "metalink",
             "public-hummingbird-x86_64-rpms": "baseurl", "factory": "baseurl"},
        )

    def test_the_digest_follows_the_current_metadata_only(self):
        self.assertEqual(repo_snapshot.metalink_digest(METALINK.format(new=A, old=B).encode()), A)
        self.assertEqual(self.digest(), self.digest())
        self.assertNotEqual(self.digest(), self.digest(fedora="c" * 64))
        self.assertNotEqual(self.digest(), self.digest(other=b"changed"))

    def test_an_unreadable_repository_gives_no_digest(self):
        def read(_url):
            raise OSError("down")
        with self.assertRaises(OSError):
            repo_snapshot.snapshot(self.config, read)
        with self.assertRaises(ValueError):
            repo_snapshot.snapshot("[main]\nkeepcache=1\n")


class PreflightKeyTests(unittest.TestCase):
    fields = {"package": "p", "recipe": A, "tooling": A, "buildroot": "sha256:x",
              "mock_config": A, "snapshot": A, "dist_bump": "", "salt": "hermetic"}

    def test_every_input_changes_the_key(self):
        base = preflight_key.preflight_key(**self.fields)
        self.assertRegex(base, r"^pre-[0-9a-f]{32}$")
        for name in self.fields:
            changed = preflight_key.preflight_key(**{**self.fields, name: B})
            self.assertNotEqual(base, changed, name)

    def test_an_empty_digest_is_refused(self):
        for name in ("recipe", "tooling", "mock_config", "snapshot"):
            with self.assertRaises(ValueError):
                preflight_key.preflight_key(**{**self.fields, name: ""})


class SharedRootTests(unittest.TestCase):
    """restore_root and save_root, cut out of hermetic_build.sh and run."""

    def run_shell(self, body, now="same"):
        script = (ROOT / "tools/hermetic_build.sh").read_text()
        functions = script[script.index("MOCK_ROOT_CACHE=${"):script.index("\nlock() {")]
        stub = ('python3() { echo "$NOW"; }\nrpm() { echo mock-6.9; }\nchown() { :; }\n')
        env = {**os.environ, "NOW": now, "H": str(self.dir), "BOOTSTRAP_IMAGE": "image",
               "SNAPSHOT": str(self.dir / "snapshot"), "ROOT_CACHE_DIR": str(self.dir / "shared"),
               "MOCK_ROOT_CACHE": str(self.dir / "mock/root_cache")}
        return subprocess.run(["bash", "-euo", "pipefail", "-c", stub + functions + body],
                              env=env, capture_output=True, text=True, check=True).stdout

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        (self.dir / "mock/root_cache").mkdir(parents=True)
        (self.dir / "snapshot").write_text("same\n")
        (self.dir / "mock.cfg.sha256").write_text(f"{A}  /work/hermetic/mock.cfg\n")
        self.tarball = self.dir / "mock/root_cache/cache.tar.gz"
        subprocess.run(["bash", "-c", f"echo root | gzip > {self.tarball}"], check=True)

    def shared(self):
        return sorted((self.dir / "shared").glob("*")) if (self.dir / "shared").is_dir() else []

    def test_a_saved_root_is_restored_for_the_same_inputs_only(self):
        self.run_shell("save_root")
        self.assertEqual(len(self.shared()), 1)
        want = hashlib.sha256(self.tarball.read_bytes()).hexdigest()
        self.tarball.unlink()
        self.assertIn("shared copy", self.run_shell("restore_root"))
        self.assertEqual(hashlib.sha256(self.tarball.read_bytes()).hexdigest(), want)
        self.tarball.unlink()
        (self.dir / "mock.cfg.sha256").write_text(f"{B}  /work/hermetic/mock.cfg\n")
        self.run_shell("restore_root")
        self.assertFalse(self.tarball.exists())

    def test_nothing_is_shared_when_the_repositories_moved(self):
        self.assertIn("nothing shared", self.run_shell("save_root", now="moved"))
        self.assertEqual(self.shared(), [])
        self.assertFalse((self.dir / "snapshot.stable").exists())

    def test_without_a_snapshot_or_with_a_damaged_copy_mock_installs_afresh(self):
        self.run_shell("save_root")
        self.tarball.unlink()
        self.shared()[0].write_bytes(b"not gzip")
        self.run_shell("restore_root")
        self.assertFalse(self.tarball.exists())
        (self.dir / "snapshot").unlink()
        self.run_shell("restore_root; save_root")
        self.assertFalse(self.tarball.exists())


class TaskTests(unittest.TestCase):
    task = yaml.safe_load((ROOT / ".tekton/tasks/build-rpm-package.yaml").read_text())
    steps = {step["name"]: step.get("script", "") for step in task["spec"]["steps"]}

    def test_the_lookup_runs_before_the_lock_and_never_for_flaky_packages(self):
        script = self.steps["build"]
        guard = script.index('if [ "$(params.CACHE_ENABLED)" = "1" ] && [ -z "$FLAKY_CHECK" ]; then')
        lookup = script.index("tools/preflight_key.py")
        self.assertLess(guard, lookup)
        self.assertLess(lookup, script.index("hermetic_build.sh lock"))
        self.assertIn("[ -e work/hermetic/snapshot.stable ] || rm -f work/preflight-key", script)

    def test_the_scripts_parse(self):
        for name in ("build", "push"):
            subprocess.run(["bash", "-n"], input=self.steps[name], text=True, check=True)


if __name__ == "__main__":
    unittest.main()
