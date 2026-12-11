#!/usr/bin/env python3
"""Decisions for running Canary on a fork pull request a maintainer reviewed.

A fork pull request cannot publish the canary image: its token has no
``packages: write``. ``canary-fork-pr.yml`` is the maintainer's button. It copies
the pull request's head commit into ``canary/pr-<N>`` in this repository and
dispatches ``canary.yml`` there, so the required ``Canary`` check lands on the
very commit the pull request is at.

This module only decides whether that copy is allowed, and whether a passed
copy proves the pull request's current head. It never runs, builds or checks out
the pull request's code; the workflow that calls it does not either.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import canary  # noqa: E402

BRANCH_PREFIX = "canary/pr-"
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
# What a push with GITHUB_TOKEN cannot carry: the workflows themselves.
# canary.yml and the workflows it calls run with packages: write, so a fork's
# change to them is copied only on a review of that exact commit (an Approve on
# it, or a maintainer pressing the button with it), never on an Approve carried
# over from an earlier commit, and the copy is pushed with a token that may
# write workflow files (canary-fork-pr.yml).
PROTECTED_PREFIX = ".github/"
# canary-read-only.yml's pull_request runs date each push of a fork branch
# (canary-fork-on-approve.yml), and a pull request controls that file for its own
# runs. One that changes it is started only by a maintainer pressing the button.
PUSH_CLOCK_WORKFLOW = ".github/workflows/canary-read-only.yml"
# GET compare lists at most this many files.
COMPARE_FILES_LIMIT = 300
# The pulls/N/files API lists at most this many files, so a larger pull request
# could hide a .github/ change from the check below.
FILES_API_LIMIT = 3000
# The only base a proof carries over on, and where canary.yml's checkout
# (fetch-depth: 0) keeps it.
BASE_REF = "main"
BASE_GIT_REF = "refs/remotes/origin/main"
# What a merge of main alone moves in a diff: the blob a hunk applies to and the
# line it starts on. The hunk's own lines, context included, stay.
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
# What main may change under a carried proof: what the Canary neither runs nor
# builds. That is docs, the site, tests, agent skills, top-level Markdown, and
# recipes outside the canary set (packages/<name>/...). Every other path from
# main is pipeline the proven head was never built with: .github/ (except
# workflow and action files no Canary run uses; see carry_problem), tools/,
# Justfile, config/, locks/, Containerfile, .packit.yaml, .gitattributes,
# reports/, files directly under packages/, the canary set's own recipes, and
# any path not named here.
NOT_PIPELINE = ("docs/", "site/", "tests/", ".agents/", ".claude/")

Git = Callable[[Sequence[str]], str]


def _git(args: Sequence[str]) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, check=True, encoding="utf-8", errors="surrogateescape",
    ).stdout


class Refused(Exception):
    """The copy is not allowed; the message says why and what to do."""


def branch_for(pr: int) -> str:
    return f"{BRANCH_PREFIX}{pr}"


def refused_workflow(stderr: str) -> str | None:
    """Find the workflow named in a remote workflow-permission refusal."""
    for line in stderr.splitlines():
        if "remote rejected" in line and all(word in line for word in ("without", "workflows", "permission")):
            match = re.search(r"\.github/workflows/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", line)
            if match:
                return match.group()
    return None


def workflow_changes(files: Collection[str]) -> list[str]:
    """The pull request's own paths under .github/ (renames list both names)."""
    return sorted({name for name in files if name.startswith(PROTECTED_PREFIX)})


