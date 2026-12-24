"""Keep a live, independent download mirror behind three X.org source locks."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

EXPECTED = {
    "libXfixes": "https://www.x.org/releases/individual/lib/libXfixes-6.0.2.tar.xz",
    "libxkbfile": "https://www.x.org/releases/individual/lib/libxkbfile-1.2.0.tar.xz",
    "xorg-x11-font-utils": (
        "https://xorg.freedesktop.org/archive/individual/font/font-util-1.4.2.tar.xz"
    ),
}


def _locks():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    return {entry["name"]: entry for entry in data["packages"]}


def test_xorg_fallbacks_point_at_the_other_xorg_mirror():
    locks = _locks()
    for name, fallback in EXPECTED.items():
        lock = locks[name]
        assert lock.get("fallback_urls") == [fallback], name
        # The fallback is the same file on a different host, not a new source.
        assert fallback.rsplit("/", 1)[1] == lock["filename"], name
        assert fallback.split("/")[2] != lock["url"].split("/")[2], name


def test_xorg_fallbacks_do_not_change_the_locked_bytes():
    locks = _locks()
    for name in EXPECTED:
        lock = locks[name]
        source = (ROOT / "packages" / name / "sources").read_text().strip()
        assert source == f'SHA512 ({lock["filename"]}) = {lock["sha512"]}', name
