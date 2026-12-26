"""The fish key file carries the old and the rotated release signing key."""

from pathlib import Path
import subprocess
import tempfile
import unittest

KEY_FILE = Path(__file__).resolve().parents[1] / "packages/fish/krobelus.gpg"
OLD_KEY = "D7E7B7E37EF129243377FC0A634329A4CF8E23E8"
NEW_KEY = "CC1E1BB8CF008BBFF34DA8E9EA68846AE9EBC122"


class FishSigningKeyTests(unittest.TestCase):
    def test_key_file_has_old_and_rotated_primary_keys(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            listing = subprocess.run(
                ["gpg", "--batch", "--with-colons", "--show-keys", str(KEY_FILE)],
                check=True, env={"GNUPGHOME": home, "PATH": "/usr/bin:/bin"},
                capture_output=True, text=True,
            ).stdout.splitlines()
        primaries = {
            listing[i + 1].split(":")[9]
            for i, line in enumerate(listing) if line.startswith("pub:")
        }
        self.assertEqual(primaries, {OLD_KEY, NEW_KEY})
