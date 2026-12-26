"""Keep exempi on its published release archive, with a backup on another host."""

import json
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages" / "exempi"


def _lock():
    data = json.loads((ROOT / "config/upstream-sources.json").read_text())
    return next(entry for entry in data["packages"] if entry["name"] == "exempi")


def test_primary_is_not_an_archive_gitlab_builds_on_request():
    assert "/-/archive/" not in _lock()["url"]


def test_backup_is_the_same_file_on_another_host():
    lock = _lock()
    assert lock.get("fallback_urls")
    for url in lock["fallback_urls"]:
        assert url.rsplit("/", 1)[1] == lock["filename"], url
        assert urlparse(url).hostname != urlparse(lock["url"]).hostname, url


def test_recipe_names_the_locked_file():
    lock = _lock()
    source = (PACKAGE / "sources").read_text().strip()
    assert source == f'SHA512 ({lock["filename"]}) = {lock["sha512"]}'
    spec = (PACKAGE / "exempi.spec").read_text()
    source0 = next(line.split()[1] for line in spec.splitlines() if line.startswith("Source0:"))
    assert source0.replace("%{name}", "exempi").replace("%{version}", lock["version"]) == lock["url"]
