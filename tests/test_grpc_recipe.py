"""Keep grpc's core %check inside the hosted runner's six-hour job limit."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = (ROOT / "packages/grpc/grpc.spec").read_text()
CHECK = SPEC.split("\n%check\n", 1)[1].split("\n%files", 1)[0]


def test_core_tests_stay_enabled():
    # grpc_cli needs core_tests, and the triage guidance forbids skipping
    # tests to fit the job limit (utah-packages#1416, #1487).
    assert re.search(r"^%bcond core_tests\s+1$", SPEC, re.MULTILINE)


def test_core_test_executables_run_in_parallel():
    parallel = CHECK.split("%if %{without gdb}", 1)[1].split("%else", 1)[0]
    assert "start_port_server.py" in parallel
    assert "xargs -r -n 1 -P %{_smp_build_ncpus} sh -c" in parallel
    assert "timeout -k 61m -v 60m" in parallel


def test_a_failing_test_still_fails_the_build():
    parallel = CHECK.split("%if %{without gdb}", 1)[1].split("%else", 1)[0]
    assert '[ "${status}" -eq 0 ] || exit 1' in parallel
    assert "tests_nonfatal" not in SPEC
