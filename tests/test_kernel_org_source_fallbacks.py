"""Keep a Fedora lookaside backup behind locks whose main host refused CI (#1604)."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The versions backed up here. A daily bump drops a Fedora backup when Fedora
# does not carry the new archive yet, so a newer version is not held to it.
VERSIONS = {
    "bcache-tools": "1.1",
    "erofs-utils": "1.9.4",
    "libtraceevent": "1.9.0",
    "libtracefs": "1.8.3",
    "pv": "1.11.0",
    "trace-cmd": "3.4",
}


def test_fallback_is_the_fedora_lookaside_copy_of_the_locked_file():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    locks = {entry["name"]: entry for entry in data["packages"]}
    for name, version in VERSIONS.items():
        lock = locks[name]
        if lock["version"] != version:
            continue
        lookaside = (
            "https://src.fedoraproject.org/repo/pkgs/rpms/"
            f'{name}/{lock["filename"]}/sha512/{lock["sha512"]}/{lock["filename"]}'
        )
        assert lookaside in lock.get("fallback_urls", []), name
