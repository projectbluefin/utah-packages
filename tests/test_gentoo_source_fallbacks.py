"""Keep a Gentoo backup behind twelve locks whose Fedora backup never existed."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = (
    "ddcutil",
    "gcr3",
    "lcms2",
    "libSM",
    "libXdamage",
    "libXinerama",
    "libXrandr",
    "libXxf86vm",
    "linux-atm",
    "opus",
    "pycairo",
    "simdutf",
)


def _locks():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    return {entry["name"]: entry for entry in data["packages"]}


def _gentoo(filename):
    # Gentoo's directory is the first two hex digits of the name's BLAKE2b-512.
    # The daily bump recomputes it, so deriving it here survives a new version.
    directory = hashlib.blake2b(filename.encode()).hexdigest()[:2]
    return f"https://distfiles.gentoo.org/distfiles/{directory}/{filename}"


def test_fallback_is_the_gentoo_copy_of_the_locked_file():
    locks = _locks()
    for name in NAMES:
        lock = locks[name]
        # libSM and libXdamage also keep a NetBSD copy ahead of it.
        assert _gentoo(lock["filename"]) in lock.get("fallback_urls", []), name
        # The backup is on a different host from the primary download.
        assert lock["url"].split("/")[2] != "distfiles.gentoo.org", name
