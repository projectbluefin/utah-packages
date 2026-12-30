"""libSM and libXdamage must not list Fedora backups that Fedora never uploaded."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIRROR = "https://ftp.netbsd.org/pub/pkgsrc/distfiles/"


def test_xorg_locks_keep_only_the_backup_that_exists():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    locks = {entry["name"]: entry for entry in data["packages"]}
    for name in ("libSM", "libXdamage"):
        assert locks[name]["fallback_urls"] == [MIRROR + locks[name]["filename"]], name
