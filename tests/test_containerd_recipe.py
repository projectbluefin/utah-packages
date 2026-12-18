"""Keep containerd's %check passing under cgroup CPU quotas without skipping tests."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packages/containerd"
SPEC = (PKG / "containerd.spec").read_text()
PATCH_NAME = "0002-shim-test-handle-cgroup-aware-GOMAXPROCS.patch"


def test_check_stays_enabled_and_shim_test_is_not_skipped():
    # Triage guidance forbids skipping tests to get a build green (#1539).
    assert re.search(r"^%bcond check\s+1$", SPEC, re.MULTILINE)
    assert "tests_nonfatal" not in SPEC
    assert "TestRuntimeWithNonEmptyMaxEnvProcs" not in SPEC.split("\n%check\n", 1)[1]


def test_gomaxprocs_patch_is_declared_and_applied_by_goprep():
    assert re.search(rf"^Patch0?:\s+{re.escape(PATCH_NAME)}$", SPEC, re.MULTILINE)
    assert re.search(r"^%goprep\s+-p1$", SPEC, re.MULTILINE)
    patch = PKG / PATCH_NAME
    assert patch.is_file()
    patch_text = patch.read_text()
    assert "pkg/shim/shim_test.go" in patch_text
    assert "TestRuntimeWithNonEmptyMaxEnvProcs" in patch_text
    assert "runtime.NumCPU()" in patch_text


def test_utah_comment_escapes_rpm_macros():
    # RPM expands macros inside comments; an unescaped %check injects script text.
    utah_lines = [line for line in SPEC.splitlines() if line.startswith("#") and "Utah:" in line or "%%check" in line]
    assert any("Utah:" in line for line in utah_lines)
    for line in SPEC.splitlines():
        if line.startswith("#") and "1539" in line:
            assert "%check" not in line.replace("%%check", "")
