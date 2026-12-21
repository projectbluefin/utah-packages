"""Keep pinentry-qt off Fedora's KF6 libraries."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = (ROOT / "packages/pinentry/pinentry.spec").read_text()


def test_pinentry_builds_without_fedora_kf6():
    # Fedora's kf6-kguiaddons and kf6-kwindowsystem link Fedora's Qt private
    # API, so they cannot install beside Hummingbird's qt6-qtbase and the lock
    # resolve fails with exit 30 (utah-packages#1568). Both are optional in
    # pinentry's configure.ac.
    assert re.search(r"^%bcond kf6 0$", SPEC, re.MULTILINE)
    assert "%bcond_without kf6" not in SPEC
    unconditional = re.sub(r"^%if %\{with kf6\}\n.*?^%endif\n", "", SPEC, flags=re.MULTILINE | re.DOTALL)
    assert "KF6" not in "".join(re.findall(r"^BuildRequires:.*$", unconditional, re.MULTILINE))
    assert "--enable-pinentry-qt" in SPEC
