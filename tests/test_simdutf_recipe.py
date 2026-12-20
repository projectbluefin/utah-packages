"""simdutf's soname, its source lock and vte291's floor move together."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_simdutf_soname_matches_the_locked_release():
    spec = (ROOT / "packages/simdutf/simdutf.spec").read_text()
    locks = json.loads((ROOT / "config/upstream-sources.json").read_text())["packages"]
    lock = next(entry for entry in locks if entry["name"] == "simdutf")
    assert lock["version"] == "9.6.0"
    assert "%global lib_ver 40.0.0\n" in spec
    assert "%global so_ver 40\n" in spec


def test_vte291_is_rebuilt_against_the_locked_simdutf():
    locks = json.loads((ROOT / "config/upstream-sources.json").read_text())["packages"]
    lock = next(entry for entry in locks if entry["name"] == "simdutf")
    vte = (ROOT / "packages/vte291/vte291.spec").read_text()
    assert f'%global simdutf_version {lock["version"]}\n' in vte


def test_simdutf_is_review_only():
    names = (ROOT / "config/bump-review-only.txt").read_text().splitlines()
    assert "simdutf" in names