def decide(pr: dict, files: list[str], repository: str, reviewed_sha: str,
           approved_head: str = "") -> str:
    """Return ``copy`` or ``skip``; raise ``Refused`` with the reason otherwise.

    ``approved_head`` is the commit an Approve covered when
    canary-fork-on-approve.yml started the run, or "" when a maintainer pressed
    the button with ``reviewed_sha`` themselves. A change under .github/ is
    copied only when that review was of ``reviewed_sha`` itself.
    """
    if not FULL_SHA.fullmatch(reviewed_sha):
        raise Refused(
            "head_sha must be the full 40-character commit you reviewed, "
            f"got {reviewed_sha!r}"
        )
    if pr.get("state") != "open":
        raise Refused(f"pull request is {pr.get('state')}, not open")
    if (pr.get("base") or {}).get("ref") != "main":
        raise Refused("pull request does not target main")
    head = pr.get("head") or {}
    if head.get("sha") != reviewed_sha:
        raise Refused(
            f"the pull request head is {head.get('sha')}, not the {reviewed_sha} "
            "you reviewed: it moved. Review the new commits, then run this again "
            "with the new head"
        )
    repo = head.get("repo")
    if repo is None:
        raise Refused("the fork this pull request came from was deleted")
    if repo.get("full_name") == repository:
        return "skip"
    changed = pr.get("changed_files")
    if not isinstance(changed, int) or changed >= FILES_API_LIMIT:
        raise Refused(
            f"the pull request changes {changed} files; GitHub lists at most "
            f"{FILES_API_LIMIT}, so its .github/ changes cannot all be "
            "checked. A maintainer must review it and push the branch by hand"
        )
    protected = workflow_changes(files)
    if protected and approved_head and approved_head != reviewed_sha:
        raise Refused(
            f"the pull request changes {', '.join(protected)}, and the Approve "
            f"that started this run is on {approved_head}, an earlier commit. A "
            "workflow change from a fork runs with this repository's credentials "
            "only after a review of the exact commit: review the current head and "
            "approve it, or run this workflow with it yourself"
        )
    if approved_head and PUSH_CLOCK_WORKFLOW in files:
        raise Refused(
            f"the pull request changes {PUSH_CLOCK_WORKFLOW}, whose runs are how "
            "an Approve is dated against the head's push, so an Approve cannot "
            "start it. A maintainer who reviewed the head runs this workflow with it"
        )
    return "copy"


def stale_workflows(compare: dict) -> list[str]:
    """What ``main`` changed under .github/ since the pull request's merge base.

    ``compare`` is ``GET repos/{repo}/compare/{head}...{main}``: the files main
    changed after the point the branch last took from it. A copy pushed with a
    token that may write workflow files gets no "older workflow" refusal from
    GitHub (refused_workflow), and the Canary would run the branch's copy of a
    file main has changed since, including one the pull request also edits
    (the reviewer saw only the pull request's own hunk, not main's change being
    undone). So any such path refuses the copy. GitHub lists at most
    COMPARE_FILES_LIMIT files; at that size the answer cannot be trusted and the
    copy is refused too.
    """
    files = compare.get("files") or []
    if len(files) >= COMPARE_FILES_LIMIT:
        return [f"{PROTECTED_PREFIX} (main changed {len(files)} or more files; not all can be checked)"]
    names = set()
    for entry in files:
        for name in (entry.get("filename"), entry.get("previous_filename")):
            if name and name.startswith(PROTECTED_PREFIX):
                names.add(name)
    return sorted(names)


def copy_plan(compare: dict, workflows: bool, reached: frozenset[str] | None,
              head_text: Callable[[str], str | None] | None = None) -> tuple[str, str]:
    """Which token pushes the copy (``workflow`` or ``github``), and the path that refuses it, if any.

    A pull request that changes .github/ is pushed with the workflow-file token
    and refused when main changed anything under .github/ since the branch last
    took from it (``stale_workflows``). Any other pull request is pushed with
    GITHUB_TOKEN, which GitHub refuses when the branch carries an older copy of a
    workflow main has changed since (#1309), and the author has to merge main.
    Most of those refusals are Renovate pin bumps in workflows no Canary run uses,
    which an older copy cannot affect. So when every out-of-date workflow or action
    file is outside the Canary chain at both main and the head (``reached``,
    ``canary.unreached_workflow``, the rule a carried proof already uses), the copy
    is pushed with the workflow-file token instead and needs no merge of main.
    When the chain cannot be read, or any such file is one Canary uses, it stays
    on GITHUB_TOKEN and GitHub's refusal stands.

    Unlike a GITHUB_TOKEN push, an App push starts the copy's own push-triggered
    workflows, from the head's (older) files. So each out-of-date file must also
    be one, at the head, that no push to ``canary/pr-<N>`` can start
    (``branch_push_safe``); ``head_text(path)`` reads it (None when the head has
    no such file, which then cannot run).
    """
    stale = stale_workflows(compare)
    if workflows:
        return "workflow", stale[0] if stale else ""
    behind = [name for name in stale if name.startswith(canary.WORKFLOW_PATHS)]
    if (
        behind
        and all(canary.unreached_workflow(name, reached) for name in behind)
        and head_text is not None
        and all(branch_push_safe(head_text(name)) for name in behind)
    ):
        return "workflow", ""
    return "github", ""


# Events a push of a branch (creating or moving it) can start.
BRANCH_PUSH_EVENTS = frozenset({"push", "create", "delete"})


