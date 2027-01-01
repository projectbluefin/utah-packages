"""Keep a kernel.org mirror behind the source locks that download from ftp.gnu.org."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIMARY = "https://ftp.gnu.org/gnu/"
MIRROR = "https://mirrors.kernel.org/gnu/"
NAMES = ("bc", "bison", "gnu-env", "gnu-free-fonts", "libmicrohttpd", "mtools", "parallel")


def test_gnu_locks_list_the_same_file_on_the_kernel_org_mirror():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    locks = {entry["name"]: entry for entry in data["packages"]}
    for name in NAMES:
        lock = locks[name]
        assert lock["url"].startswith(PRIMARY), name
        # Fedora copies may come and go with a bump; the mirror must stay.
        mirror = lock["url"].replace(PRIMARY, MIRROR, 1)
        assert mirror in lock.get("fallback_urls", []), name
