#!/usr/bin/env python3
"""Turn the scheduled source check's reports into one tracking issue.

``source_pipeline.py`` accepts a backup when the main address serves bytes that
do not match the lock, because the accepted bytes are still the locked ones. A
mismatch can also be the first sign of a tampered upstream, so it must reach a
person even though the build is green. This tool reads the per-package reports,
writes the issue body and prints what the workflow should do with the issue:

  none     nothing to change
  open     no issue is open and there is a problem to report
  update   refresh the body; the packages listed are the same
  comment  refresh the body and comment, because the list changed
  close    every source was checked and none has a problem

A package leaves the list only when a run checked it and found it clean. One
whose hosts were down, or that a stopped run did not reach, stays listed, and a
stopped run never closes the issue.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.package_inventory import load_source_locks

STATE = re.compile(r"<!-- source-alert: (\{.*?\}) -->")
KINDS = ("rejected", "mismatched")
MAX_DETAIL = 600
# GitHub refuses an issue body over 65,536 characters. A host-wide failure can
# reach that, and then the package names matter more than the details.
MAX_BODY = 60_000


def read_reports(directory: Path) -> tuple[dict[str, dict], bool]:
    """Every per-package report, and whether the run reached the end.

    ``source_pipeline.py`` writes ``unavailable.json`` only after the last
    package of a full run, so its absence means that the run was stopped.
    """
    reports = {}
    for path in sorted(directory.glob("*.json")):
        document = json.loads(path.read_text())
        if isinstance(document, dict) and "package" in document:
            reports[document["package"]] = document
    return reports, (directory / "unavailable.json").is_file()


def findings(reports: dict[str, dict]) -> dict[str, list[str]]:
    """Package names by kind: no usable source, or a backup had to be used."""
    return {
        "rejected": sorted(name for name, item in reports.items() if item.get("result") == "rejected"),
        "mismatched": sorted(
            name for name, item in reports.items()
            if item.get("result") == "accepted" and item.get("mismatches")
        ),
    }


def previous_findings(body: str, kinds: tuple[str, ...] = KINDS) -> dict[str, list[str]]:
    match = STATE.search(body)
    state = json.loads(match[1]) if match else {}
    return {kind: list(state.get(kind, [])) for kind in kinds}


def carry_over(current: dict, previous: dict, reports: dict[str, dict], locked: set[str]) -> dict[str, list[str]]:
    """This run's findings, plus earlier ones for packages it could not check.

    A package whose hosts were down has a report, but nobody saw its bytes, so
    it stays listed like one that a stopped run did not reach.
    """
    checked = {name for name, item in reports.items() if item.get("result") != "unavailable"}
    return {
        kind: sorted(set(current[kind]) | {name for name in previous[kind] if name in locked - checked})
        for kind in current
    }


def decide(state: dict, previous: dict, complete: bool, is_open: bool) -> str:
    if not is_open:
        return "open" if any(state.values()) else "none"
    if not complete:
        return "comment" if any(set(state[kind]) - set(previous[kind]) for kind in state) else "none"
    if not any(state.values()):
        return "close"
    return "update" if state == previous else "comment"


def code(text: object) -> str:
    """Text from an upstream server as inline code: no markup and no mentions."""
    flat = " ".join(str(text).replace("`", "'").split())
    return f"`{flat[:MAX_DETAIL]}{'…' if len(flat) > MAX_DETAIL else ''}`"


def render(reports: dict[str, dict], state: dict, checked: int, total: int, complete: bool, run_url: str,
           details: bool = True) -> str:
    lines = [
        "The scheduled source check found downloads that do not match their recorded SHA-512, "
        "or packages with no usable source.",
        "",
        f"Last run: {run_url} ({checked} of {total} packages checked"
        + (")." if complete else "; the run was stopped early, so this list may be incomplete)."),
        "",
    ]

    def section(kind: str, title: str, text: str, detail) -> None:
        if not state[kind]:
            return
        lines.extend([f"## {title}", "", text, ""])
        for name in state[kind]:
            if name in findings(reports)[kind]:
                lines.extend([f"- **{name}**", *(f"  - {item}" for item in detail(reports[name]) if details)])
            else:
                lines.append(f"- **{name}** (found by an earlier run; this one could not check it)")
        lines.append("")

    section(
        "rejected", "No usable source", "These packages cannot be built until this is fixed.",
        lambda item: [code(item.get("error", "no error recorded"))],
    )
    section(
        "mismatched", "Built from a backup",
        "A configured address served other bytes than the lock records. A backup served the recorded "
        "bytes, so builds use an unchanged source. **Find out why the bytes changed:** compare the "
        "unpacked files with the upstream tag. Do not record the new checksum before that.",
        lambda item: [
            f"{code(entry['url'])} served SHA-512 {code(entry['actual'])}, expected {code(entry['expected'])}"
            for entry in item["mismatches"]
        ] + [f"used instead: {code(item.get('resolved_url', 'unknown'))}"],
    )
    lines.extend([
        "See `docs/skills/supply-chain-provenance.md`. This issue closes itself after a complete run "
        "that finds no problem.",
        "",
        f"<!-- source-alert: {json.dumps(state, sort_keys=True)} -->",
        "",
    ])
    body = "\n".join(lines)
    if details and len(body) > MAX_BODY:
        return render(reports, state, checked, total, complete, run_url, details=False)
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config/upstream-sources.json"))
    parser.add_argument("--previous", type=Path, help="body of the open issue; omit when none is open")
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--output", type=Path, required=True, help="where to write the issue body")
    args = parser.parse_args(argv)

    reports, complete = read_reports(args.reports)
    current = findings(reports)
    previous = previous_findings(args.previous.read_text()) if args.previous else {kind: [] for kind in KINDS}
    locked = set(load_source_locks(args.config))
    state = carry_over(current, previous, reports, locked)
    action = decide(state, previous, complete, args.previous is not None)
    args.output.write_text(render(reports, state, len(reports), len(locked), complete, args.run_url))
    print(action)
    return 0


if __name__ == "__main__":
    sys.exit(main())