def branch_push_safe(text: str | None) -> bool:
    """Whether a workflow file cannot be started by pushing ``canary/pr-<N>``.

    Safe: no file, an action file (only ever called), or a workflow whose
    triggers include no push-type event, or only a push limited by literal
    ``branches`` names (no wildcards) none of which is a copy branch, or only by
    tags. Anything else, including a file that does not parse, is not safe.
    """
    if text is None:
        return True
    try:
        import yaml  # noqa: PLC0415  (only this path needs it; the runner has it)

        doc = yaml.safe_load(text)
    except Exception:  # noqa: BLE001  (any parse failure is unsafe)
        return False
    if not isinstance(doc, dict):
        return False
    if "runs" in doc and "on" not in doc and True not in doc:
        return True  # an action.yml
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        on = [on]
    if isinstance(on, list):
        return not BRANCH_PUSH_EVENTS & set(on)
    if not isinstance(on, dict):
        return False
    if {"create", "delete"} & set(on):
        return False
    if "push" not in on:
        return True
    push = on["push"]
    if not isinstance(push, dict):
        return False
    if "branches-ignore" in push:
        return False
    branches = push.get("branches")
    if branches is None:
        # A push filtered to tags only never runs for a branch.
        return "tags" in push or "tags-ignore" in push
    if not isinstance(branches, list) or not branches:
        return False
    return all(
        isinstance(name, str) and not set("*?[]!+") & set(name) and not name.startswith(BRANCH_PREFIX)
        for name in branches
    )


# Who may start a fork Canary by approving: the people who may press the button,
# that is anyone with write access ("maintain" reads as "write" in this API).
MAINTAINER_PERMISSIONS = frozenset({"admin", "write"})
# Labels that stop an automatic start; a maintainer can still press the button.
STOP_LABELS = frozenset({"hold", "sentinel-alert", "do-not-merge"})
# The review states that decide; a COMMENTED review neither approves nor blocks.
DECISIVE = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


