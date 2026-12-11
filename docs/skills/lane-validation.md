---
name: lane-validation
description: Validate wave recipes with dispatched Canary lane runs — lane_packages scoping, per-ref inventory, fork limits, what a green run actually proves, and how Canary decides a merge queue group.
---

# Validating recipe waves with lane runs

A Canary run without package selection builds only the default canary set
(`libical`, `vulkan-headers`, `vulkan-loader`). A green run that did not name
your recipes proves nothing about them — this mistake has been made and
merged on, so treat every unattributed green with suspicion.

## Dispatching a lane

```bash
gh workflow run canary.yml -R projectbluefin/utah-packages --ref <branch> \
  -f lane_packages='["pkg-a","pkg-b"]'
```

- `lane_packages` is a JSON array of **source** package names (recipe
  directory names).
- Names resolve against the **dispatched ref's** inventory. Unmerged recipes
  are unknown on `main` — dispatch wave branches for unmerged content, `main`
  only for what is already merged there.
- The lane builds the named set `skip_publish`-style against the published
  factory for BuildRequires it does not build itself. A recipe whose
  dependencies are themselves unmerged and unpublished fails here by design;
  land dependencies first, then retry the dependent.
- `lane_backend` selects the pass6 backend. The dispatch default is
  `container` (`canary.yml`), while production builds `hermetic`
  (`rebuild-rpms.yml` default; AGENTS.md). A green lane therefore proves the
  container lane only — pass `-f lane_backend=hermetic` when the claim needs
  the production backend.
- API-opened PRs currently produce no `pull_request` workflow runs in this
  repository, so a dispatched lane is the working validation path and the
  required-check display needs admin interpretation at merge time.

## Reading a lane result

- Per-package `rebuild` jobs are the verdict. `plan` succeeding while `build`
  fails usually means dependency resolution (`builddep` conflicts, missing
  `crate()` providers, excluded ICU-era libraries).
