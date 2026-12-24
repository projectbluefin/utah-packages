"""Keep a Fedora lookaside backup behind the liburing and soundtouch source locks."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("liburing", "pv", "soundtouch")

def _locks():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    return {entry["name"]: entry for entry in data["packages"]}

def _lookaside(lock):
    return (
        "https://src.fedoraproject.org/repo/pkgs/rpms/"
        f'{lock["name"]}/{lock["filename"]}/sha512/{lock["sha512"]}/{lock["filename"]}'
    )

def test_fallback_is_the_fedora_lookaside_copy_of_the_locked_file():
    locks = _locks()
    for name in NAMES:
        lock = locks[name]
        assert lock.get("fallback_urls") == [_lookaside(lock)], name
        # The backup is on a different host from the primary download.
        assert lock["url"].split("/")[2] != "src.fedoraproject.org", name

def test_fallbacks_do_not_change_the_locked_bytes():
    locks = _locks()
    for name in NAMES:
        lock = locks[name]
        source = (ROOT / "packages" / name / "sources").read_text().strip()
        assert source == f'SHA512 ({lock["filename"]}) = {lock["sha512"]}', name
