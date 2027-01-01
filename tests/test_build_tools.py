"""BUILD_TOOLS must name every file under tools/ that a package build runs.

The list decides both what triggers a Konflux rebuild and what is hashed into
the package cache key. A build tool missing from it would let an RPM built by
older tooling be reused, so this follows what the build lanes really run: the
Konflux task and build-stage.yml, then each script's own calls and imports.
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from tools.package_cache_key import BUILD_TOOLS

ROOT = Path(__file__).resolve().parents[1]
LANES = (".tekton/tasks/build-rpm-package.yaml", ".github/workflows/build-stage.yml")
REFERENCE = re.compile(r"\btools/([\w./-]*\w)")

# Run by build-stage.yml only to choose and download the RPMs of earlier
# stages. What a build takes from those is in the key as its resolved root.
STAGE_INPUTS = {"publish_gate.py", "fetch-artifacts", "fetch-artifacts/fetch.mjs"}

# Stores and fetches finished RPMs; it never changes what is in them.
CACHE_STORAGE = {"package_cache.sh"}


def strip_comments(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def text_references(text: str) -> set[str]:
    return {
        name for name in REFERENCE.findall(strip_comments(text))
        if (ROOT / "tools" / name).exists()
    }


def python_references(source: str) -> set[str]:
    """Imported tools, and tools named in a string that is not a docstring."""
    found: set[str] = set()
    names: set[str] = set()
    tree = ast.parse(source)
    prose = {
        id(node.value) for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
            names |= {alias.name for alias in node.names}
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and id(node) not in prose):
            found |= text_references(node.value)
            if re.fullmatch(r"[\w-]+\.(py|sh)", node.value):
                names.add(node.value.rsplit(".", 1)[0])
                found |= {node.value} if (ROOT / "tools" / node.value).is_file() else set()
    for name in names:
        module = name.rsplit(".", 1)[-1] + ".py"
        if (ROOT / "tools" / module).is_file():
            found.add(module)
    return found


def tools_a_build_runs() -> set[str]:
    todo = set()
    for lane in LANES:
        # Input descriptions above `jobs:` name tools without running them.
        text = (ROOT / lane).read_text()
        todo |= text_references(text.split("\njobs:\n", 1)[-1])
    todo -= STAGE_INPUTS | CACHE_STORAGE
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        seen.add(name)
        source = (ROOT / "tools" / name).read_text()
        found = python_references(source) if name.endswith(".py") else text_references(source)
        todo |= found - seen
    return {f"tools/{name}" for name in seen}


class BuildToolsTests(unittest.TestCase):
    def test_the_list_is_what_the_build_lanes_run(self):
        self.assertEqual(tools_a_build_runs(), set(BUILD_TOOLS))

    def test_a_new_call_would_be_noticed(self):
        self.assertIn("canary.py", text_references("run: python3 tools/canary.py"))
        self.assertIn("canary.py", text_references("bash /tools/canary.py"))
        self.assertNotIn("canary.py", text_references("  # see tools/canary.py"))
        self.assertIn("canary.py", python_references("from tools.canary import x"))
        self.assertIn("canary.py", python_references("from tools import canary"))
        self.assertIn("canary.py", python_references("run([ROOT / 'tools' / 'canary.py'])"))
        self.assertNotIn("canary.py", python_references('"""tools/canary.py"""'))


if __name__ == "__main__":
    unittest.main()