- Common failure shapes and where they point:
  - `nothing provides libicuuc.so.77`-class conflicts → the dependency needs
    a factory build against the current ICU, not the Fedora-linked one.
  - `nothing provides crate(...)` → the Rust crate stack has no provider.
    Hummingbird ships no crate RPMs, and the ruling on #527 is to vendor per
    recipe, not package crates: `%bcond bundled_rust_deps 1` with Fedora's
    lookaside vendor tarball, or, when Fedora has none, a `vendor/` tree that
    `tools/generated_sources.py` adds from the release's own Cargo.lock
    (prefixdevname, gst-thumbnailers). Never a retry. A recipe pinned to a
    commit rather than a release (oo7) vendors the commit archive: key the
    input SHA-512 by the spec's `%global commit` and pass the archive's
    `<name>-<commit>` top directory to `_cargo_vendored_generate`. A recipe
    that resolves *most* crates from Fedora 44 still needs the whole lock
    vendored: `%cargo_prep -v vendor` points cargo at that one directory.
  - Rust tests that look for a cdylib or example in `target/<profile>/deps/`
    fail with Hummingbird's Rust 1.100, which puts them under
    `build/<crate>/<hash>/out/` (oo7's pam tests: "missing PAM modules").
    Fedora's koji builds still use the old layout, so Rawhide passes. Look
    for an upstream fix first and backport it as a patch.
  - A Rust `%check` that never finishes, with idle `cargo build --release
    --bin <name>` children → integration tests that build their own binary
    (escargot or `assert_cmd`'s `cargo_bin`) waiting on the build-directory
    lock `cargo test` holds. Scope the run to what can execute in the build,
    `%cargo_test -- --bins` (tealdeer), and say why in the spec; it is not
    `tests_nonfatal`, which stays banned.
  - `Bad file` on dist-git extras (PPDs, scripts) → Fedora `.gitignore`
    patterns (`*.gz`, bare script names) left them untracked at import;
    force-add and re-run.
  - `%prep` patch hunks failing under RPM's `--fuzz=0` → write the patch
    against the post-predecessor tree (replay the spec's patch order
    locally), or use a scripted `sed` next to the spec's existing
    workarounds for backslash-continued lines unified diff cannot touch.
- A lane that fails only on recipes outside your wave is someone else's
  signal — do not re-run the whole lane to chase it; narrow `lane_packages`.
- `unclear (build None, restore None)` from `verify-hermetic`, `verify-lane`,
  `verify-cache` or `verify-flaky` while every `build` job is green is not a
  build failure: GitHub concludes a job before it reports that job's step
  results, so a read taken then shows the build steps with no conclusion and
  the check calls a passing build unclear (#1397). Every verify step reads the
  jobs through `tools/canary.py fetch-jobs`, which reads again until those
  steps settle; never read the jobs API directly in a new verify step.

## Canary publication tags

Each run publishes to a tag containing the exact tested SHA (`github.sha`;
for a pull request this is the merge commit). The passes that exercise
incremental publication share that tag within the run, while a later tested
tree gets a fresh tag. Keep this boundary: a publish that cannot finish
signing may leave an unsigned image, and the seed step must continue to reject
that image rather than copy from it. Reusing a stable per-PR tag can make a
later head fail on an unsigned image from an earlier attempt.

## Fork limits

Fork dispatches run the same workflow but publish to the fork registry, where
the first publish of a canary tag fails (`manifest unknown`) and the run goes
red after otherwise successful builds. Use forks for parallel signal only;
merge decisions cite upstream runs.

## Fork pull requests and the required Canary (#369)

Most pull requests never need this: a pull request that only adds recipes and new
inventory entries passes `Canary` at once, with nothing built, for forks and
in-repository branches alike. `config/upstream-sources.json`,
`config/factory-build-backlog.toml` and `config/fedora-primary-sources.txt` are
recipe inventory, not pipeline, and count only when a change reaches an entry
that already existed, names a canary package, or leaves them unreadable
(`pipeline_relevant` in `tools/canary.py`; the lock is compared with the pull
request's merge base, so a branch that is merely behind `main` is not a change).
Everything else under `tools/`, `.github/`, `config/` and `Containerfile` still
counts. The rest of this section is for those pull requests.

The required `Canary` check cannot pass from a fork pull request that touches a
pipeline path: its token has no `packages: write`, so `canary.yml` fails it with
"a fork pull request cannot publish the canary image". The author cannot fix
that, and neither can an agent working from a fork; do not ask them to.

The same fork pull request also gets **Canary (read-only)**
(`canary-read-only.yml`) automatically, with no maintainer step. It builds the
canary set from the fork's code through the hermetic lane and the container
lane with a read-only token and no publish, and proves every package was
locked and built from its lock. It cannot prove the signed image, cache
stability across passes, incremental publish or incremental selection, all of
which need a publish, so it does not replace the required `Canary` check: that
still needs the maintainer run below. A failing read-only canary is a real
build failure the author can fix.

Recipe imports can still need this proof when they add source-generation
support under `tools/`, even if the change only registers a new package in
`GIT_ARCHIVE_SOURCES` in `tools/generated_sources_vendored.py`. That is a pipeline
change; the recipe-inventory exception does not cover it. Inspect the actual
pull request's files against its upstream merge base, not a fork's possibly
stale `main`, to identify the triggering path.

Changing an existing source-lock entry, including only its primary URL or
fallback URLs with an unchanged digest, needs this proof even when it changes
no workflow or build tool. Adding only new non-canary entries does not:
`pipeline_relevant` applies the inventory exceptions described above. If
configuration validation passed, the build jobs were skipped, and Canary's
`Decide` step reports missing maintainer-run proof, classify the failure as a
review prerequisite, not a failed package build. Keep the source registration,
generator support and the gate intact; removing required support or weakening
the gate does not validate the import. Do not dispatch the privileged workflow
as a substitute for maintainer review.

A repair request naming a generic failed check can refer to this prerequisite.
Read the failed job before changing code. Do not push an empty commit or
rerun the fork job without proof: neither supplies the missing build evidence,
and any new head other than a clean merge of a `main` that changed no pipeline
path invalidates proof for the previous commit (see "A proven head survives
merges of `main`" below). Finish necessary changes first, then give the
maintainer the final full head SHA for review and dispatch. The default Canary
set still does not build the imported recipe; that recipe needs its own scoped
build and runtime acceptance evidence.

The witness tests must not freeze the list of workflows allowed to call the
reusable builder, but every caller must still pass the never-`latest` check:
no `publish_tag: latest`, an explicit `publish_tag` or `skip_publish` on each
pass, and an `artifact_prefix`. Adding a read-only caller does not itself
change publication authority. Exercise the Canary's verdicts for missing,
skipped and failed builds, and preserve the separate required publication
proof. In `canary-read-only.yml` only the two rebuild callers declare the
write scopes the reusable workflow requires, because GitHub rejects the run
at creation otherwise; they run only for fork heads, whose token GitHub
reduces to read-only, and `skip_publish` prevents their publication path.

A maintainer who has reviewed the diff runs **Canary for a fork pull request**
(Actions tab, `canary-fork-pr.yml`) with the pull request number and the full
head commit they reviewed. It copies exactly that commit to `canary/pr-<N>`
and dispatches `canary.yml` there, so the `Canary` check is created on the
pull request's own head commit. It refuses when the head moved since review,
when the pull request is not open against `main`, when it changes 3000 or
more files (GitHub's file list stops there). A pull request that changes
`.github/` is copied only on a review of that exact commit: a maintainer
pressing the button with it, or an Approve on it (below). An Approve carried
over a merge of `main` does not cover a workflow change, because those workflows
run with this repository's credentials. `GITHUB_TOKEN` cannot push workflow
files, so that copy alone is pushed with a repository-scoped `mergeraptor` token
(contents and workflows) instead. It is the same push a maintainer used to make
by hand. That token gets no "older workflow" refusal from GitHub (below), so
before it pushes, the copy refuses on its own when `main` changed anything under
`.github/` since the branch last took from it, including a file the pull request
edits too (`GET compare/<head>...<main>`, `tools/fork_canary.py
stale-workflows`). The author merges `main`, and a maintainer approves the new
head. A new push to the pull request needs a new
review and a new run, unless it only merges `main` and `main` changed no
pipeline path (below).

The canary run builds the fork's code with `packages: write`, so the review is
the security boundary, exactly as it was when a maintainer pushed the branch by
hand.

A maintainer's GitHub **Approve** now presses that button too.
`canary-fork-on-approve.yml` runs every 15 minutes (or by hand from the
Actions tab). It dispatches `canary-fork-pr.yml` for an open, non-draft fork
pull request when someone with write access approved its exact current head
commit after that commit was pushed, no maintainer's latest review requests
changes, and it has none of the labels `hold`, `sentinel-alert` or
`do-not-merge` (`tools/fork_canary.py approver`). Reviews by bots and by the
author never count, and neither do comments. It starts each head once: it
skips a head whose `Canary` already passes, one with a maintainer-run Canary,
and one already dispatched (`canary-fork-pr.yml`'s run name names the pull
request and head). A failed run is not retried. Every refusal in the button
itself still applies. For a pull request that changes `.github/` it starts only
on an Approve of the exact head; with only a carried Approve it waits without
dispatching, so the head keeps its one start for that Approve. It never starts a
pull request that changes `canary-read-only.yml`: that workflow's runs date each
push for the check below, and a pull request controls it for its own runs. A
maintainer presses the button for one. GitHub
moves a reviewer's latest review onto a later merge of `main` (stale reviews
are not dismissed here), so `commit_id` alone is not trusted: the head must
also have reached the pull request before the Approve. The push time is the
newest `Canary (read-only)` pull_request run on the head from the pull
request's own fork and branch, which GitHub records; the commit's own dates are
set by its author and are not used. Only approve a fork pull request once you would have pressed the
button for it; to approve without starting Canary, add `hold` first.

GitHub can refuse to copy an approved fork head when it carries an older
workflow file, even if the pull request itself changes nothing under `.github/`
(#1309). Being behind `main` does not always cause a refusal; inspect the
push's `remote rejected` message rather than predicting it. The copy workflow
comments once per refused head, stays failed, and asks the author to merge
`main`; a clean merge keeps the approval and the scheduler can dispatch the new
head. Other push failures do not imply this remedy.

Most of those refusals were Renovate pin bumps in a workflow no Canary run uses
(`recalculate-hummingbird-gaps.yml`, two to four times a day), which an older
copy cannot affect. So before the copy, the check asks GitHub what `main`
changed under `.github/` since the branch last took from it
(`tools/fork_canary.py copy-plan`). When every out-of-date workflow or action
file is outside the Canary chain at both `main` and the head (the rule a carried
proof already uses, `canary.unreached_workflow`), the copy is pushed with the
workflow-file token and needs no merge of `main`. Unlike a `GITHUB_TOKEN` push,
that push starts the copy's own push-triggered workflows from the head's older
files, so each out-of-date file must also be one no push of `canary/pr-<N>` can
start (`branch_push_safe`: no push, create or delete trigger, or a push limited
to literal branch names or to tags). When the chain cannot be read, any
out-of-date file is one Canary uses or could start on the copy, or the compare
call fails, it is pushed with `GITHUB_TOKEN` as before, and GitHub's refusal
stands.

An Approve also covers a later head that only merged `main` into the approved
commit. When `main` changes a pipeline path, every fork branch has to merge it
and run Canary again, and asking each maintainer to approve again after every
such merge kept the start manual (on 2026-11-20, #972 and #1230 each needed a
hand-started run three times). So the workflow fetches the pull request's
commits as history (never checked out) and reads every push GitHub recorded on
the branch. The commit that was the head when the maintainer approved is the
newest push at or before the Approve, never the review's `commit_id`. The
Approve covers the current head when `tools/fork_canary.py merge_only_problem`
finds nothing between the two but clean merges of `main`: every rule of the
carry-over below except the last. The review's `commit_id` must then be the
approved commit or one GitHub moved the review onto: the current head or one
of those merges (on #972, GitHub left an Approve on a merge that three later
merges had passed). A `commit_id` anywhere else, such as a commit older than
the approved one, needs a new Approve, and the skip line says so. Whether
`main` changed the pipeline does not matter here, since that is
why Canary has to run again, not something to review. The Approve also
covers a rewritten branch, such as a squash or a rebase onto newer `main`, when
the pull request's own diff is byte for byte the approved one, context lines
included, touches no `.github/` path and changes no binary file
(`approval_carry_problem`; on #1450 the author's agent squash-rebased five
minutes after the Approve with identical lines). On a rewrite the review's
`commit_id` must be the approved commit or the current head: the merges of
`main` GitHub may move a review onto exist only when the head descends from the
approved commit, so a review of any other commit the author put back into the
new branch does not count. The approved commit is fetched by its sha for that comparison; when
GitHub no longer serves it, a new Approve is needed. This is for the Approve
only: a Canary proof never carries over a rewrite. A merge that resolved a
conflict, any other commit, or a rewrite that changes the diff still needs a
new Approve. The comment on the pull request then names the commit
that was approved.

Fork dispatches may run concurrently for different PRs. Each cleans copies
of closed PRs, so two dispatches can list the same copy before either deletes
it. GitHub then returns `404` or `422 Reference does not exist` to the second
delete; that exact response means cleanup is already complete, not that dispatch
failed. Other API errors still fail the job. Keeping deletion idempotent
prevents successful Canaries from losing their automatic `refresh` job.

The pull request does not count the dispatched run's own `Canary` check: it
lives in the check suite of `canary/pr-<N>`, and the pull request rolls up only
its own branch's suite (observed on #622: the dispatched run passed on the head
commit while the pull request kept the fork run's red `Canary` and stayed
`BLOCKED`). So the fork's own `Canary` job passes on proof instead: a
`workflow_dispatch` run of `canary.yml` on `canary/pr-<N>` that completed with
success at exactly the pull request's head (`tools/fork_canary.py proof`). When
such a run finishes, the `refresh` job of the same workflow (it waits for the
run it dispatched, executes nothing from the pull request, and holds the write
permissions the re-run needs) re-runs the pull request's own `Canary`. A run
that began before `canary.yml` could read the proof reuses its old workflow
file and fails again, so the job then closes and reopens the pull request once
to start a fresh run on the same commit. A maintainer-run Canary that does not
pass is reported on the pull request and the check stays red. The press holds a
runner for as long as that run takes (about half an hour).

A proven head survives merges of `main` that change no pipeline path. The
repository requires branches to be up to date, so the hive or the author merges
`main` into the fork branch, and that new head has no run of its own: on #862
Canary passed at `345c7e6`, then hivecommons-hive[bot] pushed `48929a6` ("Merge
branch 'main'", parents `345c7e6` and `main`'s `07878565`). The pull request's
diff stayed the same, yet `Canary` went red and the hive nudged the contributor
again. The fork's `Canary` now also accepts a passed copy at an earlier head
when `tools/fork_canary.py carry_problem` finds nothing unreviewed and nothing
unbuilt between the two:

- the later head contains the proven one, and every commit it adds that is not
  on `main` is a two-parent merge with one parent on `main` and the other the
  proven head or another such merge. A contributor commit, a rewritten branch,
  or a merge of anything but `main` does not carry over;
- each of those merges has exactly the tree `git merge-tree --write-tree` makes
  from its parents, so a resolved conflict or an edit hidden in a merge does
  not carry over;
- the pull request's own diff against its merge base is unchanged: every hunk
  byte for byte, binary payloads and modes included. Only `index` lines and hunk
  positions are ignored, because `main` changing the same file elsewhere moves
  them (it did on #862: `config/upstream-sources.json` and a skill file), so the
  blob ids of those files differ even though nothing the pull request changes
  does;
- the diff touches no `.github/` path (a copy for one is not
  inherited), and the pull request targets `main`;
- what came in from `main` between the two heads' merge bases touches no
  pipeline path (`pipeline_changes`). The Canary built the proven head with
  `main`'s pipeline as it was then, so a merged pipeline change was never built
  with the pull request (#900 review). Only paths the Canary neither runs nor
  builds are exempt: `docs/`, `site/`, `tests/`, `.agents/`, `.claude/`,
  top-level `*.md`, and recipes outside the canary set (`packages/<name>/…`).
  Everything else counts, including `.github/`, `tools/`, `Justfile`,
  `config/` (the recipe-inventory exception above does not apply here),
  `locks/`, `Containerfile`, `.packit.yaml`, `.gitattributes`, `reports/`, files
  directly under `packages/`, and the canary set's own recipes. One exception
  inside `.github/`: a workflow or action file that no Canary run uses does
  not count (`tools/canary.py canary_reached` follows `canary.yml`'s local
  `uses: ./.github/...` lines at both merge bases; when the chain cannot be
  read, every `.github/workflows/` and `.github/actions/` path counts).
  Otherwise the
  notice says "main changed pipeline paths since … was built (…) … A maintainer
  must dispatch 'Canary for a fork pull request' again with head …": do that,
  with the new head, or let `canary-fork-on-approve.yml` do it when a
  maintainer's Approve covers the new head (above).

The `canary` job's checkout fetches the full, blobless history for this and
executes nothing from it. When `main` was merged while the maintainer-run
Canary was still running, the `refresh` job re-runs the new head's failed
`Canary` once, quietly; it never closes, reopens or approves for a head nobody
reviewed.

Expect this to carry over rarely: in the 60 `main` commits before #900, 56
touched a pipeline path. #862 itself does not carry over, because `07878565`
changed `tools/generated_sources.py`, `.packit.yaml` and `config/`.

The proof still cannot survive on a fork pull request that `main` keeps
overtaking with pipeline changes: each such merge from `main` is a new head
that does not carry over, and the hive cannot update a fork branch once `main`
changes `.github/workflows/` (its App has no `workflows` permission). In that
case a maintainer either updates the branch (a clean merge of `main`; a pull
request that changes `.github/` then needs an Approve on the new head) or
re-homes it instead. The maintainer creates `hive/adopt-<N>` from `main`,
cherry-picks only the pull request's own non-merge commits with `--signoff`
(authorship is preserved), resolves conflicts, runs `just check`, opens a new
pull request naming the original author, then links and closes the original.
An in-repository branch runs `Canary` with its own credentials, so no dispatch
is needed (#812 → #892, #877 → #893, #862).

## Canary in the merge queue

`Canary`, `Unit tests` and `Runtime contract` also run on `merge_group`, so a
merge queue can replace the ruleset's strict "up to date with `main`" policy
and recipe imports stop re-running and re-conflicting after every merge. A
queue run never builds and never publishes: it holds read-only tokens and
`pass1`/`pass6` refuse the event. `Canary` uses the PR number in the queue ref
(`gh-readonly-queue/main/pr-<N>-<sha>`) only as a candidate witness, not as a
membership list. It always compares that head's pipeline with the entire
synthetic commit (`tools/canary.py merge-group`), including changes from other
members. A docs-only member cannot exempt the group from this comparison.
Pipeline drift from `main` or another member fails closed and requires
"Update the branch so Canary proves the merged pipeline". A change to a
workflow or action file that no Canary run uses is not drift
(`tools/canary.py canary_reached`, the same rule as the carry-over above).
Do that: update the branch, let `Canary` pass on the new head, queue again. A
fork's proof carries over the same way, since its own `Canary` passed on proof
before the queue accepted it.
