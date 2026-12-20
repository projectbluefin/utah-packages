"""Keep appstream's Qt bindings off Fedora's qt6-linguist package."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = (ROOT / "packages/appstream/appstream.spec").read_text()


def test_qt_bindings_do_not_buildrequire_qt6_linguist():
    # Fedora's qt6-linguist requires Fedora's qt6-qtbase, which
    # HUMMINGBIRD_WINS excludes. AppStream 1.1.3 uses only Qt6Core and
    # never runs lrelease or lupdate (utah-packages#1538).
    build_requires = re.findall(r"^BuildRequires:\s*(.*)$", SPEC, re.MULTILINE)
    assert not any(dep.split()[0] == "qt6-linguist" for dep in build_requires)
    assert "pkgconfig(Qt6Core) >= 6.2.4" in build_requires
    assert "-Dqt=true" in SPEC
