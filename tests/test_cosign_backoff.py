#!/usr/bin/env python3
"""Publish waits and retries a keyless cosign signing call on transient Sigstore outages.

cosign v2.4.1 uploads each signature to Sigstore's Rekor v1 log through
go-retryablehttp, which gives up after 4 attempts in ~7.5 seconds. When
rekor.sigstore.dev intermittently returns server errors (issue #1470), both
`cosign sign-blob` and `cosign sign` fail inside the same window -- and a
`cosign sign` failure after `podman push` leaves the published tag unsigned
for the next run's `cosign verify`.

cosign_with_backoff in tools/cosign_backoff.sh is run here against a fake
command to verify backoff timing, argument preservation, transient-vs-permanent
classification, direct CLI execution, and workflow wiring.
"""

from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "cosign_backoff.sh"
PUBLISH = ROOT / ".github" / "workflows" / "publish-repository.yml"

REKOR_GIVE_UP = (
    'Error: signing repository/repodata/repomd.xml: '
    'Post "https://rekor.sigstore.dev/api/v1/log/entries": '
    'POST https://rekor.sigstore.dev/api/v1/log/entries giving up after 4 attempt(s)'
)


def run_sourced(
    failures: int,
    error_output: str = REKOR_GIVE_UP,
    status: int = 1,
    args: tuple[str, ...] = ("sign-blob", "--yes", "--bundle", "two words.bundle", "repomd.xml"),
) -> tuple[int, list[str], list[str], str]:
    """Run cosign_with_backoff from tools/cosign_backoff.sh with mocked sleep."""
    with tempfile.TemporaryDirectory() as directory:
        calls = Path(directory) / "calls"
        sleeps = Path(directory) / "sleeps"
        err_file = Path(directory) / "error.txt"
        err_file.write_text(error_output)
        quoted_args = " ".join(f'"{a}"' for a in args)
        program = (
            f'. "{SCRIPT}"\n'
            f'sleep() {{ echo "$1" >> "{sleeps}"; }}\n'
            "fake_cosign() {\n"
            f'  printf "%s|" "$@" >> "{calls}"; echo >> "{calls}"\n'
            f'  if [ "$(wc -l < "{calls}")" -le {failures} ]; then\n'
            f'    cat "{err_file}" >&2\n'
            f"    return {status}\n"
            "  fi\n"
            "}\n"
            f"cosign_with_backoff fake_cosign {quoted_args}\n"
        )
        result = subprocess.run(["bash", "-e", "-c", program], capture_output=True, text=True)
        attempts = calls.read_text().splitlines() if calls.exists() else []
        waits = sleeps.read_text().split() if sleeps.exists() else []
    return result.returncode, attempts, waits, result.stderr


class CosignBackoffTests(unittest.TestCase):
    def test_rekor_retry_exhaustion_that_clears_is_waited_out(self) -> None:
        code, attempts, waits, stderr = run_sourced(failures=2)
        self.assertEqual(code, 0)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(waits, ["10", "20"])
        self.assertIn("::warning title=cosign retry::", stderr)

    def test_arguments_reach_cosign_with_quoting_intact(self) -> None:
        code, attempts, waits, _ = run_sourced(failures=0)
        self.assertEqual(code, 0)
        self.assertEqual(attempts, ["sign-blob|--yes|--bundle|two words.bundle|repomd.xml|"])
        self.assertEqual(waits, [])

    def test_lasting_rekor_outage_exhausts_attempts_and_keeps_exit_code(self) -> None:
        code, attempts, waits, stderr = run_sourced(failures=10, status=7)
        self.assertEqual(code, 7)
        self.assertEqual(len(attempts), 5)
        self.assertEqual(waits, ["10", "20", "40", "80"])
        self.assertIn("fake_cosign failed after 5 attempts", stderr)

    def test_transient_http_and_transport_errors_are_retried(self) -> None:
        samples = (
            "[POST /api/v1/log/entries][503] createLogEntryDefault",
            "HTTP 502 Bad Gateway",
            'Post "https://rekor.sigstore.dev/api/v1/log/entries": i/o timeout',
            'Post "https://rekor.sigstore.dev/api/v1/log/entries": EOF',
            "Post \"https://fulcio.sigstore.dev/api/v2/signingCert\": connection reset by peer",
            "status 429 Too Many Requests",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                code, attempts, waits, _ = run_sourced(failures=1, error_output=sample + "\n")
                self.assertEqual(code, 0)
                self.assertEqual(len(attempts), 2)
                self.assertEqual(waits, ["10"])

    def test_permanent_failures_stop_immediately_without_waiting(self) -> None:
        # Include a sha256 containing 500/503/429 and PEM lines to make sure
        # numeric substrings in digests or certs do not trigger false retries.
        pem_and_digest = (
            "-----BEGIN CERTIFICATE-----\n"
            "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA500503429EOFtest==\n"
            "-----END CERTIFICATE-----\n"
            "Error: signing [ghcr.io/projectbluefin/utah-packages@sha256:500503429abcdef]: "
            "UNAUTHORIZED: authentication required\n"
        )
        for output in (
            pem_and_digest,
            "Error: no signatures found\n",
            "Error: unknown flag: --bogus\n",
            'Post "https://fulcio.sigstore.dev/api/v2/signingCert": 401 Unauthorized\n',
        ):
            with self.subTest(output=output.splitlines()[-1]):
                code, attempts, waits, _ = run_sourced(
                    failures=10, error_output=output, status=10
                )
                self.assertEqual(code, 10)
                self.assertEqual(len(attempts), 1)
                self.assertEqual(waits, [])

    def test_direct_cli_invocation_retries_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            counter = Path(directory) / "count"
            fake = Path(directory) / "fake-cosign"
            fake.write_text(
                "#!/usr/bin/env bash\n"
                f'n=0; [ -f "{counter}" ] && n=$(cat "{counter}")\n'
                "n=$((n + 1))\n"
                f'echo "$n" > "{counter}"\n'
                'if [ "$n" -eq 1 ]; then\n'
                f'  echo \'{REKOR_GIVE_UP}\' >&2\n'
                "  exit 1\n"
                "fi\n"
                'printf "%s\\n" "$*"\n'
            )
            fake.chmod(0o755)
            result = subprocess.run(
                ["bash", str(SCRIPT), str(fake), "sign", "ghcr.io/example/pkg@sha256:abc"],
                env={"PATH": "/usr/bin:/bin", "COSIGN_BACKOFF_DELAY": "0"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(counter.read_text().strip(), "2")
            self.assertIn("sign ghcr.io/example/pkg@sha256:abc", result.stdout)

    def test_publish_workflow_wraps_every_cosign_signing_call_with_backoff(self) -> None:
        workflow = yaml.safe_load(PUBLISH.read_text())
        steps = workflow["jobs"]["publish"]["steps"]
        signing_lines = []
        for step in steps:
            script = step.get("run", "")
            for line in script.splitlines():
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                if re.search(r"\bcosign\s+sign(-blob)?\b", stripped):
                    signing_lines.append((step.get("name", ""), stripped))
        self.assertGreaterEqual(len(signing_lines), 2, signing_lines)
        for name, line in signing_lines:
            with self.subTest(step=name, line=line):
                self.assertTrue(
                    line.startswith("bash tools/cosign_backoff.sh cosign "),
                    f"{name!r} invokes cosign signing without tools/cosign_backoff.sh: {line}",
                )


if __name__ == "__main__":
    unittest.main()
