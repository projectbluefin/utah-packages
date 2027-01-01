#!/usr/bin/env python3
"""Check every backup download address against its lock, and report dead ones.

``source_pipeline.py`` tries ``fallback_urls`` only when the main address
fails, so a dead backup goes unnoticed until the day it is needed
(utah-packages#1604). ``check`` downloads every backup and writes one result per
address. ``report`` turns the results into the body of one tracking issue and
prints what the workflow should do with it, by the rules of ``source_alert.py``.

An address is one of:

  accepted     it served the locked bytes
  rejected     it answered, but not with the locked bytes: a build cannot use it
  unavailable  nobody saw what it serves: an outage, a throttle, a refusal or an unexpected response

Rejected addresses are reported as dead. Unexpected responses are tracked
separately in the same issue. Nothing here changes a lock.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import sys
import tempfile
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.package_inventory import load_source_locks
from tools.source_alert import KINDS, MAX_BODY, carry_over, code, decide, findings, previous_findings
from tools.source_pipeline import ChallengePage, UnavailableSource, digest, fetch

# After this many outages in a row, leave a host alone for the rest of the run.
# Most backups share one host: with it down, retrying each address would take
# hours, keep knocking on a struggling server, and never reach the other hosts.
HOST_OUTAGE_LIMIT = 3


def backups(locks: dict[str, dict]) -> dict[str, dict]:
    """Every backup address, keyed by package and a short hash of the URL.

    The key goes into the issue body to remember dead addresses between runs.
    A Fedora URL is about 300 characters, so all of them would not fit there.
    """
    return {
        f"{name}:{hashlib.sha256(url.encode()).hexdigest()[:12]}":
            {"package": name, "url": url, "sha512": lock["sha512"].lower()}
        for name, lock in locks.items()
        for url in lock.get("fallback_urls", [])
    }


def check_address(url: str, expected: str) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="check-backups-") as directory:
        target = Path(directory) / "backup"
        try:
            fetch(url, target, expected_sha512=expected)
        except ChallengePage as error:
            return {"result": "unavailable", "reason": "unexpected-response", "error": str(error)}
        except UnavailableSource as error:
            return {"result": "unavailable", "error": str(error)}
        except RuntimeError as error:
            # A 403 is usually a host that refuses CI runners for a while
            # (git.kernel.org did), so it does not show that the file is gone.
            refused = isinstance(error.__cause__, urllib.error.HTTPError) and error.__cause__.code == 403
            return {"result": "unavailable" if refused else "rejected", "error": str(error)}
        except (OSError, http.client.HTTPException) as error:
            # A broken connection that ``fetch`` does not classify.
            return {"result": "unavailable", "error": f"failed to fetch {url}: {error!r}"}
        actual = digest(target, "sha512")
    if actual != expected:
        return {"result": "rejected", "error": f"SHA-512 mismatch: expected {expected}, got {actual}"}
    return {"result": "accepted"}


def check(addresses: dict[str, dict], output: Path) -> None:
    """Check one address at a time, saving after each: a stopped run still reports."""
    results: dict[str, dict] = {}
    outages: dict[str, int] = {}
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(f"{output.name}.partial")
    for key, address in addresses.items():
        host = urllib.parse.urlsplit(address["url"]).netloc
        if outages.get(host, 0) >= HOST_OUTAGE_LIMIT:
            result = {"result": "unavailable",
                      "error": f"skipped: {host} failed {HOST_OUTAGE_LIMIT} times in a row"}
        else:
            result = check_address(address["url"], address["sha512"])
            outage = result["result"] == "unavailable" and result.get("reason") != "unexpected-response"
            outages[host] = outages.get(host, 0) + 1 if outage else 0
        results[key] = result
        partial.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
        partial.replace(output)
        print(json.dumps({"package": address["package"], "url": address["url"], **result}, sort_keys=True), flush=True)


def render(locks: dict[str, dict], addresses: dict[str, dict], results: dict[str, dict], state: dict,
           run_url: str, details: bool = True) -> str:
    dead = set(state["rejected"])
    by_package: dict[str, list[str]] = {}
    for key, address in addresses.items():
        by_package.setdefault(address["package"], []).append(key)
    without_working = [name for name, keys in by_package.items() if dead.issuperset(keys)]
    partly_dead = [name for name, keys in by_package.items() if dead.intersection(keys) and name not in without_working]
    # A generated source must not have a backup, and some recipes have no source.
    never_had = sorted(name for name, lock in locks.items()
                       if ("url" in lock or "url_template" in lock) and name not in by_package)
    unreachable: dict[str, int] = {}
    unexpected = state["unexpected"]
    unexpected_count = 0
    for key, result in results.items():
        if result.get("reason") == "unexpected-response":
            unexpected_count += 1
        elif result["result"] == "unavailable":
            host = urllib.parse.urlsplit(addresses[key]["url"]).netloc
            unreachable[host] = unreachable.get(host, 0) + 1

    lines = [
        "The scheduled backup check downloads every backup address in `config/upstream-sources.json` "
        "and compares the file with the recorded SHA-512.",
        "",
        f"Last run: {run_url} ({len(results) - sum(unreachable.values()) - unexpected_count} of {len(addresses)} addresses checked"
        + (")." if len(results) == len(addresses) else "; the run was stopped early, so this list may be incomplete)."),
        "",
        f"- Dead backup addresses: {len(dead)}",
        f"- Packages whose every backup is dead: {len(without_working)}",
        f"- Packages that never had a backup: {len(never_had)}",
        "",
    ]

    def section(title: str, text: str, names: list[str]) -> None:
        if not names:
            return
        lines.extend([f"## {title}", "", text, ""])
        for name in sorted(names):
            lines.append(f"- **{name}**")
            for key in by_package[name] if details else []:
                if key not in dead:
                    continue
                error = results.get(key, {}).get("error") if results.get(key, {}).get("result") == "rejected" else None
                lines.append(f"  - {code(addresses[key]['url'])}: "
                             + (code(error) if error else "found by an earlier run; this one could not check it"))
        lines.append("")

    section("No working backup", "If the main address of one of these fails, the package cannot be built. "
            "Replace the address with one that serves the recorded bytes. Do not change the recorded SHA-512.",
            without_working)
    section("One backup is dead", "Another backup address of these packages is not known to be dead.", partly_dead)
    if unreachable:
        lines.extend([
            "## Could not be checked", "",
            "These hosts were down, or refused or throttled the check. That does not mean that a file is gone.", "",
            *(f"- {code(host)}: {count} addresses" for host, count in sorted(unreachable.items())), "",
        ])
    if unexpected:
        lines.extend([
            "## Unexpected responses", "",
            f"{len(unexpected)} addresses returned a web page or an unexpected file type in this or an earlier run. "
            "These may be bot checks or missing-file pages. Review the addresses if this keeps happening.", "",
        ])
        for key in unexpected:
            address = addresses[key]
            if details:
                observed = results.get(key, {}).get("reason") == "unexpected-response"
                suffix = "" if observed else " (found by an earlier run; this one could not check it)"
                lines.append(f"- **{address['package']}**: {code(address['url'])}{suffix}")
        if not details:
            lines.append("See the run's check-backups-report artifact for the addresses and response details.")
        lines.append("")
    if never_had:
        lines.extend([
            f"<details><summary>{len(never_had)} packages never had a backup</summary>", "",
            ", ".join(never_had), "", "</details>", "",
        ])
    lines.extend([
        "See `docs/skills/supply-chain-provenance.md`. This issue closes itself after a run that checks "
        "every address and finds no dead backups or unexpected responses.",
        "",
        f"<!-- source-alert: {json.dumps(state, sort_keys=True)} -->",
        "",
    ])
    body = "\n".join(lines)
    if details and len(body) > MAX_BODY:
        return render(locks, addresses, results, state, run_url, details=False)
    return body


def report(locks: dict[str, dict], results: dict[str, dict], previous_body: str | None, run_url: str) -> tuple[str, str]:
    """What to do with the tracking issue, and its new body."""
    addresses = backups(locks)
    results = {key: result for key, result in results.items() if key in addresses}
    previous = previous_findings(previous_body or "", (*KINDS, "unexpected"))
    current = findings(results)
    current["unexpected"] = [key for key, result in results.items()
                             if result.get("reason") == "unexpected-response"]
    state = carry_over(current, previous, results, set(addresses))
    action = decide(state, previous, len(results) == len(addresses), previous_body is not None)
    if action == "close" and any(result["result"] == "unavailable" for result in results.values()):
        action = "update" if state == previous else "comment"
    return action, render(locks, addresses, results, state, run_url)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=Path("config/upstream-sources.json"))
    parser.add_argument("--results", type=Path, default=Path("reports/check-backups/results.json"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="download every backup and write the results")
    reporter = commands.add_parser("report", help="write the issue body and print the action")
    reporter.add_argument("--previous", type=Path, help="body of the open issue; omit when none is open")
    reporter.add_argument("--run-url", required=True)
    reporter.add_argument("--output", type=Path, required=True, help="where to write the issue body")
    args = parser.parse_args(argv)

    locks = load_source_locks(args.config)
    if args.command == "check":
        check(backups(locks), args.results)
        return 0
    action, body = report(locks, json.loads(args.results.read_text()),
                          args.previous.read_text() if args.previous else None, args.run_url)
    args.output.write_text(body)
    print(action)
    return 0


if __name__ == "__main__":
    sys.exit(main())
