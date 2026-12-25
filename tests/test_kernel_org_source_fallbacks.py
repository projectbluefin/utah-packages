"""Keep a Fedora lookaside backup behind the git.kernel.org source locks."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# The version whose Fedora copy was checked against the lock. An automatic
# version bump drops the Fedora URL, because Fedora may not carry the new file,
# so each entry applies only while the lock stays at that version.
CHECKED_VERSIONS = {
    "bcache-tools": "1.1",
    "erofs-utils": "1.9.4",
    "libtraceevent": "1.9.0",
    "libtracefs": "1.8.3",
    "trace-cmd": "3.4",
}


def test_kernel_org_locks_fall_back_to_the_fedora_copy_of_the_locked_file():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    locks = {entry["name"]: entry for entry in data["packages"]}
    for name, version in CHECKED_VERSIONS.items():
        lock = locks[name]
        if lock["version"] != version:
            continue
        filename, digest = lock["filename"], lock["sha512"]
        assert lock.get("fallback_urls") == [
            "https://src.fedoraproject.org/repo/pkgs/rpms/"
            f"{name}/{filename}/sha512/{digest}/{filename}"
        ], name
