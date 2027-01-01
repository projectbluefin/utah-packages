#!/usr/bin/env python3
"""Report ``generate`` sources that sit behind Fedora (#1716).

The daily bump has no feed for a ``generate`` entry, because it repackages the
upstream archive and there is nothing for the tool to move. Nobody was told when
such an entry fell behind, and freerdp, 7zip and hplip each missed security
releases that way. This tool only reports: it applies nothing.

Each entry is compared with the newest stable Fedora update for its package. An
entry Fedora does not carry is compared with the version Dakota ships, from
``config/dakota-elements.tsv``, when that file lists one. What neither can
answer is listed as not covered. It prints what the workflow should do with the
tracking issue:

  none     nothing to change
  open     no issue is open and something is behind
  update   refresh the body; the same packages are behind
  comment  refresh the body and comment, because the list changed
  close    nothing is behind any more

A lookup that failed is not an answer: that package keeps its earlier place in
the list, and a run with any failed lookup never closes the issue.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.package_inventory import load_source_locks

BODHI = "https://bodhi.fedoraproject.org/updates/"
RELEASE = "F44"
STATE = re.compile(r"<!-- generated-behind: (\{.*?\}) -->")
NUMERIC = re.compile(r"\d+(?:\.\d+)*")


def version_key(version: str) -> tuple[int, ...] | None:
    """The leading dotted number of a version, or None for a snapshot or tag.

    A lock like ``0^20260101git1234`` or a bare ``%{gitdate}`` template has no
    release number to compare, so it is reported as not covered.
    """
    match = NUMERIC.match(version)
    if not match or version.startswith("0^"):
        return None
    return tuple(int(part) for part in match.group().split("."))


def nvr_version(nvr: str, name: str) -> str | None:
    prefix = f"{name}-"
    if not nvr.startswith(prefix):
        return None
    parts = nvr[len(prefix):].rsplit("-", 1)
    return parts[0] if len(parts) == 2 else None


def fedora_version(name: str, opener=urllib.request.urlopen) -> str | None:
    """Newest stable Fedora update for the package, or None when it has none.

    Raises OSError or ValueError when the lookup itself fails.
    """
    query = urllib.parse.urlencode({
        "packages": name, "releases": RELEASE, "status": "stable", "rows_per_page": 50,
    })
    with opener(urllib.request.Request(f"{BODHI}?{query}", headers={"Accept": "application/json"}),
                timeout=30) as response:
        document = json.load(response)
    versions = []
    for update in document.get("updates", []):
        for build in update.get("builds", []):
            version = nvr_version(build.get("nvr", ""), name)
            if version and version_key(version):
                versions.append(version)
    return max(versions, key=version_key) if versions else None


def dakota_versions(path: Path) -> dict[str, str]:
    """Versions Dakota ships, by name. Hashes and empty cells are dropped."""
    if not path.is_file():
        return {}
    with path.open(newline="") as handle:
        rows = csv.DictReader(handle, delimiter="\t")
        return {
            row["name"]: row["version"] for row in rows
            if row.get("in_image") == "yes" and version_key(row.get("version", "")) and "." in row["version"]
        }


def compare(locks: dict[str, dict], dakota: dict[str, str], lookup=None) -> dict[str, dict]:
    """One result per ``generate`` entry: state, shipped, and the newer version."""
    lookup = lookup or fedora_version
    results = {}
    for name, entry in sorted(locks.items()):
        if "generate" not in entry:
            continue
        shipped = entry.get("version", "")
        result = {"shipped": shipped, "state": "current", "newest": None, "source": None}
        try:
            newest, source = lookup(name), "Fedora 44"
        except (OSError, ValueError) as error:
            results[name] = {**result, "state": "failed", "error": str(error)[:200]}
            continue
        if newest is None and name in dakota:
            newest, source = dakota[name], "Dakota"
        have = version_key(shipped)
        if newest is None or have is None:
            result["state"] = "uncovered"
        else:
            result.update(newest=newest, source=source)
            if version_key(newest) > have:
                result["state"] = "behind"
        results[name] = result
    return results


def previous_state(body: str) -> list[str]:
    match = STATE.search(body)
    return list(json.loads(match[1]).get("behind", [])) if match else []


def decide(behind: list[str], previous: list[str], failed: bool, is_open: bool) -> str:
    if not is_open:
        return "open" if behind else "none"
    if failed:
        return "comment" if set(behind) - set(previous) else "none"
    if not behind:
        return "close"
    return "update" if behind == previous else "comment"


def render(results: dict[str, dict], behind: list[str], run_url: str) -> str:
    lines = [
        "These sources are repackaged by hand, so the daily bump does not follow them. "
        "Each one below is older than the version Fedora (or, where Fedora has no package, Dakota) ships.",
        "",
        f"Last run: {run_url}. Nothing here is applied automatically.",
        "",
    ]
    if behind:
        lines += ["## Behind", "", "| Package | Shipped | Newer | From |", "|---|---|---|---|"]
        for name in behind:
            item = results.get(name)
            if item and item["state"] == "behind":
                lines.append(f"| {name} | {item['shipped']} | {item['newest']} | {item['source']} |")
            else:
                lines.append(f"| {name} | | | found by an earlier run; this one could not check it |")
        lines.append("")
    for state, title in (("failed", "Lookup failed"), ("uncovered", "Not covered")):
        names = [name for name, item in results.items() if item["state"] == state]
        if names:
            lines += [f"## {title}", "", ", ".join(f"`{name}`" for name in names), ""]
    lines += [
        "To move one: see `docs/skills/upstream-version-bumps.md`. This issue closes itself after "
        "a complete run that finds nothing behind.",
        "",
        f"<!-- generated-behind: {json.dumps({'behind': behind}, sort_keys=True)} -->",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=Path("config/upstream-sources.json"))
    parser.add_argument("--dakota", type=Path, default=Path("config/dakota-elements.tsv"))
    parser.add_argument("--previous", type=Path, help="body of the open issue; omit when none is open")
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--output", type=Path, required=True, help="where to write the issue body")
    args = parser.parse_args(argv)

    results = compare(load_source_locks(args.config), dakota_versions(args.dakota))
    previous = previous_state(args.previous.read_text()) if args.previous else []
    failed = {name for name, item in results.items() if item["state"] == "failed"}
    behind = sorted({name for name, item in results.items() if item["state"] == "behind"} | (set(previous) & failed))
    action = decide(behind, previous, bool(failed), args.previous is not None)
    args.output.write_text(render(results, behind, args.run_url))
    print(action)
    return 0


if __name__ == "__main__":
    sys.exit(main())
