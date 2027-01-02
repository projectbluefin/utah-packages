#!/usr/bin/env python3
"""Decide whether the daily upstream bump may merge itself.

.github/workflows/bump-upstream-gate.yml builds the packages a bump pull
request changed and their direct BuildRequires consumers, through
rebuild-rpms.yml itself, and merges only when all bumped packages build and
no selected consumer fails. This file holds the decisions, so they
are tested rather than restated in shell:

    bump_gate.py plan --base REV --head REV
        print {"packages": [...]}: the recipes the bump changed. Exits 1 when
        the diff touches anything a bump may not (only the lock and the
        recipes are allowed: an automatic merge must never carry a pipeline
        or a workflow change), names a recipe the inventory does not know, or
        moves the lock entry of a package config/bump-review-only.txt lists
        (its upstream bytes land only through a human-reviewed pull request).

        A diff that changes nothing but config/bump-holds.json -- every bumped
        package failed and was held -- prints {"packages": [],
        "holds_only": true}: there is nothing to build, and merging it is
        what stops the next daily bump re-proposing the held versions.

    bump_gate.py decide --bumped JSON --build-list JSON --failed JSON
                        [--infra-failed JSON] [--source-failed JSON]
                        --result RESULT --sha SHA --run-url URL --comment FILE
                        --failed-output FILE --hold-output FILE
                        [--drop-output FILE] [--providers JSON]
                        [--holds-only] [--branch BRANCH]
        exit 0 only when the build job succeeded, every bumped package was
        selected, and none failed (or, with --holds-only, when nothing was
        bumped and nothing was built). Otherwise exit 1 and write the pull
        request comment naming why, with a marker so a repeat of the same
        verdict on the same commit is not posted twice. --hold-output gets
        the bumped packages to hold and --drop-output gets the bumped packages
        to drop without holding because a primary source download (their own,
        or a direct consumer's) left them unchecked, non-empty
        only on bump/upstream-sources and only when every failure is a bumped
        package or a direct consumer attributable to at least one bumped
        provider (see trimmable).

    bump_gate.py trim --head SHA --base REV [--hold JSON] [--drop JSON]
                      --run-url URL
        in a checkout of SHA, take the held and dropped packages' lock entries
        and recipe directories back to REV, and record each held package in
        config/bump-holds.json with the version that failed (dropped packages
        are not held, so the next daily bump retries them). The result is a
        strict subset of the bump plus any holds, for the caller to commit,
        push on top of SHA, and gate again.

    bump_gate.py carry-holds --base REV --main REV --branch REV
        merge holds added or updated on an open bump PR branch (relative to
        the merge base) into the working tree's config/bump-holds.json, so a
        scheduled bump run does not lose unmerged gate holds when the previous
        bump PR did not merge.

    bump_gate.py drop-carried-holds --main REV
        remove only holds carried from the open daily bump PR, restoring an
        updated hold to its main value but keeping deletions made by --apply.

    bump_gate.py seen --sha SHA --failed JSON < comment-bodies
        exit 0 when a comment with this exact verdict was already posted.
        Reads the pull request's comment bodies as raw text on stdin.

    bump_gate.py requeue --branch BRANCH --prs FILE --pull FILE --runs FILE
                         --behind N
        exit 0 when bump-upstream-requeue.yml should merge main into the
        daily bump's branch and gate it again: the merge queue dropped the
        open bump for failed checks, no gate is running or has started since,
        and main has moved on. Otherwise exit 1 and say why. It decides only
        whether to gate again; the gate still decides whether to merge.

Fail closed throughout: anything the gate cannot account for -- a missing
output, a skipped build, a package that was never selected -- is a reason
not to merge.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCK = "config/upstream-sources.json"
# Bumps the gate refused, by package and version. upstream_bump.py does not
# propose a held version again; a newer release, or a human deleting the
# entry, releases the hold. Only bump/upstream-sources uses holds: Rawhide
# recipe re-imports do not read this file.
HOLDS = "config/bump-holds.json"
HOLD_BRANCH = "bump/upstream-sources"
# Packages whose upstream bytes never self-merge. A bump pins the SHA-512 of
# whatever the forge serves at bump time -- nothing but the forge vouches for
# it -- so a release-side compromise (a replaced release asset, a stolen
# maintainer account) of a package that runs as root or in the boot chain
# would be built, signed and published to latest within a day with no human
# looking. upstream_bump.py reports these for review instead of applying
# them, and the gate refuses a bump pull request that moves one of their lock
# entries, whoever pushed it. The file itself is outside ALLOWED, so no
# self-merging pull request can shorten it.
REVIEW_ONLY = "config/bump-review-only.txt"
MULTIMEDIA_REPORT = "reports/multimedia-closure.json"
# Exactly what bump-upstream-sources.yml commits (create-pull-request add-paths).
ALLOWED = (LOCK, HOLDS, MULTIMEDIA_REPORT, "packages/")
MARKER = re.compile(r"<!-- bump-gate: sha=([0-9a-f]+) failed=(\[.*?\]) -->")


def disallowed(paths: list[str]) -> list[str]:
    """Changed paths outside what a bump commits."""
    return sorted(
        path for path in paths
        if path and path not in (LOCK, HOLDS, MULTIMEDIA_REPORT) and not path.startswith("packages/")
    )


def parse_holds(text: str | None) -> dict[str, dict]:
    """{name: {"version", "run", ...}} from config/bump-holds.json text.

    Missing or empty is no holds. Anything malformed raises ValueError: a
    holds file nobody can read must stop the gate, not release every hold.
    """
    if not text or not text.strip():
        return {}
    document = json.loads(text)
    holds = document.get("holds") if isinstance(document, dict) else None
    if not isinstance(holds, dict):
        raise ValueError(f"{HOLDS}: expected an object with a \"holds\" object")
    for name, hold in holds.items():
        if not isinstance(hold, dict) or not isinstance(hold.get("version"), str) \
                or not hold["version"] or not isinstance(hold.get("run", ""), str):
            raise ValueError(f"{HOLDS}: hold for {name!r} needs a version string")
    return holds


def load_holds(root: Path) -> dict[str, dict]:
    path = root / HOLDS
    return parse_holds(path.read_text() if path.is_file() else None)


def parse_review_only(text: str | None) -> set[str]:
    """Package names from config/bump-review-only.txt text; `#` starts a comment."""
    names = set()
    for line in (text or "").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            names.add(stripped)
    return names


def load_review_only(root: Path) -> set[str]:
    path = root / REVIEW_ONLY
    return parse_review_only(path.read_text() if path.is_file() else None)


def moved(base: dict[str, dict], head: dict[str, dict]) -> set[str]:
    """Packages whose lock entry differs between base and head: the bytes moved."""
    return {name for name, entry in head.items() if base.get(name) != entry}


def dump_holds(holds: dict[str, dict]) -> str:
    return json.dumps({"holds": dict(sorted(holds.items()))}, indent=2) + "\n"


def locks_by_name(document: dict | None) -> dict[str, dict]:
    return {entry["name"]: entry for entry in (document or {}).get("packages", [])}


def bumped(base: dict[str, dict], head: dict[str, dict], paths: list[str]) -> list[str]:
    """Recipes whose lock entry or recipe directory changed between base and head."""
    names = moved(base, head)
    names |= {name for name in base if name not in head}
    for path in paths:
        parts = path.split("/")
        if parts[0] == "packages" and len(parts) > 2:
            names.add(parts[1])
    return sorted(names)


@dataclass
class Verdict:
    ok: bool
    failed: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    outage: list[str] = field(default_factory=list)
    source_failed: list[str] = field(default_factory=list)


def _names(raw: str) -> list[str] | None:
    """A JSON array of names, or None when the output is missing or malformed."""
    try:
        value = json.loads(raw or "null")
    except json.JSONDecodeError:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return value


def _provider_map(raw: str) -> dict[str, set[str]] | None:
    """Consumer -> bumped providers from the graph used to select builds."""
    try:
        value = json.loads(raw or "null")
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict) or any(
        not isinstance(consumer, str)
        or not isinstance(providers, list)
        or not all(isinstance(provider, str) for provider in providers)
        for consumer, providers in value.items()
    ):
        return None
    return {consumer: set(providers) for consumer, providers in value.items()}


def verdict(bumped_raw: str, build_list_raw: str, failed_raw: str, result: str,
            infra_failed_raw: str = "[]", source_failed_raw: str = "[]") -> Verdict:
    """Require a successful run that selected every bump and had no failures."""
    wanted = _names(bumped_raw)
    build_list = _names(build_list_raw)
    failed = _names(failed_raw)
    infra = _names(infra_failed_raw)
    source = _names(source_failed_raw)
    reasons = []
    if not wanted:
        reasons.append("no bumped packages were named, so there is nothing the build proved")
    if result != "success":
        reasons.append(f"the build job concluded `{result or 'unknown'}`, not `success`")
    if build_list is None:
        reasons.append("the build did not report which packages it selected")
    if failed is None:
        reasons.append("the build did not report which packages failed")
    if infra is None:
        reasons.append("the build did not report which packages failed on the network")
    if source is None:
        reasons.append("the build did not report which packages failed downloading their source")
    outage = sorted(set(infra or []))
    if outage:
        reasons.append(
            "packages failed downloading their build root, before any build ran -- "
            "a package-server outage, not a recipe failure: "
            + ", ".join(f"`{n}`" for n in outage)
        )
    source_outage = sorted(set(source or []) - set(outage))
    if source_outage:
        reasons.append(
            "packages failed downloading their source, before any build ran "
            "(an upstream outage, or a source file that does not match its lock): "
            + ", ".join(f"`{n}`" for n in source_outage)
        )
    non_build = set(outage) | set(source_outage)
    names = sorted((set(failed or []) - non_build) & set(wanted or [])) if failed else []
    if names:
        reasons.append("bumped packages failed to build: " + ", ".join(f"`{n}`" for n in names))
    if failed:
        other = sorted(set(failed) - set(wanted or []) - non_build)
        if other:
            reasons.append("other packages failed in the same run: " + ", ".join(f"`{n}`" for n in other))
    if wanted and build_list is not None:
        missing = sorted(set(wanted) - set(build_list))
        if missing:
            reasons.append(
                "bumped packages were not selected, so nothing built them: "
                + ", ".join(f"`{n}`" for n in missing)
            )
    return Verdict(
        ok=not reasons,
        failed=sorted(failed or []),
        reasons=reasons,
        outage=outage,
        source_failed=source_outage,
    )


def holds_only_verdict(bumped_raw: str, result: str) -> Verdict:
    """A holds-only diff: merge only if the plan named nothing and nothing built."""
    reasons = []
    if _names(bumped_raw) != []:
        reasons.append("a holds-only change must name no bumped packages")
    if result != "skipped":
        reasons.append(f"a holds-only change builds nothing, but the build job concluded `{result or 'unknown'}`")
    return Verdict(ok=not reasons, reasons=reasons)


def trimmable(bumped_raw: str, build_list_raw: str, failed_raw: str, result: str,
              infra_failed_raw: str = "[]", source_failed_raw: str = "[]",
              branch: str = HOLD_BRANCH,
              providers: dict[str, set[str]] | None = None) -> tuple[list[str], list[str]]:
    """Return ``(hold, drop)`` for trimming a failed bump, or ``([], [])`` to trim nothing.

    Only on bump/upstream-sources (Rawhide recipe re-imports do not read
    config/bump-holds.json, so a failed Rawhide build leaves its PR open with
    a comment), and only when the failure is fully accounted for: the build
    ran to a verdict (success or failure, not cancelled or skipped), reported
    every output, selected every bumped package, and every failure can be
    attributed to a bumped package. A failed direct consumer is attributed
    only through the BuildRequires graph used to select it; an unknown or
    unrelated failure keeps the whole verdict open for a human.

    A shared package-server outage (``infra_failed``) affects every build root,
    so if any package failed that way, hold and drop nothing and let the next
    daily bump retry (#1179). A primary source download failure
    (``source_failed``) belongs to that package alone (#1663): it is returned
    in ``drop`` (reverted without holding so tomorrow's bump retries it), while
    real build failures stay in ``hold``. When every bumped package failed its
    source download and nothing is held, trimming would leave an empty diff, so
    return ``([], [])`` and leave the pull request open.

    A direct consumer whose source download failed never built, so it says
    nothing against the providers it BuildRequires and leaves them unchecked:
    they are dropped too, unless a build failure also holds them.
    """
    if branch != HOLD_BRANCH:
        return [], []
    wanted = _names(bumped_raw)
    build_list = _names(build_list_raw)
    failed = _names(failed_raw)
    infra = _names(infra_failed_raw)
    source = _names(source_failed_raw)
    if not wanted or build_list is None or failed is None or infra is None or source is None or infra:
        return [], []
    if result not in ("success", "failure"):
        return [], []
    wanted_set = set(wanted)
    failed_set = set(failed)
    source_set = set(source)
    if wanted_set - set(build_list) or failed_set - set(build_list) or not failed_set:
        return [], []
    if source_set - failed_set:
        return [], []
    blamed = failed_set & wanted_set - source_set
    unchecked = source_set & wanted_set
    for consumer in failed_set - wanted_set:
        culprits = (providers or {}).get(consumer, set()) & wanted_set
        if not culprits:
            return [], []
        (unchecked if consumer in source_set else blamed).update(culprits)
    # A provider whose own source failed never built: nothing can hold it.
    hold = sorted(blamed - source_set)
    drop = sorted(unchecked - set(hold))
    if not hold and set(drop) == wanted_set:
        return [], []
    return hold, drop


def holdable(bumped_raw: str, build_list_raw: str, failed_raw: str, result: str,
             infra_failed_raw: str = "[]", branch: str = HOLD_BRANCH,
             providers: dict[str, set[str]] | None = None,
             source_failed_raw: str = "[]") -> list[str]:
    """The bumped packages to hold so the rest can merge, or [] to hold none."""
    return trimmable(
        bumped_raw, build_list_raw, failed_raw, result,
        infra_failed_raw=infra_failed_raw,
        source_failed_raw=source_failed_raw,
        branch=branch,
        providers=providers,
    )[0]


def marker(sha: str, failed: list[str]) -> str:
    return f"<!-- bump-gate: sha={sha} failed={json.dumps(sorted(failed), separators=(',', ':'))} -->"


def already_posted(text: str, sha: str, failed: list[str]) -> bool:
    """Whether `text` (every earlier comment) carries this exact verdict's marker."""
    want = (sha, sorted(failed))
    return any(
        (match.group(1), sorted(json.loads(match.group(2)))) == want
        for match in MARKER.finditer(text or "")
    )


SHA512_MISMATCH_WARNING = (
    " If a build log shows `SHA-512 mismatch`, compare the file with the "
    "upstream tag before re-pinning: it can be a tampered upstream."
)


def comment(result: Verdict, sha: str, run_url: str, held: list[str] | None = None,
            branch: str = HOLD_BRANCH, dropped: list[str] | None = None) -> str:
    if held and dropped:
        after = (
            "Nothing was merged or published. The gate is holding "
            + ", ".join(f"`{n}`" for n in held)
            + f" in `{HOLDS}` at the version that failed, dropping "
            + ", ".join(f"`{n}`" for n in dropped)
            + " from this pull request without holding them (a source download, "
            "theirs or a direct consumer's, failed, so the next daily bump will "
            "retry them), and gating the rest again on a new commit. A held version "
            "is not proposed again; a newer upstream release retries it, and "
            "deleting its entry (in a pull request that also fixes the "
            "recipe) releases it sooner."
            + SHA512_MISMATCH_WARNING
        )
    elif held:
        after = (
            "Nothing was merged or published. The gate is holding "
            + ", ".join(f"`{n}`" for n in held)
            + f" in `{HOLDS}` at the version that failed, taking those packages "
            "out of this pull request, and gating the rest again on a new commit. "
            "A held version is not proposed again; a newer upstream release "
            "retries it, and deleting its entry (in a pull request that also "
            "fixes the recipe) releases it sooner."
        )
    elif dropped:
        after = (
            "Nothing was merged, published or held. The gate is dropping "
            + ", ".join(f"`{n}`" for n in dropped)
            + " from this pull request without holding them (a source download, "
            "theirs or a direct consumer's, failed, so their new versions were "
            "not fully checked and the next daily bump will retry them) and "
            "gating the rest again on a new commit."
            + SHA512_MISMATCH_WARNING
        )
    elif result.outage and result.source_failed:
        after = (
            "Nothing was merged, published or held. The packages above could "
            "not download what they need, so they never got a build and "
            "nothing is known about their new versions. The next daily bump "
            "retries them."
            + SHA512_MISMATCH_WARNING
        )
    elif result.outage:
        after = (
            "Nothing was merged, published or held. The package server was not "
            "answering, so the packages above never got a build and nothing is "
            "known about their new versions. The next daily bump retries them; "
            "nothing needs fixing in their recipes for that."
        )
    elif result.source_failed:
        after = (
            "Nothing was merged, published or held. The packages above could "
            "not download their sources, so they never got a build and "
            "nothing is known about their new versions. The next daily bump "
            "retries them."
            + SHA512_MISMATCH_WARNING
        )
    else:
        target = branch or HOLD_BRANCH
        after = (
            "Nothing was merged or published. The next daily bump retries the gate; "
            "a fix to a failing recipe goes in its own pull request, and this one "
            "can then be gated again by dispatching `bump-upstream-gate.yml` on "
            f"`{target}` with this pull request number."
        )
    lines = [
        f"The bump gate did not merge this pull request at `{sha[:12]}`.",
        "",
        *[f"- {reason}" for reason in result.reasons],
        "",
        f"Build: {run_url}",
        "",
        after,
        "",
        marker(sha, result.failed),
    ]
    return "\n".join(lines) + "\n"


# The branches bump-upstream-gate.yml merges by itself (its plan job's if).
GATED_BRANCHES = (HOLD_BRANCH, "bump/rawhide-imports")


def _when(stamp: object) -> datetime | None:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def requeue(branch: str, prs: object, pull: object, runs: object, behind: int) -> tuple[bool, str]:
    """Whether a daily bump the merge queue dropped should be gated again.

    The queue drops a gated bump when main changed a pipeline path after the
    gate's Canary ran: the queue's Canary refuses a group whose pipeline
    differs from the pull request head, and asks for the branch to be
    updated (utah-packages#1259). Merging main into the branch and gating it
    again is the fix. Anything else is left for a person or the next daily
    bump: a drop for another reason, a gate already running or started since
    the drop, and a branch already up to date with main, where updating
    cannot change what the queue saw.
    """
    if branch not in GATED_BRANCHES:
        return False, f"{branch} is not a branch the gate merges"
    if not isinstance(prs, list) or len(prs) != 1 or not isinstance(prs[0], dict):
        return False, f"there is not exactly one open {branch} pull request"
    pr = prs[0]
    if (pr.get("state") != "OPEN" or pr.get("baseRefName") != "main"
            or pr.get("headRefName") != branch or pr.get("isCrossRepository") is not False):
        return False, f"pull request {pr.get('number')} is not the open same-repository {branch} bump into main"
    if not isinstance(pull, dict) or pull.get("headRefOid") != pr.get("headRefOid"):
        return False, "the pull request moved while it was read"
    if pull.get("mergeQueueEntry") is not None:
        return False, "the pull request is in the merge queue"
    events = [node for node in (pull.get("timelineItems") or {}).get("nodes") or []
              if isinstance(node, dict) and _when(node.get("createdAt"))]
    events.sort(key=lambda node: _when(node["createdAt"]))
    if not events or events[-1].get("__typename") != "RemovedFromMergeQueueEvent":
        return False, "the merge queue has not dropped the pull request since it was last queued"
    dropped = events[-1]
    if str(dropped.get("reason") or "").lower() != "failed_checks":
        return False, f"the merge queue dropped it for {dropped.get('reason') or 'no stated reason'}, not failed checks"
    if not isinstance(runs, list):
        return False, "the gate's runs could not be read"
    removed_at = _when(dropped["createdAt"])
    for run in runs:
        if not isinstance(run, dict):
            return False, "the gate's runs could not be read"
        if run.get("status") != "completed":
            return False, f"gate run {run.get('id')} is still {run.get('status')}"
        started = _when(run.get("created_at"))
        if started is None or started >= removed_at:
            return False, f"gate run {run.get('id')} started after the drop"
    if behind <= 0:
        return False, "the branch is up to date with main; updating it cannot change the queue's verdict"
    return True, (f"the merge queue dropped pull request {pr['number']} for failed checks "
                  f"and main is {behind} commit(s) ahead; gating it again")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True,
                          capture_output=True, text=True).stdout


def _show(rev: str, path: str) -> str | None:
    try:
        return _git("show", f"{rev}:{path}")
    except subprocess.CalledProcessError:
        return None


def _lock_at(rev: str) -> dict | None:
    text = _show(rev, LOCK)
    return json.loads(text) if text is not None else None


def trim(base: str, head: str, held: list[str], run_url: str,
         dropped: list[str] | None = None) -> dict[str, dict]:
    """Take held and dropped packages out of the checkout of `head`; record holds.

    Every package in `held` or `dropped` returns to `base` exactly (its lock
    entry and recipe directory), so what is left is a subset of what the gate
    already judged. Only `held` packages are written to config/bump-holds.json;
    `dropped` packages stay unheld so the next daily bump retries them. Returns
    the holds mapping.
    """
    held_set = set(held)
    dropped_set = set(dropped or [])
    overlap = sorted(held_set & dropped_set)
    if overlap:
        raise ValueError(f"cannot both hold and drop: {', '.join(overlap)}")
    removed = sorted(held_set | dropped_set)
    if not removed:
        raise ValueError("nothing to hold or drop")
    head_lock = _lock_at(head)
    if head_lock is None:
        raise ValueError(f"{head} has no {LOCK}")
    base_entries = locks_by_name(_lock_at(base))
    head_entries = locks_by_name(head_lock)
    unknown = sorted(set(removed) - set(head_entries))
    if unknown:
        raise ValueError(f"cannot trim what the head lock does not carry: {', '.join(unknown)}")
    packages = []
    for entry in head_lock.get("packages", []):
        if entry["name"] not in removed:
            packages.append(entry)
        elif entry["name"] in base_entries:
            packages.append(base_entries[entry["name"]])
    head_lock["packages"] = packages
    (ROOT / LOCK).write_text(json.dumps(head_lock, indent=2) + "\n")
    for name in removed:
        directory = f"packages/{name}"
        _git("rm", "-r", "-q", "--ignore-unmatch", "--", directory)
        if _git("ls-tree", "-d", "--name-only", base, "--", directory).strip():
            _git("checkout", base, "--", directory)

    holds = parse_holds((ROOT / HOLDS).read_text() if (ROOT / HOLDS).is_file() else None)
    if held:
        for name in held:
            holds[name] = {"version": head_entries[name]["version"], "run": run_url}
        (ROOT / HOLDS).write_text(dump_holds(holds))
    # A trimmed package returns to its base version, so the committed
    # multimedia-closure report (one locked version per recipe) would go stale
    # and fail the report check on the next gate. Regenerate it and stage it
    # with the trim, exactly as the initial-bump workflow does.
    if (ROOT / "config" / "multimedia-closure.toml").is_file():
        subprocess.run(
            ["python3", str(Path(__file__).resolve().parent / "multimedia_closure.py"),
             "--root", str(ROOT), "--output", str(ROOT / MULTIMEDIA_REPORT)],
            check=True, cwd=ROOT,
        )
        _git("add", "--", MULTIMEDIA_REPORT)
    return holds


def merge_holds(
    base_holds: dict[str, dict],
    main_holds: dict[str, dict],
    branch_holds: dict[str, dict],
    base_locks: dict[str, dict],
    main_locks: dict[str, dict],
) -> tuple[dict[str, dict], list[str]]:
    """Carry holds added or updated on an unmerged bump branch onto main.

    When the bump gate trims failing packages on bump/upstream-sources and that
    pull request does not merge before the next scheduled bump run, the new
    holds live only on the open PR branch. Merging them relative to the merge
    base preserves gate holds without resurrecting holds deleted or updated on
    main, and without carrying a hold for a package whose lock on main has
    already moved or been removed.
    """
    merged = dict(main_holds)
    carried: list[str] = []
    for name, hold in sorted(branch_holds.items()):
        if base_holds.get(name) == hold:
            continue
        if main_holds.get(name) != base_holds.get(name):
            continue
        main_entry = main_locks.get(name)
        if main_entry is None:
            continue
        base_entry = base_locks.get(name)
        if base_entry is not None and main_entry.get("version") != base_entry.get("version"):
            continue
        if main_entry.get("version") == hold["version"]:
            continue
        merged[name] = hold
        carried.append(name)
    return merged, carried


def carry_holds(base: str, main_ref: str, branch: str) -> list[str]:
    """Merge unmerged holds from `branch` into the working tree's holds file."""
    base_holds = parse_holds(_show(base, HOLDS))
    main_holds = parse_holds(_show(main_ref, HOLDS))
    branch_holds = parse_holds(_show(branch, HOLDS))
    base_locks = locks_by_name(_lock_at(base))
    main_locks = locks_by_name(_lock_at(main_ref))
    merged, carried = merge_holds(
        base_holds, main_holds, branch_holds, base_locks, main_locks
    )
    if carried:
        (ROOT / HOLDS).write_text(dump_holds(merged))
    return carried


def without_carried_holds(
    main_holds: dict[str, dict], current_holds: dict[str, dict]
) -> tuple[dict[str, dict], list[str]]:
    """Remove holds carried from the daily PR while retaining --apply changes.

    A carried addition is absent from main and is removed. A carried update is
    restored to main's value. A hold missing from current_holds stays deleted:
    --apply may have retired it for a newly locked version.
    """
    cleaned = dict(current_holds)
    dropped: list[str] = []
    for name, hold in current_holds.items():
        if main_holds.get(name) == hold:
            continue
        dropped.append(name)
        if name in main_holds:
            cleaned[name] = main_holds[name]
        else:
            del cleaned[name]
    return cleaned, sorted(dropped)


def drop_carried_holds(main_ref: str) -> list[str]:
    """Drop carried hold changes from the working tree relative to main."""
    main_holds = parse_holds(_show(main_ref, HOLDS))
    current_holds = load_holds(ROOT)
    cleaned, dropped = without_carried_holds(main_holds, current_holds)
    if dropped:
        (ROOT / HOLDS).write_text(dump_holds(cleaned))
    return dropped


def _cli_plan(args: argparse.Namespace) -> int:
    paths = _git("diff", "--name-only", args.base, args.head).splitlines()
    bad = disallowed(paths)
    if bad:
        print("a bump may change only the lock and the recipes; this one also changes:",
              file=sys.stderr)
        for path in bad:
            print(f"  {path}", file=sys.stderr)
        return 1
    try:
        parse_holds(_show(args.head, HOLDS))
    except (ValueError, json.JSONDecodeError) as error:
        print(f"the holds file does not parse: {error}", file=sys.stderr)
        return 1
    head_lock, base_lock = _lock_at(args.head), _lock_at(args.base)
    head = locks_by_name(head_lock)
    base = locks_by_name(base_lock)
    # Read at the head: the list a human last reviewed. A bump that edits the
    # list is already refused above as a disallowed path.
    guarded = sorted(moved(base, head) & parse_review_only(_show(args.head, REVIEW_ONLY)))
    if guarded:
        print(f"{REVIEW_ONLY} lists these, so their upstream bytes land only through "
              f"a human-reviewed pull request, never this gate: {', '.join(guarded)}",
              file=sys.stderr)
        return 1
    names = bumped(base, head, paths)
    unknown = sorted(set(names) - set(head))
    if unknown:
        print(f"not in the head inventory, so the gate cannot build them: {', '.join(unknown)}",
              file=sys.stderr)
        return 1
    if not names:
        # The lock may differ in bytes (a trim rewrites it) but not in content.
        changed = {path for path in paths if path}
        if HOLDS in changed and changed <= {HOLDS, LOCK} and head_lock == base_lock:
            print(json.dumps({"packages": [], "holds_only": True}, separators=(",", ":")))
            return 0
        print("the diff changes no recipe; nothing to gate", file=sys.stderr)
        return 1
    print(json.dumps({"packages": names, "holds_only": False}, separators=(",", ":")))
    return 0


def _cli_decide(args: argparse.Namespace) -> int:
    if args.holds_only:
        result = holds_only_verdict(args.bumped, args.result)
        held: list[str] = []
        dropped: list[str] = []
    else:
        result = verdict(args.bumped, args.build_list, args.failed, args.result,
                         args.infra_failed, args.source_failed)
        held, dropped = trimmable(args.bumped, args.build_list, args.failed, args.result,
                                  args.infra_failed, args.source_failed, branch=args.branch,
                                  providers=_provider_map(args.providers))
    if result.ok:
        print("only holds changed; nothing to build" if args.holds_only
              else f"every bumped package built: {args.bumped}")
        return 0
    for reason in result.reasons:
        print(f"::error title=bump gate::{reason}")
    args.comment.write_text(
        comment(result, args.sha, args.run_url, held, branch=args.branch, dropped=dropped)
    )
    args.failed_output.write_text(json.dumps(result.failed))
    args.hold_output.write_text(json.dumps(held))
    if args.drop_output is not None:
        args.drop_output.write_text(json.dumps(dropped))
    return 1


def _cli_trim(args: argparse.Namespace) -> int:
    held = _names(args.hold)
    dropped = _names(args.drop)
    if held is None or dropped is None or (not held and not dropped):
        print("nothing to hold or drop", file=sys.stderr)
        return 1
    try:
        holds = trim(args.base, args.head, held, args.run_url, dropped=dropped)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    for name in held:
        print(f"held {name} at {holds[name]['version']}")
    for name in dropped:
        print(f"dropped {name}")
    return 0


def _cli_carry_holds(args: argparse.Namespace) -> int:
    try:
        carried = carry_holds(args.base, args.main, args.branch)
    except (ValueError, json.JSONDecodeError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    if carried:
        print(", ".join(carried))
    return 0


def _cli_drop_carried_holds(args: argparse.Namespace) -> int:
    try:
        dropped = drop_carried_holds(args.main)
    except (OSError, ValueError, json.JSONDecodeError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    if dropped:
        print(", ".join(dropped))
    return 0


def _cli_requeue(args: argparse.Namespace) -> int:
    try:
        documents = [json.loads(path.read_text()) for path in (args.prs, args.pull, args.runs)]
    except (OSError, json.JSONDecodeError) as error:
        print(f"not gating again: {error}")
        return 1
    prs, pull, runs = documents
    act, reason = requeue(args.branch, prs, pull, runs, args.behind)
    print(reason if act else f"not gating again: {reason}")
    return 0 if act else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    plan_cmd = commands.add_parser("plan")
    plan_cmd.add_argument("--base", required=True)
    plan_cmd.add_argument("--head", required=True)
    decide_cmd = commands.add_parser("decide")
    decide_cmd.add_argument("--bumped", required=True)
    decide_cmd.add_argument("--build-list", default="")
    decide_cmd.add_argument("--failed", default="")
    decide_cmd.add_argument("--infra-failed", default="[]")
    decide_cmd.add_argument("--providers", default="{}")
    decide_cmd.add_argument("--source-failed", default="[]")
    decide_cmd.add_argument("--result", default="")
    decide_cmd.add_argument("--sha", required=True)
    decide_cmd.add_argument("--run-url", required=True)
    decide_cmd.add_argument("--comment", type=Path, required=True)
    decide_cmd.add_argument("--failed-output", type=Path, required=True)
    decide_cmd.add_argument("--hold-output", type=Path, required=True)
    decide_cmd.add_argument("--drop-output", type=Path)
    decide_cmd.add_argument("--holds-only", action="store_true")
    decide_cmd.add_argument("--branch", default=HOLD_BRANCH)
    trim_cmd = commands.add_parser("trim")
    trim_cmd.add_argument("--base", required=True)
    trim_cmd.add_argument("--head", required=True)
    trim_cmd.add_argument("--hold", default="[]")
    trim_cmd.add_argument("--drop", default="[]")
    trim_cmd.add_argument("--run-url", required=True)
    carry_cmd = commands.add_parser("carry-holds")
    carry_cmd.add_argument("--base", required=True)
    carry_cmd.add_argument("--main", required=True)
    carry_cmd.add_argument("--branch", required=True)
    drop_cmd = commands.add_parser("drop-carried-holds")
    drop_cmd.add_argument("--main", required=True)
    seen_cmd = commands.add_parser("seen")
    seen_cmd.add_argument("--sha", required=True)
    seen_cmd.add_argument("--failed", required=True)
    requeue_cmd = commands.add_parser("requeue")
    requeue_cmd.add_argument("--branch", required=True)
    requeue_cmd.add_argument("--prs", type=Path, required=True)
    requeue_cmd.add_argument("--pull", type=Path, required=True)
    requeue_cmd.add_argument("--runs", type=Path, required=True)
    requeue_cmd.add_argument("--behind", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == "plan":
        return _cli_plan(args)
    if args.command == "decide":
        return _cli_decide(args)
    if args.command == "trim":
        return _cli_trim(args)
    if args.command == "carry-holds":
        return _cli_carry_holds(args)
    if args.command == "drop-carried-holds":
        return _cli_drop_carried_holds(args)
    if args.command == "requeue":
        return _cli_requeue(args)
    return 0 if already_posted(sys.stdin.read(), args.sha, json.loads(args.failed)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
