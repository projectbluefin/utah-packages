"""libSM and libXdamage must not list Fedora backups that Fedora never uploaded."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIRROR = "https://ftp.netbsd.org/pub/pkgsrc/distfiles/"


def test_xorg_locks_drop_the_fedora_backup_that_never_existed():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    locks = {entry["name"]: entry for entry in data["packages"]}
    for name in ("libSM", "libXdamage"):
        urls = locks[name]["fallback_urls"]
        assert urls[0] == MIRROR + locks[name]["filename"], name
        assert not any("src.fedoraproject.org" in u for u in urls), name
