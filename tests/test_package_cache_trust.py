#!/usr/bin/env python3
"""A package cache entry is used only when a trusted build signed it for its key."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "package_cache.sh"
KEY = "0123456789abcdef0123456789abcdef"
BUILDER = "https://github.com/projectbluefin/utah-packages/.github/workflows/build-stage.yml"

PODMAN = r"""#!/usr/bin/env bash
echo "podman $*" >> "$CALLS"
case "$*" in
  *RepoDigests*) echo "ghcr.io/projectbluefin/utah-packages-cache@sha256:$(printf 'a%.0s' {1..64})" ;;
  *Labels*) echo "$LABEL" ;;
  create*) echo container ;;
  cp*) touch work/result/x.rpm ;;
  push*) while [ $# -gt 0 ]; do [ "$1" = --digestfile ] && echo sha256:pushed > "$2"; shift; done ;;
esac
"""
# Matches the signer the way cosign does; an empty SIGNER is an unsigned image.
COSIGN = r"""#!/usr/bin/env bash
echo "cosign $*" >> "$CALLS"
[ "$1" = verify ] || exit 0
while [ $# -gt 0 ]; do [ "$1" = --certificate-identity-regexp ] && regexp=$2; shift; done
[ -n "$SIGNER" ] && grep -Eq "$regexp" <<<"$SIGNER"
"""


def run(mode: str, signer: str = "", label: str = KEY, ref: str = "refs/heads/main",
        cosign: bool = True):
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        (tmp / "bin").mkdir()
        # 127 is what the shell returns when the install step left no cosign.
        stubs = (("podman", PODMAN), ("cosign", COSIGN if cosign else "#!/bin/sh\nexit 127\n"))
        for name, body in stubs:
            (tmp / "bin" / name).write_text(body)
            (tmp / "bin" / name).chmod(0o755)
        if mode == "publish":
            (tmp / "work" / "result").mkdir(parents=True)
            (tmp / "work" / "result" / "x.rpm").touch()
        env = {
            **os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "CALLS": str(tmp / "calls"),
            "SIGNER": signer, "LABEL": label, "GITHUB_REF": ref, "RUNNER_TEMP": directory,
            "GITHUB_TOKEN": "t", "GITHUB_ACTOR": "a", "GITHUB_REPOSITORY": "projectbluefin/utah-packages",
        }
        result = subprocess.run(["bash", str(SCRIPT), mode, KEY], cwd=tmp, env=env,
                                capture_output=True, text=True, check=True)
        return result.stdout.strip(), (tmp / "calls").read_text()


class PackageCacheTrustTests(unittest.TestCase):
    def test_main_restores_only_what_main_or_a_bump_gate_signed(self) -> None:
        for ref, hit in (
            ("refs/heads/main", True),
            ("refs/heads/bump/upstream-sources", True),
            ("refs/heads/bump/rawhide-imports", True),
            ("refs/heads/bump/upstream-sources-relock-x", False),
            ("refs/heads/canary/pr-7", False),
            ("refs/pull/7/merge", False),
        ):
            with self.subTest(ref=ref):
                output, calls = run("restore", signer=f"{BUILDER}@{ref}")
                self.assertEqual(output, f"hit={str(hit).lower()}")
                self.assertEqual("podman cp" in calls, hit)

    def test_unsigned_foreign_and_relabelled_entries_are_misses(self) -> None:
        for signer, label in (
            ("", KEY),
            ("https://github.com/evil/utah-packages/.github/workflows/build-stage.yml@refs/heads/main", KEY),
            (f"{BUILDER}@refs/heads/main", "f" * 32),
        ):
            with self.subTest(signer=signer, label=label):
                output, calls = run("restore", signer=signer, label=label)
                self.assertEqual(output, "hit=false")
                self.assertNotIn("podman cp", calls)

    def test_a_canary_still_hits_its_own_entries(self) -> None:
        ref = "refs/pull/7/merge"
        self.assertEqual(run("restore", signer=f"{BUILDER}@{ref}", ref=ref)[0], "hit=true")

    def test_a_ref_name_is_not_read_as_a_pattern(self) -> None:
        ref = "refs/heads/x|y"
        self.assertEqual(run("restore", signer=f"{BUILDER}@refs/heads/x", ref=ref)[0], "hit=false")
        self.assertEqual(run("restore", signer=f"{BUILDER}@{ref}", ref=ref)[0], "hit=true")

    def test_a_missing_cosign_is_a_miss_and_not_a_failure(self) -> None:
        output, calls = run("restore", signer=f"{BUILDER}@refs/heads/main", cosign=False)
        self.assertEqual(output, "hit=false")
        self.assertNotIn("podman cp", calls)

    def test_published_entries_are_labelled_and_signed(self) -> None:
        calls = run("publish")[1]
        self.assertIn(f"--label org.projectbluefin.cache.key={KEY}", calls)
        self.assertIn("cosign sign --yes ghcr.io/projectbluefin/utah-packages-cache@sha256:pushed", calls)

    def test_no_step_copies_an_image_out_unverified(self) -> None:
        """The gate: whatever is copied out of a pulled image was verified first."""
        copies = re.compile(r"\b(?:podman|docker) cp\b")
        verifies = re.compile(r"cosign\"? verify\b|verify_factory_seed[.]sh")
        scripts = {str(p.relative_to(ROOT)): p.read_text() for p in (ROOT / "tools").glob("*.sh")}
        for path in [*(ROOT / ".github").rglob("*.y*ml")]:
            data = yaml.safe_load(path.read_text())
            jobs = [*(data.get("jobs") or {}).values(), data.get("runs") or {}]
            for job in jobs:
                for step in job.get("steps") or []:
                    scripts[f"{path.relative_to(ROOT)}: {step.get('name')}"] = step.get("run") or ""
        checked = 0
        for name, text in scripts.items():
            text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
            copy = copies.search(text)
            if copy:
                checked += 1
                verify = verifies.search(text)
                self.assertTrue(verify and verify.start() < copy.start(), f"{name}: copies out of an unverified image")
        self.assertGreaterEqual(checked, 3)


if __name__ == "__main__":
    unittest.main()
