#!/usr/bin/env python3
"""Whether Konflux has to build a package: prints `true` or `false`.

Pipelines-as-Code can only match file paths, and every package shares paths
such as config/upstream-sources.json, so one version update starts a run for
the whole cohort. Each run asks this before it starts its build pod.

The answer comes from the record GitHub CI selects its own rebuilds with: the
state label on the published image (tools/factory_state.py). A package is left
out only when its recipe, inventory entry, build root pin and Hummingbird
repository are exactly those of its published build, and its last attempt did
not fail or get withheld. Anything that cannot be read or proven means build.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import factory_state  # noqa: E402
from tools.package_inventory import source_locks  # noqa: E402

PUBLISHED = "ghcr.io/projectbluefin/utah-packages:latest"
ATTEMPTS = 3


def published_labels(image: str = PUBLISHED) -> dict:
    """The published image's labels; the image is public, so no login."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            config = subprocess.run(
                ["oras", "manifest", "fetch-config", image],
                check=True, capture_output=True, text=True, timeout=60,
            ).stdout
            return json.loads(config)["config"].get("Labels") or {}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
            detail = (getattr(error, "stderr", None) or str(error)).strip()
            print(f"attempt {attempt} to read {image} failed: {detail}", file=sys.stderr)
            if attempt == ATTEMPTS:
                raise
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def must_build(package: str, labels: dict, root: Path = ROOT) -> tuple[bool, str]:
    """(build it?, why)"""
    state = factory_state.parse_labels(labels)
    if state is None:
        return True, "the published image records no state"
    entry = source_locks(root).get(package)
    if entry is None:
        return True, "it has no inventory entry"
    digest = factory_state.input_digest(root, entry, factory_state.shared_digest(root))
    changed, _ = factory_state.changed(state, {package: digest}, retry_failed=True)
    if package not in changed:
        return False, f"unchanged since its published build ({digest})"
    if state["inputs"].get(package) == digest:
        return True, "its last attempt failed or was withheld"
    return True, f"changed since its published build ({state['inputs'].get(package)} -> {digest})"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: konflux_changed.py PACKAGE", file=sys.stderr)
        return 2
    package = argv[0]
    try:
        build, why = must_build(package, published_labels())
    except Exception as error:  # an unknown state must never skip a build
        build, why = True, f"could not compare it with the published build: {error}"
    print(f"{package}: {'build' if build else 'skip'}: {why}", file=sys.stderr)
    # Tekton keeps a trailing newline in a result, and `when` compares exactly.
    print("true" if build else "false", end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
