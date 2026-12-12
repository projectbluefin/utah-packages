#!/usr/bin/env python3
"""Only discard a missing-signature image when the caller allows it."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent.parent
VERIFIER = ROOT / "tools" / "verify_factory_seed.sh"


def run_verifier(
    publish_tag: str, output: str, status: int, recover_any_unsigned: str = "",
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as directory:
        bin_dir = Path(directory) / "bin"
        bin_dir.mkdir()
        fake_cosign = bin_dir / "cosign"
        fake_cosign.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s" "$COSIGN_OUTPUT"\n'
            'exit "$COSIGN_STATUS"\n'
        )
        fake_cosign.chmod(0o755)
        env = os.environ.copy()
        env.update(
            PATH=f"{bin_dir}:{env['PATH']}",
            COSIGN_OUTPUT=output,
            COSIGN_STATUS=str(status),
        )
        argv = [
            "bash",
            str(VERIFIER),
            "ghcr.io/projectbluefin/utah-packages@sha256:abc123",
            publish_tag,
            "^https://github.com/projectbluefin/utah-packages/.*$",
        ]
        if recover_any_unsigned:
            argv.append(recover_any_unsigned)
        return subprocess.run(
            argv,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )


class VerifyFactorySeedTests(unittest.TestCase):
    def test_missing_signature_on_canary_tag_requests_discard(self) -> None:
        result = run_verifier("canary-pr1473", "Error: no signatures found\n", 10)
        self.assertEqual(result.returncode, 20)
        self.assertIn("discarding canary-pr1473", result.stderr)
        self.assertIn("Error: no signatures found", result.stderr)

    def test_missing_signature_on_dispatched_canary_tag_requests_discard(self) -> None:
        tag = "canary-bump-upstream-sources"
        result = run_verifier(tag, "Error: no signatures found\n", 10)
        self.assertEqual(result.returncode, 20)
        self.assertIn(f"discarding {tag}", result.stderr)

    def test_missing_signature_on_production_seed_stays_fatal(self) -> None:
        result = run_verifier("", "Error: no signatures found\n", 10)
        self.assertEqual(result.returncode, 10)
        self.assertNotIn("discarding", result.stderr)

    def test_non_canary_tag_does_not_match(self) -> None:
        result = run_verifier("latest", "Error: no signatures found\n", 10)
        self.assertEqual(result.returncode, 10)
        self.assertNotIn("discarding", result.stderr)

    def test_invalid_signature_on_canary_tag_stays_fatal(self) -> None:
        result = run_verifier("canary-pr1473", "Error: invalid signature for signer\n", 1)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("discarding", result.stderr)

    def test_missing_signature_on_branch_tag_with_opt_in_requests_discard(self) -> None:
        result = run_verifier("chore-dakota-repin", "Error: no signatures found\n", 10, "any")
        self.assertEqual(result.returncode, 20)
        self.assertIn("Error: no signatures found", result.stderr)

    def test_opt_in_keeps_other_verification_failures_fatal(self) -> None:
        result = run_verifier("chore-dakota-repin", "Error: invalid signature for signer\n", 1, "any")
        self.assertEqual(result.returncode, 1)

    def test_opt_in_passes_a_verified_seed(self) -> None:
        result = run_verifier("latest", "Verified OK\n", 0, "any")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Verified OK", result.stdout)

    def test_valid_canary_seed_passes(self) -> None:
        result = run_verifier("canary-pr1473", "Verified OK\n", 0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Verified OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
