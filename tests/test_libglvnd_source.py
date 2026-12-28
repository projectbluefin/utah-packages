"""libglvnd is locked to upstream's uploaded tarball (utah-packages#1689)."""

import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_libglvnd_lock_is_an_uploaded_file_matching_the_recipe():
    lock = json.loads((ROOT / "config/upstream-sources.json").read_text())
    entry = next(p for p in lock["packages"] if p["name"] == "libglvnd")
    package = ROOT / "packages/libglvnd"

    # GitLab rebuilds /-/archive/ files on request, so their bytes can change.
    assert "/uploads/" in entry["url"]
    assert "/-/archive/" not in entry["url"]
    spec = (package / "libglvnd.spec").read_text()
    source0 = entry["url"].replace(
        f"libglvnd-{entry['version']}", "%{name}-%{version}"
    )
    assert f"Source0:        {source0}\n" in spec
    assert f"= {entry['sha512']}\n" in (package / "sources").read_text()
