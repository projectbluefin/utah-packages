#!/usr/bin/env python3
"""Report known vulnerabilities in libraries bundled inside generated sources (#1765).

Generated sources bundle dependencies that do not appear in repository lockfiles:
Rust crates vendored from upstream ``Cargo.lock`` files and portable Ruby inside
``brew-tarball``. This tool fetches each pinned input through the existing
pinned-digest code in ``tools/generated_sources.py``, extracts its bundled
library versions, and queries OSV's batch API.

Advisories marked ``informational: unmaintained`` are left out. Any fetch,
verification, archive or OSV failure marks that package ``not_checked``, never
clean: a previously affected package keeps its place in the tracking issue, and
a run with any ``not_checked`` package never closes the issue.

This tool only reports; it applies nothing and fails no pull request. When
``--output`` is given, it writes the issue body there and prints what the
workflow should do with the tracking issue:

  none     nothing to change
  open     no issue is open and something is affected
  update   refresh the body; the same advisories are reported
  comment  refresh the body and comment, because the list changed
  close    nothing is affected any more
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.generated_sources import (
    CARGO_LOCK_READERS,
    _brew_tarball_fetch,
    cargo_lock_packages,
)
from tools.package_inventory import load_source_locks

OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{id}"
OSV_BATCH_SIZE = 500
BREW_RUBY_VERSION_MEMBER = (
    "home/linuxbrew/.linuxbrew/Homebrew/Library/Homebrew/vendor/portable-ruby-version"
)
STATE = re.compile(r"<!-- generated-vulns: (\{.*?\}) -->")
USER_AGENT = "utah-packages-generated-vulns/1"
COVERED_SOURCES = frozenset(CARGO_LOCK_READERS) | {"brew-tarball"}


def _read_tar_member(stream, target: str) -> bytes:
    """Stream a tar archive until ``target`` is found and return its bytes."""
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            if member.name.removeprefix("./").lstrip("/") == target and member.isreg():
                handle = archive.extractfile(member)
                if handle is None:
                    break
                return handle.read()
    raise RuntimeError(f"archive lacks {target}")


def brew_ruby_version(archive: bytes) -> str:
    """Read Homebrew's ``portable-ruby-version`` out of ``homebrew.tar.zst``."""
    raw: bytes | None = None
    try:
        from compression import zstd  # Python 3.14+
    except ImportError:
        zstd = None
    if zstd is not None:
        with zstd.open(io.BytesIO(archive), "rb") as stream:
            raw = _read_tar_member(stream, BREW_RUBY_VERSION_MEMBER)
    else:
        try:
            import zstandard
        except ImportError:
            zstandard = None
        if zstandard is not None:
            with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(archive)) as stream:
                raw = _read_tar_member(stream, BREW_RUBY_VERSION_MEMBER)
        else:
            raw = _read_zstd_tar_member_cli(archive, BREW_RUBY_VERSION_MEMBER)
    version = raw.decode("utf-8").strip()
    if not version:
        raise RuntimeError(f"{BREW_RUBY_VERSION_MEMBER} is empty")
    return version


def _read_zstd_tar_member_cli(archive: bytes, target: str) -> bytes:
    """Decompress a ``.tar.zst`` stream via ``zstd -dc`` without buffering the tar."""
    with tempfile.NamedTemporaryFile(suffix=".tar.zst") as handle:
        handle.write(archive)
        handle.flush()
        try:
            proc = subprocess.Popen(
                ["zstd", "-dc", handle.name],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as error:
            raise RuntimeError(
                "cannot decompress zstd archive: install zstd or the zstandard module"
            ) from error
        found = False
        try:
            data = _read_tar_member(proc.stdout, target)
            found = True
            return data
        except Exception as error:
            stderr = b""
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                stderr = proc.stderr.read()
                proc.stderr.close()
            returncode = proc.wait()
            if returncode != 0:
                detail = stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"zstd decompression failed: {detail or returncode}") from error
            raise
        finally:
            if found:
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.poll() is None:
                    proc.terminate()
                if proc.stderr is not None:
                    proc.stderr.read()
                    proc.stderr.close()
                proc.wait()


def extract_dependencies(name: str, package_dir: Path) -> list[dict[str, str]]:
    """Return ``[{"name", "version", "ecosystem"}, ...]`` bundled by ``name``."""
    if name in CARGO_LOCK_READERS:
        lock_text = CARGO_LOCK_READERS[name](package_dir)
        return [
            {"name": crate["name"], "version": crate["version"], "ecosystem": "crates.io"}
            for crate in cargo_lock_packages(lock_text)
        ]
    if name == "brew-tarball":
        ruby_version = brew_ruby_version(_brew_tarball_fetch(package_dir))
        return [{"name": "ruby", "version": ruby_version, "ecosystem": "Bitnami"}]
    raise KeyError(f"no bundled dependency reader for {name}")