def _when(value: object) -> datetime | None:
    """A GitHub timestamp, or None when it is missing or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def head_at(pushes: Sequence[dict], moment: datetime) -> str | None:
    """The pull request's head at ``moment``: the commit of the newest push at or before it.

    ``pushes`` are the "Canary (read-only)" pull_request runs from the pull
    request's own fork and branch, each a ``created_at`` GitHub recorded when the
    commit reached the pull request and its ``head_sha``. None when there is none,
    or a time cannot be read.
    """
    newest: tuple[datetime, str] | None = None
    for push in pushes:
        when, sha = _when(push.get("created_at")), push.get("head_sha")
        if when is None or not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
            return None
        if when <= moment and (newest is None or when > newest[0]):
            newest = (when, sha)
    return newest[1] if newest else None


def approver(
    pr: dict, reviews: list[dict], permissions: dict[str, str], repository: str, head_pushed_at: str,
) -> str:
    """The maintainer whose Approve of the exact current head starts the fork Canary."""
    return approval(pr, reviews, permissions, repository, head_pushed_at)[0]


def approval(
    pr: dict,
    reviews: list[dict],
    permissions: dict[str, str],
    repository: str,
    head_pushed_at: str,
    pushes: Sequence[dict] = (),
    merged_only: Callable[[str, str], str | None] | None = None,
    merge_path: Callable[[str, str], Collection[str]] | None = None,
) -> tuple[str, str]:
    """The maintainer whose GitHub Approve starts the fork Canary, and the commit they approved.

    ``canary-fork-on-approve.yml`` presses the button for a maintainer who has
    approved, so it starts only what that maintainer could have started: an open,
    non-draft fork pull request against main with no stop label, and an Approve
    bound to the exact head commit by someone with write access whose latest
    decisive review it is. Any maintainer's standing "changes requested" stops it.
    ``decide`` still runs in the button itself, so the .github/ and file-count
    refusals apply unchanged. Raises ``Refused`` with the reason otherwise.

    ``commit_id`` alone does not prove what was reviewed: with stale reviews not
    dismissed, GitHub moves a reviewer's latest review onto a merge of main
    pushed after it (seen 2026-11-20 on #978, #972 and #1230 after the hive
    updated their branches). So the head must also have reached this pull request
    before the Approve: ``head_pushed_at`` may not be later than the review. It is
    the newest "Canary (read-only)" pull_request run on the head from this pull
    request's own fork and branch, a time GitHub records when the commit is
    pushed, opened or reopened. The commit's own dates
    are not used because the author sets them. A head pushed after the Approve
    needs a new Approve, unless it only merged main into the approved commit.

    That is the one exception: when main changes the pipeline, every fork branch
    has to merge it and run Canary again, and asking each maintainer to approve
    again after every merge of main (seen three times on 2026-11-20 for #972 and
    #1230) is what kept the start manual. So an Approve also covers a later head
    when ``merged_only(approved, head)`` (``approval_carry_problem``) finds nothing
    in the head but clean merges of main into the commit that was the head when the
    maintainer approved, or a rewrite of the branch with the very same diff, read
    from ``pushes`` (``head_at``), never from the
    review's ``commit_id``. The review's ``commit_id`` must still be that commit,
    or a commit GitHub moved it onto: the current head, or one of the merges of
    main between the two (``merge_path``). On #972 (2026-11-20) GitHub moved an
    Approve onto a merge of main that three later merges then left behind. A
    ``commit_id`` older than the approved commit means the reviewer looked at
    something earlier, and anything else needs a new Approve too.
    """
    if pr.get("state") != "open":
        raise Refused(f"pull request is {pr.get('state')}, not open")
    if pr.get("draft"):
        raise Refused("pull request is a draft")
    if (pr.get("base") or {}).get("ref") != BASE_REF:
        raise Refused("pull request does not target main")
    head = pr.get("head") or {}
    repo = head.get("repo")
    if repo is None:
        raise Refused("the fork this pull request came from was deleted")
    if repo.get("full_name") == repository:
        raise Refused("pull request is from this repository; Canary already runs on it")
    sha = head.get("sha")
    if not isinstance(sha, str) or not FULL_SHA.fullmatch(sha):
        raise Refused(f"unexpected head {sha!r}")
    stopped = sorted({label.get("name") for label in pr.get("labels") or []} & STOP_LABELS)
    if stopped:
        raise Refused(f"pull request is labelled {', '.join(stopped)}")
    author = (pr.get("user") or {}).get("login")
    latest: dict[str, dict] = {}
    for review in sorted(reviews, key=lambda review: review.get("submitted_at") or ""):
        user = review.get("user") or {}
        login = user.get("login")
        if (
            not login
            or login == author
            or user.get("type") == "Bot"
            or review.get("state") not in DECISIVE
            or permissions.get(login) not in MAINTAINER_PERMISSIONS
        ):
            continue
        latest[login] = review
    blocking = sorted(login for login, review in latest.items() if review["state"] == "CHANGES_REQUESTED")
    if blocking:
        raise Refused(f"changes requested by {', '.join(blocking)}")
    pushed = _when(head_pushed_at)
    approvals: list[tuple[str, str, str]] = []
    problems: list[str] = []
    for login, review in latest.items():
        submitted = _when(review.get("submitted_at"))
        if review["state"] != "APPROVED" or submitted is None:
            continue
        if review.get("commit_id") == sha and pushed is not None and pushed <= submitted:
            approvals.append((review["submitted_at"], login, sha))
            continue
        if merged_only is None:
            continue
        approved = head_at(pushes, submitted)
        if approved is None or approved == sha:
            continue
        problem = merged_only(approved, sha)
        if problem is not None:
            problems.append(f"{login}'s Approve of {approved[:12]} does not cover it: {problem}")
            continue
        named = review.get("commit_id")
        if named not in (approved, sha) and (merge_path is None or named not in merge_path(approved, sha)):
            problems.append(
                f"{login}'s Approve names {str(named or '')[:12]}, which is neither {approved[:12]}, "
                "the head when they approved, nor a merge of main after it"
            )
            continue
        approvals.append((review["submitted_at"], login, approved))
    if not approvals:
        why = f"; {'; '.join(problems)}" if problems else ""
        raise Refused(f"no maintainer has approved the current head {sha[:12]} since it was pushed{why}")
    _, login, approved = max(approvals)
    return login, approved


def proven_heads(runs: list[dict], pr: int) -> list[str]:
    """The commits a maintainer-run Canary passed on for this pull request, newest first.

    Only a run of canary.yml dispatched on this repository's own ``canary/pr-<N>``
    branch counts, completed with success. A fork cannot create that branch or
    dispatch that run, so it is not something a pull request can claim for itself.
    """
    branch = branch_for(pr)
    heads: list[str] = []
    for run in sorted(runs, key=lambda run: run.get("created_at") or "", reverse=True):
        sha = run.get("head_sha")
        if (
            run.get("event") == "workflow_dispatch"
            and run.get("head_branch") == branch
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and isinstance(sha, str)
            and FULL_SHA.fullmatch(sha)
            and sha not in heads
        ):
            heads.append(sha)
    return heads


def has_proof(runs: list[dict], pr: int, head_sha: str) -> bool:
    """Whether a maintainer-run Canary already passed on exactly this commit."""
    return head_sha in proven_heads(runs, pr)


def pr_patch(head: str, base: str, git: Git = _git) -> str:
    """The pull request's own diff at ``head``: against its merge base with ``base``.

    Every byte of every hunk stays, binary payloads and mode changes included; only
    the ``index`` lines and hunk positions go, because merging main moves those
    without touching what the pull request changes.
    """
    patch = git(["diff", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
                 "--binary", "--full-index", f"{base}...{head}"])
    return "\n".join(
        "@@" if HUNK_HEADER.match(line) else line
        for line in patch.split("\n")
        if not line.startswith("index ")
    )


def pipeline_changes(names: Sequence[str], canary_set: Sequence[str]) -> list[str]:
    """The paths among ``names`` that can change what the Canary builds or runs."""
    built = {*canary_set, *canary.PERTURBED}

    def inert(name: str) -> bool:
        parts = name.split("/")
        if name.startswith(NOT_PIPELINE):
            return True
        if len(parts) == 1:
            return name.endswith(".md")
        return parts[0] == "packages" and len(parts) > 2 and parts[1] not in built

    return sorted({name for name in names if name and not inert(name)})


def merge_only_problem(earlier: str, head: str, base: str = BASE_GIT_REF, git: Git = _git) -> str | None:
    """Why ``head`` adds more than clean merges of ``base`` to ``earlier``; None when it does not.

    Every commit ``head`` adds after ``earlier`` that is not on ``base`` must be a
    merge of ``base`` that git makes by itself: two parents, one on ``base``, the
    other ``earlier`` or another such merge, and a tree identical to ``git
    merge-tree`` of the two, so no conflict was resolved and nothing was edited in
    the merge. The pull request's own diff must then be unchanged, and touch no
    ``.github/`` path. That leaves nothing in ``head`` that whoever reviewed
    ``earlier`` did not see: the rest is main's.
    """
    if git(["rev-list", "--max-count=1", earlier, f"^{head}"]).strip():
        return f"{head[:12]} does not contain {earlier[:12]}: it is older, or the branch was rewritten"
    added: dict[str, list[str]] = {}
    for line in git(["rev-list", "--parents", head, f"^{earlier}", f"^{base}"]).splitlines():
        commit, *parents = line.split()
        added[commit] = parents
    for commit, parents in added.items():
        on_base = [p for p in parents if not git(["rev-list", "--max-count=1", p, f"^{base}"]).strip()]
        others = [p for p in parents if p not in on_base]
        if len(parents) != 2 or len(on_base) != 1 or (others[0] != earlier and others[0] not in added):
            return (
                f"{commit[:12]} is not a merge of {BASE_REF} into the branch at {earlier[:12]}; "
                "every other commit needs a new review"
            )
        try:
            merged = git(["merge-tree", "--write-tree", "--no-messages", others[0], on_base[0]]).split("\n")[0]
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise
            return f"{commit[:12]} resolved a conflict with {BASE_REF}; the resolution needs a new review"
        if merged != git(["rev-parse", f"{commit}^{{tree}}"]).strip():
            return f"{commit[:12]} changes more than merging {BASE_REF} does; that change needs a new review"
    if pr_patch(head, base, git) != pr_patch(earlier, base, git):
        return f"the pull request's own diff at {head[:12]} differs from the one at {earlier[:12]}"
    names = git(["diff", "--no-renames", "--name-only", "-z", f"{base}...{head}"]).split("\0")
    protected = sorted(name for name in names if name.startswith(PROTECTED_PREFIX))
    if protected:
        return f"it changes {', '.join(protected)}, which never carries over; a maintainer pushes it by hand"
    return None


def approval_carry_problem(earlier: str, head: str, base: str = BASE_GIT_REF, git: Git = _git) -> str | None:
    """Why an Approve of ``earlier`` does not cover ``head``; None when it does.

    For an Approve only, never for a Canary proof (``carry_problem``). It covers
    what ``merge_only_problem`` covers, and also a rewritten branch, such as a
    squash or a rebase onto newer main, whose own diff is byte for byte the diff
    that was approved (``pr_patch``: every hunk, context lines included) and
    touches no ``.github/`` path. A maintainer approves the change, not the
    commit graph: on #1450 (2026-12-10) the author's agent squash-rebased five
    minutes after the Approve, with identical lines, and a person had to approve
    again before Canary could start.
    """
    if not git(["rev-list", "--max-count=1", earlier, f"^{head}"]).strip():
        return merge_only_problem(earlier, head, base, git)
    patch = pr_patch(head, base, git)
    if "\nGIT binary patch\n" in f"\n{patch}\n":
        # A binary delta applies to a preimage named only on the index line,
        # which pr_patch drops; on a rewrite nothing else anchors it (a merge
        # would have conflicted). So a binary change needs a new review.
        return (f"the branch was rewritten after {earlier[:12]} and the pull request changes a binary "
                "file, which a rewrite never carries over; that needs a new review")
    if patch != pr_patch(earlier, base, git):
        return (f"the branch was rewritten after {earlier[:12]} and the pull request's own diff "
                f"at {head[:12]} differs from the approved one; that needs a new review")
    names = git(["diff", "--no-renames", "--name-only", "-z", f"{base}...{head}"]).split("\0")
    protected = sorted(name for name in names if name.startswith(PROTECTED_PREFIX))
    if protected:
        return f"it changes {', '.join(protected)}, which never carries over; a maintainer approves the new head"
    return None


def merged_commits(earlier: str, head: str, base: str = BASE_GIT_REF, git: Git = _git) -> set[str]:
    """The commits ``head`` adds after ``earlier`` that are not on ``base``.

    When ``merge_only_problem`` passes, these are exactly the clean merges of
    ``base`` between the two.
    """
    return set(git(["rev-list", head, f"^{earlier}", f"^{base}"]).split())


def carry_problem(
    proven: str, head: str, canary_set: Sequence[str], base: str = BASE_GIT_REF, git: Git = _git,
) -> str | None:
    """Why a Canary that passed on ``proven`` does not prove ``head``; None when it does.

    It does only when ``head`` adds nothing but clean merges of ``base`` to
    ``proven`` (``merge_only_problem``), and what main brought in, between the two
    heads' merge bases, touches no pipeline path: the Canary built the proven head
    with main's pipeline as it was then. Workflow and action files that no
    Canary run uses (``canary.canary_reached`` at either merge base) do not count.
    """
    problem = merge_only_problem(proven, head, base, git)
    if problem:
        return problem
    before = git(["merge-base", base, proven]).strip()
    after = git(["merge-base", base, head]).strip()
    moved = git(["diff", "--no-renames", "--name-only", "-z", before, after])
    reached = canary.reached_between(before, after, git)
    names = [name for name in moved.split("\0") if not canary.unreached_workflow(name, reached)]
    pipeline = pipeline_changes(names, canary_set)
    if pipeline:
        shown = ", ".join(pipeline[:10]) + (f" and {len(pipeline) - 10} more" if len(pipeline) > 10 else "")
        return (
            f"{BASE_REF} changed pipeline paths since {proven[:12]} was built ({shown}), so Canary never "
            f"built the merged pipeline and the proof does not carry over. A maintainer must dispatch "
            f"'Canary for a fork pull request' again with head {head}"
        )
    return None


def proof_main(argv: list[str], git: Git = _git) -> int:
    parser = argparse.ArgumentParser(prog="fork_canary.py proof")
    parser.add_argument("--runs-json", required=True, type=Path)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--base-ref", required=True, help="the pull request's base branch")
    parser.add_argument("--set", required=True, type=json.loads, help="canary.yml's CANARY_SET (JSON list)")
    args = parser.parse_args(argv)
    if not FULL_SHA.fullmatch(args.head_sha):
        print(f"::error title=fork canary::not a full commit sha: {args.head_sha!r}")
        return 1
    data = json.loads(args.runs_json.read_text())
    runs = data.get("workflow_runs", []) if isinstance(data, dict) else data
    heads = proven_heads(runs, args.pr)
    if args.head_sha in heads:
        print(
            f"::notice title=fork canary::a maintainer-run Canary passed on "
            f"{args.head_sha[:12]} from {branch_for(args.pr)}"
        )
        return 0
    if heads and args.base_ref != BASE_REF:
        print(f"::notice title=fork canary::the pull request targets {args.base_ref!r}, not "
              f"{BASE_REF}, so only a run on its exact head counts")
        return 1
    for proven in heads:
        try:
            problem = carry_problem(proven, args.head_sha, args.set, BASE_GIT_REF, git)
        except (subprocess.CalledProcessError, OSError) as error:
            problem = f"git could not compare the two commits ({error})"
        if problem is None:
            print(
                f"::notice title=fork canary::a maintainer-run Canary passed on {proven[:12]} from "
                f"{branch_for(args.pr)}, and {args.head_sha[:12]} only merged {BASE_REF} into it "
                "without changing the pull request's own diff or any pipeline path"
            )
            return 0
        print(f"::notice title=fork canary::the Canary that passed on {proven[:12]} does not carry "
              f"over to {args.head_sha[:12]}: {problem}")
    return 1


def approval_checks(git: Git = _git) -> tuple[Callable[[str, str], str | None], Callable[[str, str], set[str]]]:
    """The ``merged_only`` and ``merge_path`` checks ``approval`` takes, read from this checkout."""

    def merged_only(approved: str, head: str) -> str | None:
        try:
            # A rewrite leaves the approved commit off the pull request's ref;
            # GitHub still serves it from the repository network by its sha
            # (head_at took it from a GitHub-recorded run, never from the fork).
            try:
                git(["cat-file", "-e", f"{approved}^{{commit}}"])
            except subprocess.CalledProcessError:
                git(["fetch", "--no-tags", "--quiet", "--filter=blob:none", "origin", approved])
            return approval_carry_problem(approved, head, BASE_GIT_REF, git)
        except (subprocess.CalledProcessError, OSError) as error:
            return f"git could not compare the two commits ({error})"

    def merge_path(approved: str, head: str) -> set[str]:
        # The merges of main GitHub may have moved the review onto. Only when
        # ``head`` descends from ``approved``: on a rewritten branch every commit
        # would count, so a review of any commit the author re-pushed into the
        # new branch would pass for the approved one. There the review must
        # name the approved commit or the head itself.
        try:
            git(["merge-base", "--is-ancestor", approved, head])
        except (subprocess.CalledProcessError, OSError):
            return set()
        try:
            return merged_commits(approved, head, BASE_GIT_REF, git)
        except (subprocess.CalledProcessError, OSError):
            return set()

    return merged_only, merge_path


def approved_main(argv: list[str], git: Git = _git) -> int:
    parser = argparse.ArgumentParser(prog="fork_canary.py approved")
    parser.add_argument("--pr-json", required=True, type=Path)
    parser.add_argument("--reviews-json", required=True, type=Path)
    parser.add_argument("--permissions-json", required=True, type=Path,
                        help="each reviewer's repository permission, {login: permission}")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--head-pushed-at", required=True,
                        help="when the head reached the pull request: the newest canary-read-only.yml "
                             "pull_request run on it (empty when there is none)")
    parser.add_argument("--pushes-json", type=Path,
                        help="every canary-read-only.yml pull_request run from the pull request's own fork "
                             "and branch, [{created_at, head_sha}]; with it, an Approve also covers a later "
                             "head that only merged main, checked in this checkout's history")
    args = parser.parse_args(argv)
    pr = json.loads(args.pr_json.read_text())
    pushes = json.loads(args.pushes_json.read_text()) if args.pushes_json else []
    merged_only, merge_path = approval_checks(git)

    try:
        login, approved = approval(pr, json.loads(args.reviews_json.read_text()),
                                   json.loads(args.permissions_json.read_text()), args.repository,
                                   args.head_pushed_at, pushes, merged_only if args.pushes_json else None,
                                   merge_path if args.pushes_json else None)
    except Refused as refusal:
        # Not an error: most open fork pull requests are simply not approved yet.
        print(f"skip: #{pr.get('number')}: {refusal}")
        return 0
    print(f"approved_head={approved}")
    print(f"approved_by={login}")
    return 0


def refresh_run(runs: list[dict], proof_at: str) -> tuple[str | None, str]:
    """The pull request's own failed Canary run to re-run once a maintainer's proof passed.

    ``runs`` are the pull_request-event canary.yml runs on the head, ``proof_at``
    when the passing maintainer-run Canary finished. Returns (run id or None, why).
    A run is re-run only when it failed and both finished and started before the
    proof, so a run attempt that began after the proof is never re-run again.
    """
    proof = _when(proof_at)
    if proof is None:
        return None, "no passing maintainer-run Canary to refresh from"
    if not runs:
        return None, "no pull_request Canary run on the head"
    run = max(runs, key=lambda run: run.get("created_at") or "")
    if run.get("status") != "completed":
        return None, f"pull request Canary run {run.get('id')} is still {run.get('status')}"
    if run.get("conclusion") == "success":
        return None, f"pull request Canary run {run.get('id')} already passes"
    if run.get("conclusion") != "failure":
        return None, f"pull request Canary run {run.get('id')} is {run.get('conclusion')}, not a failure"
    finished, started = _when(run.get("updated_at")), _when(run.get("run_started_at"))
    if finished is None or finished >= proof:
        return None, f"pull request Canary run {run.get('id')} finished after the proof"
    if started is not None and started >= proof:
        return None, f"pull request Canary run {run.get('id')} was already re-run after the proof"
    return str(run["id"]), f"pull request Canary run {run.get('id')} failed before the proof"


def refresh_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fork_canary.py refresh")
    parser.add_argument("--runs-json", required=True, type=Path,
                        help="the head's pull_request canary.yml runs, [{id, status, conclusion, ...}]")
    parser.add_argument("--proof-at", required=True, help="when the passing maintainer-run Canary finished")
    args = parser.parse_args(argv)
    run_id, why = refresh_run(json.loads(args.runs_json.read_text()), args.proof_at)
    print(f"rerun={run_id}" if run_id else f"skip: {why}")
    return 0


def main(argv: list[str] | None = None) -> int:
    # Called with no argument it is the command line; tests pass the list.
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "proof":
        return proof_main(argv[1:])
    if argv and argv[0] == "approved":
        return approved_main(argv[1:])
    if argv and argv[0] == "refresh":
        return refresh_main(argv[1:])
    if argv and argv[0] == "stale-workflows":
        return stale_workflows_main(argv[1:])
    if argv and argv[0] == "copy-plan":
        return copy_plan_main(argv[1:])
    parser = argparse.ArgumentParser()
    parser.add_argument("--pr-json", required=True, type=Path)
    parser.add_argument("--files", required=True, type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--approved-head", default="",
                        help="the commit the Approve that started this run covered; empty for a maintainer's press")
    args = parser.parse_args(argv)

    pr = json.loads(args.pr_json.read_text())
    files = [line for line in args.files.read_text().splitlines() if line]
    try:
        action = decide(pr, files, args.repository, args.head_sha, args.approved_head)
    except Refused as refusal:
        print(f"::error title=fork canary::{refusal}")
        return 1
    if action == "skip":
        print(
            "::notice title=fork canary::this pull request is from this "
            "repository, so Canary already runs on it; nothing to copy"
        )
    workflows = action == "copy" and bool(workflow_changes(files))
    if workflows:
        print(
            "::notice title=fork canary::this pull request changes .github/ and "
            "this exact commit was reviewed; the copy is pushed with a token that "
            "may write workflow files"
        )
    print(f"action={action}")
    print(f"workflows={'true' if workflows else 'false'}")
    return 0


def stale_workflows_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="fork_canary.py stale-workflows")
    parser.add_argument("--compare-json", required=True, type=Path,
                        help="GET repos/{repo}/compare/{head}...{main}")
    args = parser.parse_args(argv)
    compare = json.loads(args.compare_json.read_text())
    if not isinstance(compare, dict) or not isinstance(compare.get("files", []), list):
        print("::error title=fork canary::the compare answer has no file list")
        return 2
    for name in stale_workflows(compare):
        print(name)
    return 0


def copy_plan_main(argv: list[str], git: Git = _git) -> int:
    parser = argparse.ArgumentParser(prog="fork_canary.py copy-plan")
    parser.add_argument("--compare-json", required=True, type=Path,
                        help="GET repos/{repo}/compare/{head}...{main}")
    parser.add_argument("--head", required=True, help="the reviewed head, already fetched")
    parser.add_argument("--base", default="HEAD", help="main as checked out")
    parser.add_argument("--workflows", required=True, choices=("true", "false"))
    args = parser.parse_args(argv)
    if not FULL_SHA.fullmatch(args.head):
        print(f"::error title=fork canary::--head must be a full commit, got {args.head!r}")
        return 2
    compare = json.loads(args.compare_json.read_text())
    if not isinstance(compare, dict) or not isinstance(compare.get("files", []), list):
        print("::error title=fork canary::the compare answer has no file list")
        return 2
    workflows = args.workflows == "true"
    reached = None if workflows else canary.reached_between(args.base, args.head, git)

    def head_text(path: str) -> str | None:
        try:
            return git(["show", f"{args.head}:{path}"])
        except subprocess.CalledProcessError:
            return None

    token, stale = copy_plan(compare, workflows, reached, head_text)
    if token == "workflow" and not workflows:
        print("::notice title=fork canary::main changed only workflows no Canary run uses since this "
              "branch last took from it; the copy is pushed with the workflow-file token")
    print(f"token={token}")
    print(f"stale={stale}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
