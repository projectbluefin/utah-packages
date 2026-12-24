"""Keep a live, independent download mirror behind three X.org source locks."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The other X.org host's directory for each lock. The file name comes from the
# lock, so an automatic version bump does not break this test.
FALLBACK_DIRS = {
    "libXfixes": "https://www.x.org/releases/individual/lib/",
    "libxkbfile": "https://www.x.org/releases/individual/lib/",
    "xorg-x11-font-utils": "https://xorg.freedesktop.org/archive/individual/font/",
}


def _locks():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    return {entry["name"]: entry for entry in data["packages"]}


def test_xorg_fallbacks_point_at_the_other_xorg_mirror():
    locks = _locks()
    for name, base in FALLBACK_DIRS.items():
        lock = locks[name]
        fallback = base + lock["filename"]
        assert lock.get("fallback_urls") == [fallback], name
        # The fallback is the same file on a different host, not a new source.
        assert fallback.rsplit("/", 1)[1] == lock["filename"], name
        assert fallback.split("/")[2] != lock["url"].split("/")[2], name


def test_xorg_fallbacks_do_not_change_the_locked_bytes():
    locks = _locks()
    for name in FALLBACK_DIRS:
        lock = locks[name]
        source = (ROOT / "packages" / name / "sources").read_text().strip()
        assert source == f'SHA512 ({lock["filename"]}) = {lock["sha512"]}', name