def _osv_post_batch(queries: list[dict], opener=urllib.request.urlopen) -> list[dict]:
    request = urllib.request.Request(
        OSV_BATCH_URL,
        data=json.dumps({"queries": queries}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with opener(request, timeout=30) as response:
        document = json.load(response)
    if not isinstance(document, dict) or not isinstance(document.get("results"), list):
        raise ValueError("OSV querybatch returned a malformed payload")
    results = document["results"]
    if len(results) != len(queries):
        raise ValueError(f"OSV querybatch returned {len(results)} results for {len(queries)} queries")
    return results


def osv_query_batch(
    dependencies: list[dict[str, str]], opener=urllib.request.urlopen
) -> list[list[str]]:
    """Query OSV's batch endpoint for each dependency and return advisory IDs per entry."""
    if not dependencies:
        return []
    all_ids: list[list[str]] = []
    for start in range(0, len(dependencies), OSV_BATCH_SIZE):
        chunk = dependencies[start:start + OSV_BATCH_SIZE]
        queries = [
            {
                "package": {"name": dep["name"], "ecosystem": dep["ecosystem"]},
                "version": dep["version"],
            }
            for dep in chunk
        ]
        results = _osv_post_batch(queries, opener=opener)
        for query, result in zip(queries, results):
            if not isinstance(result, dict):
                raise ValueError("OSV querybatch returned a non-object result entry")
            ids: set[str] = set()
            current = result
            while True:
                for vuln in current.get("vulns") or []:
                    if isinstance(vuln, dict) and isinstance(vuln.get("id"), str) and vuln["id"]:
                        ids.add(vuln["id"])
                token = current.get("next_page_token")
                if not token:
                    break
                paged = _osv_post_batch([{**query, "page_token": token}], opener=opener)
                current = paged[0]
                if not isinstance(current, dict):
                    raise ValueError("OSV querybatch page returned a non-object result entry")
            all_ids.append(sorted(ids))
    return all_ids


def osv_fetch_vuln(vuln_id: str, opener=urllib.request.urlopen) -> dict:
    """Fetch a single OSV advisory record so informational flags and fixes are known."""
    url = OSV_VULN_URL.format(id=urllib.parse.quote(vuln_id, safe=""))
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with opener(request, timeout=30) as response:
        document = json.load(response)
    if not isinstance(document, dict):
        raise ValueError(f"OSV vuln {vuln_id} returned a malformed payload")
    return document


def _matching_affected(advisory: dict, package_name: str | None, ecosystem: str | None) -> list[dict]:
    affected = advisory.get("affected")
    if not isinstance(affected, list):
        return []
    entries = [entry for entry in affected if isinstance(entry, dict)]
    if package_name is None:
        return entries
    matching = [
        entry
        for entry in entries
        if isinstance(entry.get("package"), dict)
        and entry["package"].get("name") == package_name
        and (ecosystem is None or entry["package"].get("ecosystem") == ecosystem)
    ]
    return matching or entries


def is_unmaintained(
    advisory: dict, package_name: str | None = None, ecosystem: str | None = None
) -> bool:
    """True when OSV marks the advisory ``informational: unmaintained``."""
    top = advisory.get("database_specific")
    if isinstance(top, dict) and top.get("informational") == "unmaintained":
        return True
    entries = _matching_affected(advisory, package_name, ecosystem)
    return bool(entries) and all(
        isinstance(entry.get("database_specific"), dict)
        and entry["database_specific"].get("informational") == "unmaintained"
        for entry in entries
    )


def fixed_versions(advisory: dict, package_name: str, ecosystem: str) -> list[str]:
    """Fixed versions listed by OSV for ``package_name``, deduplicated in order."""
    seen: list[str] = []
    for entry in _matching_affected(advisory, package_name, ecosystem):
        for rng in entry.get("ranges") or []:
            if not isinstance(rng, dict):
                continue
            for event in rng.get("events") or []:
                if isinstance(event, dict) and isinstance(event.get("fixed"), str):
                    version = event["fixed"]
                    if version not in seen:
                        seen.append(version)
    return seen


def _merge_aliased_findings(findings: list[dict]) -> list[dict]:
    """Merge findings for the same library and version that share an ID or alias."""
    by_dep: dict[tuple[str, str, str], list[dict]] = {}
    for finding in findings:
        key = (finding["ecosystem"], finding["library"], finding["version"])
        by_dep.setdefault(key, []).append(finding)

    merged: list[dict] = []
    for group in by_dep.values():
        clusters: list[tuple[set[str], list[dict]]] = []
        for finding in group:
            ids = {finding["id"], *finding.get("aliases", ())}
            matching = [idx for idx, (c_ids, _) in enumerate(clusters) if c_ids & ids]
            if not matching:
                clusters.append((set(ids), [finding]))
            else:
                first = matching[0]
                c_ids, c_items = clusters[first]
                c_ids.update(ids)
                c_items.append(finding)
                for idx in reversed(matching[1:]):
                    other_ids, other_items = clusters.pop(idx)
                    c_ids.update(other_ids)
                    c_items.extend(other_items)

        for _, items in clusters:
            items.sort(key=lambda item: (item["id"].startswith("GHSA-"), item["id"]))
            primary = items[0]
            vid = primary["id"]
            all_aliases = sorted(
                {
                    alias
                    for item in items
                    for alias in (item["id"], *item.get("aliases", ()))
                    if alias != vid
                }
            )
            fixed: list[str] = []
            for item in items:
                for ver in item.get("fixed") or ():
                    if ver not in fixed:
                        fixed.append(ver)
            summary = next((item["summary"] for item in items if item.get("summary")), "")
            merged.append({
                "library": primary["library"],
                "version": primary["version"],
                "ecosystem": primary["ecosystem"],
                "id": vid,
                "aliases": all_aliases,
                "fixed": fixed,
                "summary": summary,
            })
    return sorted(merged, key=lambda item: (item["library"], item["version"], item["id"]))


def query_osv(
    dependencies: list[dict[str, str]],
    opener=urllib.request.urlopen,
    cache: dict[str, dict] | None = None,
) -> list[dict]:
    """Query OSV for ``dependencies`` and return non-unmaintained findings."""
    batch_ids = osv_query_batch(dependencies, opener=opener)
    advisories = cache if cache is not None else {}
    for ids in batch_ids:
        for vid in ids:
            if vid not in advisories:
                advisories[vid] = osv_fetch_vuln(vid, opener=opener)
    findings: list[dict] = []
    for dep, ids in zip(dependencies, batch_ids):
        for vid in ids:
            advisory = advisories[vid]
            if is_unmaintained(advisory, dep["name"], dep["ecosystem"]):
                continue
            aliases = sorted(
                alias for alias in (advisory.get("aliases") or []) if isinstance(alias, str)
            )
            findings.append({
                "library": dep["name"],
                "version": dep["version"],
                "ecosystem": dep["ecosystem"],
                "id": vid,
                "aliases": aliases,
                "fixed": fixed_versions(advisory, dep["name"], dep["ecosystem"]),
                "summary": advisory.get("summary") or "",
            })
    return _merge_aliased_findings(findings)


def covered_packages(locks: dict[str, dict], selected: list[str] | None = None) -> list[str]:
    """Sorted generated packages that carry a Cargo.lock or bundled portable Ruby."""
    available = [
        name for name, entry in sorted(locks.items())
        if "generate" in entry and name in COVERED_SOURCES
    ]
    if not selected:
        return available
    unknown = sorted(set(selected) - set(available))
    if unknown:
        raise ValueError(f"not a covered generated source: {', '.join(unknown)}")
    return [name for name in available if name in set(selected)]


def scan(
    locks: dict[str, dict],
    packages_dir: Path,
    reader=None,
    osv_lookup=None,
    selected: list[str] | None = None,
) -> dict[str, dict]:
    """Check every covered generated source and classify each as vulnerable, clean or not_checked."""
    reader = reader or extract_dependencies
    if osv_lookup is None:
        cache: dict[str, dict] = {}
        osv_lookup = lambda deps: query_osv(deps, cache=cache)
    results: dict[str, dict] = {}
    for name in covered_packages(locks, selected):
        shipped = locks[name].get("version", "")
        try:
            deps = reader(name, packages_dir / name)
            findings = osv_lookup(deps)
        except (OSError, ValueError, RuntimeError, tarfile.TarError, KeyError, subprocess.SubprocessError) as error:
            results[name] = {
                "shipped": shipped,
                "state": "not_checked",
                "findings": [],
                "checked_count": 0,
                "error": str(error)[:200],
            }
            continue
        results[name] = {
            "shipped": shipped,
            "state": "vulnerable" if findings else "clean",
            "findings": findings,
            "checked_count": len(deps),
        }
    return results


def previous_state(body: str) -> dict[str, list[str]]:
    """Read the previously reported ``{package: [advisory_ids]}`` state from an issue body."""
    match = STATE.search(body)
    if not match:
        return {}
    raw = json.loads(match[1]).get("affected", {})
    return {
        name: sorted({str(vid) for vid in ids})
        for name, ids in sorted(raw.items())
        if ids
    }


def merged_affected(
    results: dict[str, dict], previous: dict[str, list[str]]
) -> dict[str, list[str]]:
    """Combine current findings with earlier findings for packages this run could not check."""
    affected: dict[str, list[str]] = {}
    for name, item in sorted(results.items()):
        if item["state"] == "vulnerable":
            prior = set(previous.get(name, ()))
            current_ids = {finding["id"] for finding in item["findings"]}
            unclaimed_prior = prior - current_ids
            ids: set[str] = set()
            for finding in item["findings"]:
                vid = finding["id"]
                if vid in prior:
                    ids.add(vid)
                else:
                    matched_prior = unclaimed_prior & set(finding.get("aliases") or ())
                    ids.add(min(matched_prior) if matched_prior else vid)
            if ids:
                affected[name] = sorted(ids)
        elif item["state"] == "not_checked" and name in previous:
            affected[name] = list(previous[name])
    return affected


def decide(
    affected: dict[str, list[str]],
    previous: dict[str, list[str]],
    not_checked: bool,
    is_open: bool,
) -> str:
    """Choose the tracking-issue action. Any unchecked package prevents closing."""
    if not is_open:
        return "open" if affected else "none"
    if not_checked:
        has_new = any(
            set(ids) - set(previous.get(name, ()))
            for name, ids in affected.items()
        )
        return "comment" if has_new else "none"
    if not affected:
        return "close"
    return "update" if affected == previous else "comment"


def _format_advisory(finding: dict) -> str:
    vid = finding["id"]
    link = f"[{vid}](https://osv.dev/vulnerability/{vid})"
    aliases = [
        alias for alias in finding.get("aliases", [])
        if alias.startswith(("CVE-", "GHSA-")) and alias != vid
    ]
    if aliases:
        return f"{link} ({', '.join(aliases)})"
    return link


def render(results: dict[str, dict], affected: dict[str, list[str]], run_url: str = "") -> str:
    """Render the tracking issue body from scan results and merged affected state."""
    lines = [
        "These generated sources bundle libraries outside the repository's own lock files "
        "(vendored Rust crates from `Cargo.lock` and portable Ruby in `brew-tarball`). "
        "Each entry below has a published advisory in OSV (`informational: unmaintained` "
        "notices are left out).",
        "",
    ]
    if run_url:
        lines += [f"Last run: {run_url}. Nothing here is applied automatically.", ""]
    if affected:
        lines += [
            "## Affected",
            "",
            "| Package | Shipped | Library | Advisory | Fixed in |",
            "|---|---|---|---|---|",
        ]
        for name in sorted(affected):
            item = results.get(name)
            if item and item["state"] == "vulnerable":
                for finding in item["findings"]:
                    fixed = ", ".join(finding.get("fixed") or []) or "none listed"
                    lib = f"`{finding['library']}` {finding['version']}"
                    lines.append(
                        f"| {name} | {item['shipped']} | {lib} | "
                        f"{_format_advisory(finding)} | {fixed} |"
                    )
            else:
                shipped = item["shipped"] if item else ""
                prior_ids = ", ".join(affected[name])
                lines.append(
                    f"| {name} | {shipped} | | {prior_ids} | "
                    "found by an earlier run; this run could not check it |"
                )
        lines.append("")
    unchecked = [(name, item) for name, item in sorted(results.items()) if item["state"] == "not_checked"]
    if unchecked:
        lines += ["## Not checked", ""]
        for name, item in unchecked:
            detail = item.get("error") or "lookup failed"
            lines.append(f"- `{name}`: {detail}")
        lines.append("")
    clean = [(name, item) for name, item in sorted(results.items()) if item["state"] == "clean"]
    if clean:
        lines += [
            "## Clean",
            "",
            ", ".join(f"`{name}` ({item['checked_count']})" for name, item in clean),
            "",
        ]
    lines += [
        "This issue closes itself after a complete run that finds no affected package.",
        "",
        f"<!-- generated-vulns: {json.dumps({'affected': affected}, sort_keys=True)} -->",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=Path("config/upstream-sources.json"))
    parser.add_argument("--packages-dir", type=Path, default=Path("packages"))
    parser.add_argument(
        "--package", action="append", dest="packages", help="limit the scan to named generated source(s)"
    )
    parser.add_argument("--previous", type=Path, help="body of the open issue; omit when none is open")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--output", type=Path, help="where to write the issue body; prints action when set")
    args = parser.parse_args(argv)

    results = scan(load_source_locks(args.config), args.packages_dir, selected=args.packages)
    previous = previous_state(args.previous.read_text()) if args.previous else {}
    affected = merged_affected(results, previous)
    not_checked = any(item["state"] == "not_checked" for item in results.values())
    action = decide(affected, previous, not_checked, args.previous is not None)
    body = render(results, affected, args.run_url)
    if args.output is not None:
        args.output.write_text(body)
        print(action)
    else:
        print(body, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
