"""Keep a live, independent download mirror behind three X.org source locks."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Both X.Org names serve these locks from one host: www.x.org redirects to
# xorg.freedesktop.org. A backup on either name fails with the primary.
XORG_HOSTS = {"www.x.org", "xorg.freedesktop.org"}
# The file name comes from the lock, so an automatic version bump does not break
# this test.
MIRROR = "https://ftp.netbsd.org/pub/pkgsrc/distfiles/"
NAMES = ("libXfixes", "libxkbfile", "xorg-x11-font-utils")


def _locks():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    return {entry["name"]: entry for entry in data["packages"]}


def test_xorg_fallbacks_do_not_depend_on_an_xorg_host():
    locks = _locks()
    for name in NAMES:
        lock = locks[name]
        fallback = MIRROR + lock["filename"]
        assert lock.get("fallback_urls") == [fallback], name
        # The fallback is the same file on a different host, not a new source.
        assert fallback.split("/")[2] not in XORG_HOSTS, name


def test_xorg_fallbacks_do_not_change_the_locked_bytes():
    locks = _locks()
    for name in NAMES:
        lock = locks[name]
        source = (ROOT / "packages" / name / "sources").read_text().strip()
        assert source == f'SHA512 ({lock["filename"]}) = {lock["sha512"]}', name
