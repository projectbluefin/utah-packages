"""Keep zsh building against PCRE2 10.50+ without disabling PCRE support."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packages/zsh"
SPEC = (PKG / "zsh.spec").read_text()
PATCH_NAME = "zsh-pcre2-undef-newline.patch"


def test_zsh_carries_pcre2_newline_macro_fix():
    # PCRE2 10.50 added parameter names to pcre2.h, including `newline` in
    # pcre2_get_newline() and pcre2_set_newline(). ncurses <term.h> (included
    # via zshterm.h) defines `#define newline`, breaking Src/Modules/pcre.c
    # (utah-packages#1577, upstream zsh commit 3702a0ff84 / 55380).
    assert re.search(rf"^Patch\d*:\s+{re.escape(PATCH_NAME)}$", SPEC, re.MULTILINE)
    assert re.search(r"^%autosetup\s+-p1$", SPEC, re.MULTILINE)
    assert re.search(r"^\s+--enable-pcre\b", SPEC, re.MULTILINE)
    assert re.search(r"^BuildRequires:\s+pcre2-devel$", SPEC, re.MULTILINE)

    patch = PKG / PATCH_NAME
    assert patch.is_file()
    patch_text = patch.read_text()
    assert "Src/Modules/pcre.c" in patch_text
    assert "+#undef newline" in patch_text
    assert "#include <pcre2.h>" in patch_text


def test_zsh_utah_comment_has_no_unescaped_macros():
    # RPM expands macros inside comments; keep the # Utah: comment macro-free.
    utah_lines = [line for line in SPEC.splitlines() if line.startswith("#") and "Utah:" in line]
    assert utah_lines
    for line in utah_lines:
        assert "%" not in line.replace("%%", "")
