# Architecture

For the whole path from a Dakota BuildStream element to an RPM in a Utah
image, see [`bst-to-rpm.md`](bst-to-rpm.md).

```mermaid
flowchart TD
  Fedora["Fedora spec + patches (recipe)"] --> Spec["RPM recipe"]
  Upstream["Direct upstream release / tag"] --> Verify["Checksum, signature and policy gate"]
  Verify --> Lock["Exact source lock"]
  Spec --> GHA["GitHub Actions\nGitHub-hosted runner"]
  Lock --> GHA
  GHA --> Stages["build-stage.yml\ncalled once per wave"]
  Stages --> Binary["hermetic mock build\nin the pinned utah-buildroot root"]
  Binary --> Repo["RPM overlay + repodata"]
  Repo --> GHCR["Signed, attested GHCR image"]
```

This factory is GitHub Actions' replacement for Copr. Fedora dist-git supplies
the recipe; the upstream release supplies the payload; source verification
precedes the build.

The previous architecture put execution on a remote Argo cluster with FSDK
containers and a local registry mirror. That was wrong; the execution model
is pure GitHub Actions. No external build service, cluster, or self-hosted
runner is part of this path.

Copr, Packit-as-a-Service, Koji, Bodhi, Testing Farm, Kubernetes, local Zot,
lab nodes, and self-hosted runners are not dependencies.

One exception is being built in alongside this path. `.tekton/` also builds
every package on a self-hosted Konflux instance, publishing only to that
cluster's own registry, and the maintainers have decided Konflux becomes the
publisher. Until that switch lands, the diagram above is still the path that
publishes. See [Konflux trial and decision](#konflux-trial-and-decision-2026-12)
and [`skills/konflux-dual-run.md`](skills/konflux-dual-run.md).

## Tooling

The target runner is GitHub-hosted `ubuntu-26.04`. The x64 and arm images
entered public preview on 2026-06-11
([announcement](https://github.blog/changelog/2026-06-11-new-runner-images-in-public-preview/)
and [runner image issue](https://github.com/actions/runner-images/issues/14226)).
For a public repository, the standard x64 runner provides 4 vCPUs, 16 GB of
RAM, 14 GB of SSD, and a six-hour job limit.

The current workflows still pin `ubuntu-24.04`. The migration to
`ubuntu-26.04` is outstanding; this document does not claim that it has
happened.

Package builds, generated-source reproduction, reproducibility probes, and
environment-sensitive validation run in GitHub Actions, in a container the
workflow starts with `docker run`.

Each workflow runs a digest-pinned container:

| workflow | container |
| --- | --- |
| `build-stage.yml` (package builds), `rebuild-rpms.yml` `preflight`, `publish-repository.yml` `precedence` | `ghcr.io/projectbluefin/utah-buildroot`, the factory's copy of `fedora:44`. The pin is in `config/buildroot-image`; `refresh-buildroot.yml` moves it weekly. The run pulls it once and shares the bytes with every job. |
| `packit-srpm-chunk.yml`, `import-rawhide-package.yml` (SRPM generation and import only) | `quay.io/packit/packit`, digest pinned |
| `recalculate-hummingbird-gaps.yml` | `quay.io/hummingbird-community/bootc-os`, digest pinned, for the installed set; `registry.access.redhat.com/hi/core-runtime:latest-builder`, a signed Red Hat Hardened Image, digest pinned and Renovate-tracked, for the Hummingbird repoquery |
| `bootstrap-direct-sources.yml` (dispatch only) | `ghcr.io/projectbluefin/utah-buildroot`, pulled by the digest in `config/buildroot-image`, for `rpmspec` with Fedora's macros |

Package builds use the hermetic mock lane (default since [#264](https://github.com/projectbluefin/utah-packages/issues/264)): mock resolves
a build-root lock, and then builds offline from exactly the locked RPMs. [#43](https://github.com/projectbluefin/utah-packages/issues/43)
recorded this decision, and `AGENTS.md` describes the same split.

`.github/workflows/packit-srpm-pilot.yml` proves the SRPM path but is
verification-only and manual-dispatch-only: its full-inventory fan-out is not
a PR or merge check and its output is not published. Its `discover` job emits the package list from
`tools/packit_workflow.py packages`; its per-package `srpm` matrix has
`fail-fast: false` and is fanned out over chunks of 250 by
`tools/packit_workflow.py chunks`. The chunking is not cosmetic: GitHub caps a
matrix at 256 jobs and expands a larger one to nothing rather than rejecting
it, so once the monorepo passed 256 packages the pilot failed on every run with
a green `discover` above an `srpm` job that never existed. The `discover` guard
asserts the package list is non-empty, which a list of several hundred satisfies while
still producing no jobs. Each matrix job uses `tools/source_pipeline.py` to fetch
and verify the configured sources and stage them beside the spec, then runs
`packit srpm --preserve-spec`. It uploads one SRPM artifact and stops there:
it does not feed the overlay or publication, and nothing consumes its output.

### What Packit is for here, and what it is not

Packit stays, scoped to what it is good at: **turning a recipe into an SRPM and
proving the spec is well formed.** Run against this monorepo it does that in
three or four seconds a package:

```text
flac-1.5.0-9.fc43      SRPM OK in 4s
libnice-0.1.23-3.fc43  SRPM OK in 4s
dracut-111-2.fc43      SRPM OK in 3s
```

That is worth having as a gate. A malformed spec fails in seconds rather than
after a build lane has installed a build root and compiled for minutes --
`dracut` sat behind a lowercase month in a `%changelog` date, the sort of thing
an SRPM step catches immediately.

Packit is **not** replacing the binary lane, and the disttags above say why.
`packit srpm` yields `flac-1.5.0-9.fc43`; this factory ships
`gnome-shell-extension-gsconnect-72-3.hum1.bfin`. The whole reason the factory
exists is to rebuild against Hummingbird so that sonames match the image it
feeds -- the staging work behind `libheif`, `abseil-cpp` and `ffmpeg` is
exactly that problem. A Fedora-chroot SRPM does not answer it.

**Copr is the shape in which Packit could take over the binary lane, and we are
not pursuing it now.** Packit builds binaries through `copr_build` jobs, and
Copr offers Fedora chroots; producing `hum1.bfin` RPMs would need a custom Copr
chroot carrying the Hummingbird repository, plus the exclusion rules the lane
scripts already encode (Fedora must not answer for what the factory rebuilds,
and one Hummingbird package must not answer for another -- see the ruby
default-gems conflict). That is a migration of the build root itself, not a
change of build driver. Recorded here so the option is not rediscovered from
scratch; tracked with the wider question in
[#43](https://github.com/projectbluefin/utah-packages/issues/43).

Two consequences worth stating plainly:

- Packit does not do source acquisition either. It logs *We are unable to
  download remote sources from spec-file ... skipping downloading of remote
  sources*, so `tools/source_pipeline.py` remains the only thing fetching and
  verifying upstream archives, in both lanes.
- `.packit.yaml` declares packages but carries **no `jobs:` section**, so the
  Packit service performs no work on a pull request. The manifest is a
  precondition for Copr builds, not evidence of them. The only thing exercising
  Packit is the pilot workflow.

The root Packit configuration and the source lock both cover every recipe:
`tools/validate.py` fails when a recipe under `packages/` has no
`.packit.yaml:packages` entry or no `config/upstream-sources.json` lock, and
`tests/test_recipe_set_agreement.py` holds the three name sets equal. For the
live size and provenance split, run `python3 tools/validate.py`; it ends with
a line of the form:

```text
validated N source RPMs (A master, B rawhide, C upstream)
```

This document quotes no inventory counts: every recipe import would have to
edit them, and concurrent imports would conflict on them.

## Current binary pipeline

`.github/workflows/rebuild-rpms.yml` is the current binary lane. Its
`prepare`, `preflight`, `precedence` and `publish` jobs, and the
`build-stage.yml` it calls, all run on `ubuntu-24.04`; the migration to
`ubuntu-26.04` remains open.

| job | verified behavior |
| --- | --- |
| `prepare` | Runs `rpmspec` over every recipe in the build root (`tools/extract_buildrequires.sh`) and solves the BuildRequires graph (`tools/build_graph.py`). Selects every package whose input digest differs from the one recorded on the published image (`tools/factory_state.py`), every stale published build, and the direct BuildRequires dependents of both; a full rebuild selects everything. Orders the selection into waves by longest path over the graph, a config `stage` only ordering the members of a cycle, and writes the plan with the reason for each package to the job summary. A chain deeper than the fourteen waves fails and names the package rather than dropping it. |
| `preflight` | Resolves BuildRequires for the selected packages with dnf in the real build root and uploads a worklist of unsatisfiable ones; it is `continue-on-error` and advisory. The graph that orders the waves comes from `prepare`. |
| `rebuild0` through `rebuild13` | Fourteen calls to the reusable `build-stage.yml`, one per wave, each a `fail-fast: false` package matrix. Each later wave downloads the artifacts of strictly earlier waves, creates a local `[stages]` dnf repository with `createrepo_c`, and resolves against it. |
| `precedence` | Checks that each produced RPM outranks what Fedora 44 and Hummingbird already offer, and reports any name Hummingbird also provides. A source package with a losing RPM is named in its `losers` output and kept out of the repository; it does not fail the job. |
| `publish` | Seeds from the verified previous image, replaces the RPMs of each source package this run built (and did not lose precedence) by source name, removes the bootstrap RPM, creates and signs repository metadata, validates the Hummingbird-only transaction over the whole candidate, and publishes a GHCR OCI image that is both cosign-signed and provenance-attested. A failed package keeps its previous build. |
| `report` | Runs whether or not publish did. Names every selected package that did not publish -- from the run's own artifact list -- in the job summary, and on `main` opens, updates or closes the tracking issue *Factory: packages failing on main*. |

A minority of packages carry a hand-assigned `stage` in
`config/upstream-sources.json`. Since waves are solved from BuildRequires it is
consulted only between members of one BuildRequires cycle, to decide which
builds first -- `malcontent-bootstrap` before `flatpak` before `malcontent`.
Elsewhere it is ignored; the solved order is twelve waves deep, where the hand
stages went to ten and had missed real edges.

`.github/workflows/build-stage.yml` is the wave itself, and the only place a
package is built. It takes a stage number and a JSON list of packages; it
knows nothing about the other waves beyond the artifacts they left behind.
Ordering lives entirely in the caller.

The five dependency stages pass their output between jobs as workflow
artifacts. A later stage downloads those artifacts into `work/prior`, creates
the local `[stages]` repository there, and uses that repository for the
transaction; the artifact handoff and the dnf repository are both part of
the dependency mechanism.

A package builds in the hermetic mock lane unless it declares `build_lane:
container`. `tools/hermetic_build.sh` renders the mock config
(`tools/mock_config.py`), lets `mock --calculate-build-dependencies` resolve
every BuildRequires into `buildroot_lock.json`, keys the package cache on the
locked NEVRAs, materializes the lock into a local repository and runs `mock
--hermetic-build` under `unshare --net`, as an unprivileged `mockbuilder`.
The lock, the mock config and its hash are uploaded per package
(`lock-s<N>-<pkg>`).

On the container lane, the workflow stages the verified source inside the
Fedora 44 container and runs `rpmbuild -br` to resolve generated
BuildRequires, followed by `rpmbuild -ba` to produce the binary RPMs.

### Incremental publication

Publication follows Fedora and Hummingbird: each good build goes into the
repository. The candidate is the previous published image, verified, with
every source package this run built replacing its own previous RPMs, by
source name so a dropped subpackage leaves with it. A package that failed to
build, or built but does not outrank Fedora or Hummingbird, keeps its
previous published build, or stays absent if it never had one.

What still gates the tag is the Hummingbird-only consumer transaction over the
whole candidate: it is what protects Utah. If the new set does not resolve,
the tag does not move, however many packages built. `tools/publish_gate.py`
decides the replacement (`assemble`), models the gate (`publish_allowed`) and
checks the publish job against both; `tests/test_incremental_publish.py`
drives them through each failure mode.

Publication happens as waves finish, not once at the end. After waves 0, 1,
2, 4, 7 and 10 (`publish0` to `publish10`, `EARLY_WAVES` in
`tools/rebuild_plan.py`), `rebuild-rpms.yml` calls `publish-repository.yml`
for waves 0..k. A slot runs only when its waves add something since the
previous slot and a later wave still has work. A final call covers every
wave. Each publication seeds from the image the previous one pushed, which
the witness check accepts because it carries this run's id, and each is
gated on its own Hummingbird-only transaction. So a one-line fix to a wave-0
library publishes when wave 0 finishes, not when the slowest package in the
same run does.

A build that would break that transaction is held back instead of blocking
everything (`tools/publish_holdback.py`). An example is a library whose
soname moved while a published consumer still needs the old one. Before
assembly, the publication compares the candidate's metadata with the seed's
and Hummingbird's. Every new build that drops a capability a published
package needs is held, and so is every new build whose Requires nothing
provides. Only what the transaction installs is judged. Every other build in
the publication that was built against a held build is held too. A build
counts as built against a held build when it BuildRequires that build (the
build graph), or when its binaries need what only that build provides. A held build keeps its previous published build and is
recorded as `withheld` on the image, and every run retries it. The
transaction then judges exactly what will be pushed. If it still fails, an
early publication pushes nothing. The final one fails the run either way:
when the transaction fails it pushes nothing, and when it held something
back it first pushes the resolvable subset.

A second, advisory check follows it: what Utah actually installs. The gate's
contract is about 78 packages; Utah installs about 120 -- its base
manifest's (`packages/base.toml`, `packages/bluefin.toml` before
projectbluefin/utah#1253; the fetch falls back to the old name on a 404)
`[fedora]` and `[fedora_v44]` plus Utah's `[gnome]`, `[parity]`, `[hardware]`,
`[services]` and `[build]`, minus `[unavailable]`. `tools/utah_install_set.py`
computes that set with Utah's own `scripts/install-packages.py`, fetched from
Utah's `main` with its repository files, and resolves it in the Hummingbird
base image against the candidate plus Hummingbird, naming every package that
does not resolve. It warns rather than blocks, so one gap cannot freeze every
other package: the job summary lists them, and on `main` the report job keeps
one *Utah install set: <package> does not resolve* issue per package, closing
each on the first run in which it resolves.

It used to be atomic: one failed package held back every other one, and over
four weeks 3 of 117 full runs published while one flaky `fish` test blocked
everything behind it.

### Preserving completed package builds

Each successful package build is also written immediately to a
content-keyed OCI cache, so a later run can restore completed RPMs even when
the earlier run never published a repository. Restored RPMs follow the same
stage-artifact and final-gate path as freshly compiled RPMs.

The key binds the recipe, prepared build-root digest, prepare-time factory
digest, resolved build-root NEVRAs and disttag. Rebuild planning remains
authoritative: directly changed and stale packages are excluded from reuse.
The full rationale and invariants are in
[`docs/skills/package-build-cache.md`](skills/package-build-cache.md).

### Triggers: incremental on merge, daily retry, weekly full

| trigger | builds |
| --- | --- |
| push to `main` touching `packages/**` or `config/**` | what changed since the published image, plus its direct BuildRequires dependents |
| daily, `03:17 UTC` | the same, plus every package whose last attempt failed |
| weekly, Sunday `01:23 UTC` | everything, against the cache |
| dispatch | the same as daily, or everything with `full` |

`refresh-buildroot.yml` opens the build-root pin PR on Saturday 04:23 UTC.
The rule is to merge it on Saturday, early enough for the merge's push run to
finish before the Sunday full run. That push run is the week's one cold rebuild,
and it writes the cache the full run then reads (#1213). Holding the PR for the
rest of the week is deliberate (#1207).

What changed is read from the `org.projectbluefin.factory.state` label on the
published image: the input digest of every build in it -- recipe files,
inventory entry, build-root pin and Hummingbird repository. A git diff from
the previous push cannot answer that once runs queue, and a NEVR comparison
misses a recipe fix that does not move the release. An image without the
label (the first run after this landed) falls back to both.

Runs on one ref are serialized and never cancelled: GitHub keeps one run
pending and replaces an older pending run with a newer one, which is safe
because the newer run selects against the published state and so builds the
union. The daily run moved off `06:41 UTC`, where it collided with
`bump-upstream-sources.yml`. The daily bump pull request is gated by
`bump-upstream-gate.yml`, which builds exactly the bumped recipes (publishing
nothing). A trusted default-branch receiver validates the successful gate
and uses an App token to enqueue or merge only that built head. When the
merge queue drops that head because main changed a pipeline path,
`bump-upstream-requeue.yml` merges main into the branch and gates it again.
The actual App/queue push to `main` starts factory publication; see
[`docs/skills/upstream-version-bumps.md`](skills/upstream-version-bumps.md#the-bump-gate).
Other pull requests run validation and the canary, never the factory.
The rationale is part of the cache contract in
[`docs/skills/package-build-cache.md`](skills/package-build-cache.md#triggers-queueing-and-batching).

### The pipeline canary

`.github/workflows/canary.yml` proves a pipeline change in minutes instead of
hours into a full run. It calls `rebuild-rpms.yml` itself through
`workflow_call`, so it runs the real jobs, over a fixed set: `libical` and
`vulkan-headers` at stage 0 and `vulkan-loader` at stage 4, which
BuildRequires `vulkan-headers = %{version}` -- only stage 0's output satisfies
it. Every source in the set is on the Fedora lookaside, so the canary fails on
the pipeline and not on a flaky upstream host.

| pass | what it proves |
| --- | --- |
| `pass1` | The set builds, passes precedence and a Hummingbird-only transaction over every binary it produced, and publishes, signs and attests `utah-packages:canary-<pr>`. Never `latest`. `verify-publish` then reads that digest with Utah's own `scripts/check-repo-availability.py`, fetched from Utah's `main`, asserts two layers with repodata first, and verifies the signature and provenance. |
| `pass2` | The same set again compiles nothing: every build is a cache hit, so the key is stable from one run to the next. |
| `pass3` | The same set plus `python-typing-inspection` with its recipe perturbed in the checkout: that one compiles and every other package still hits, so one package's change does not invalidate the cache wholesale. |

The cache is salted with a digest of the build path (`tools/canary.py
salt`), so a change to how packages are compiled compiles for real in
`pass1`, and any other change reuses the previous canary's builds. Canary
entries never share a key with production ones: an empty salt leaves the
production key unchanged, which `tests/test_package_cache_key.py` asserts.

It runs on every pull request and on every merge queue group. The `Canary`
job is the required check and passes without building anything when no
pipeline path changed (`.github/workflows/`, `.github/actions/`, `tools/`,
`config/`, `Containerfile*`). Do not dispatch a full run to prove a pipeline
change before the canary is green on it.

A merge queue group (`merge_group`) never builds: every build pushes a
package-cache image and `pass1` publishes and signs a canary tag, and nothing
may publish from a queue ref. Only `changes` and the `Canary` gate run there,
both with read-only tokens, and `pass1`/`pass6` refuse the event outright.
`tools/canary.py merge-group` uses the queue-ref PR number as a candidate
witness, not a list of members. It always compares that head's pipeline
against the entire synthetic commit, even when the candidate changed only
documentation. An unreadable ref, a moved head, or pipeline drift from `main`
or another member fails the group; the author updates the branch so Canary
proves the merged pipeline, then queues it again.

It is not a mock build, and this is the most misleading thing about the file:
`build-stage.yml` installs `mock` and never invokes it, then hand-simulates
what mock would have set up. Its own comments say so — *"mirroring Hummingbird
mock.cfg"*, *"the plain fedora image is not a build root: it lacks the group
mock installs"*, *"mock defines USER in its build root; a bare container does
not"*. So there is no clean root per build, no hermetic mode, and no reset
between packages. Moving to real mock is agreed and unbuilt; see below.

## Repository gates

The repository gates are enforced across CI workflows and collected in `Justfile`:

| Gate | Command | Enforced in | What it gates |
| --- | --- | --- | --- |
| Factory onboarding contract | `tools/factory_contract.py` | `.github/workflows/validate.yml`, `.github/workflows/bot-pr-validate.yml` | Skill router coverage, skill front-matter, the `AGENTS.md` self-improvement mandate, the pinned `projectbluefin/common` sidecar, banned changelog and session-notes files, and relative documentation links |
| Package factory configuration | `tools/validate.py` | `.github/workflows/validate.yml`, `.github/workflows/bot-pr-validate.yml` | Import provenance in `.hummingbird-upstream.json`, source-lock coverage, Packit configuration for every recipe, and the Fedora-primary-URL ratchet in `config/fedora-primary-sources.txt` |
| Workflow shell quoting | `tools/check_workflow_quoting.py` | `.github/workflows/validate.yml`, `.github/workflows/rebuild-rpms.yml` (`prepare`), `.github/workflows/bot-pr-validate.yml` | Shell-quoting safety of build scripts embedded in GitHub Actions workflows |
| Runtime contract | `tools/runtime_contract.py config/bluefin-packages.toml config/runtime-contract.toml --check` | `.github/workflows/validate.yml`, `.github/workflows/rebuild-rpms.yml` (`prepare`), `.github/workflows/bot-pr-validate.yml` | Image manifest resolution against the pinned Hummingbird runtime contract |
| Unit tests | `pytest tests` / `unittest discover` | `.github/workflows/validate.yml`, `.github/workflows/rebuild-rpms.yml` (`prepare`), `.github/workflows/bot-pr-validate.yml` | The tooling in `tools/`, including `tools/publish_gate.py`, whose regression test asserts the rebuild-rpms.yml publish job replaces only what a run built, keeps a failed or precedence-losing package at its previous build, and never publishes a candidate whose Hummingbird-only transaction does not resolve |

`just check` runs all five gates (`factory-check`, `validate`, `workflow-quoting`,
`runtime-contract`, `test`), and `tests/test_gate_catalog.py` structurally
asserts that the documented local gate and CI agree on the enforced gate set in
both directions. `just test` remains available to run the test suite on its own,
and `pre-commit run --all-files` adds YAML, JSON, and TOML hygiene plus
actionlint and the SHA-pinning rule for third-party actions. None of these
publish anything; publication gates live in the rebuild and compose workflows.

### Checks versus merge requirements

The gate table describes executed validation, not branch protection.
`Validate bot pull requests / validate` runs only when dispatched for an
allowed bot branch; its failure reporter posts a comment. A red check or that
comment does not itself prevent merging. The `main — review policy` ruleset
requires `Canary`, `Unit tests` and `Runtime contract` from GitHub Actions
(app ID 15368). Operators can inspect the live requirements with:

```sh
gh api repos/projectbluefin/utah-packages/rules/branches/main \
  --jq '.[] | select(.type == "required_status_checks" or .type == "merge_queue") | .parameters'
```

All three required checks also run on `merge_group`, so a merge queue can
replace the strict "branch must be up to date" policy: instead of every open
pull request rebasing and re-running after each merge, the queue tests each
entry on top of `main` and the entries ahead of it. `validate.yml` runs the
same read-only jobs on the queue commit; `Canary` decides without building, as
described under the pipeline canary. `tests/test_merge_queue.py` executes the
queue decision scripts, while `tests/test_canary_relevance.py` exercises
cross-member pipeline drift against real Git histories.

A required queue changes how merges happen, and these automations merge:

| Automation | How it merges | Under a required merge queue |
| --- | --- | --- |
| `bump-upstream-gate.yml` and trusted `bump-upstream-enqueue.yml` receiver | Scoped App token, one-shot SHA-pinned merge without a queue, or `enqueuePullRequest(expectedHeadOid)` with a queue | Queue admission never dispatches publication; only the eventual App/queue push to `main` publishes RPMs. A head the queue drops for failed checks while main moved on is updated and gated again by `bump-upstream-requeue.yml`, which never merges or enqueues itself |
| Renovate (`renovate.json`: `upstream-source` and `build-root-image` digests) | `platformAutomerge`: GitHub auto-merge, as `renovate[bot]` (a GitHub App) | Works: auto-merge enqueues, and App events start `merge_group` runs. Needs "Allow auto-merge" on |
| Pull requests opened by `import-bluefin-rawhide.yml` | Not merged by automation | A maintainer enqueues them like any other pull request |
| Pull requests opened by `import-rawhide-package.yml`, `refresh-buildroot.yml` | Opened with the scoped mergeraptor App token; the Hive reviews and merges them as trusted bot PRs | Same path as the Hive row below |
| Hive (`hivecommons-hive` App) | Deployed Hive policy, outside this repository | Its native-queue handoff must be deployed and explicitly enabled for this repository and `main`; installed App access alone does not enable it |

Keep strict freshness until the selected admission path is configured and an
App-enqueued synthetic-group run has been observed with every required check.
For Hive, configure `auto_merge.native_merge_queue` in its deployed settings;
do not infer enablement from source support. If Prow remains a competing
`GITHUB_TOKEN` enqueuer, resolve that ownership before requiring the queue.

For a bot PR, inspect validation on its current head before merging, in
addition to the required checks. To make bot-only validation merge-blocking,
first provide one consistently named aggregate check for **every** PR head,
including explicitly dispatched `GITHUB_TOKEN` bot proposals, and for every
merge group. Then add that exact check context, with the GitHub Actions
source, under required status checks in the `main — review policy` ruleset.
Verify a failing candidate is blocked and a passing candidate is mergeable
before relying on enforcement. Do not simply require the current bot-only
`validate` check: ordinary PRs cannot satisfy its bot identity guard and would
wait forever for that check. Do not remove Canary when adding a requirement.

## Agreed direction, not yet built

Recorded from a design review against Hummingbird's own factory. The sections
above describe what the workflows do; everything below is decided and unbuilt.
Each row states the decision and the evidence that motivated it, so a later
reader can tell a considered choice from an accident. Decisions that have since
been implemented are described above, in the present tense, rather than kept
here as a list of completed work.

| Decision | Today | Agreed | Why |
| --- | --- | --- | --- |
| **Scope** | "the desktop stack Hummingbird does not ship" | Everything above the base OS that Bluefin's contract needs; never Hummingbird's toolchain | Utah is Bluefin recreated on Hummingbird, and we package it ourselves. Owning an ABI inside a six-hour runner is not a job worth taking from people who do it well. |
| **Hummingbird overlap** | `precedence` reports any shared package name as a mistake | Allowed, but declared per package in `config/upstream-sources.json` | A general factory legitimately rebuilds things Hummingbird also ships. Undeclared overlap is still a mistake. |
| **Build engine** | The hermetic mock lane by default (`backend: hermetic`); packages with `build_lane: container` in `config/upstream-sources.json` stay on the hand-built container root, each with a `build_lane_reason` | Mock, hermetic | Built. The container lane reimplemented mock by hand (*"mirroring Hummingbird mock.cfg"*, *"mock defines USER in its build root; a bare container does not"*). It remains for declared exceptions -- none yet: a 24-package subset (Rust and Python with generated BuildRequires, meson/cmake C, `%check`-heavy git, fish, flac, libratbag, pipewire) built on the hermetic lane -- and the canary's `pass6` keeps it proven. Whether Packit drives mock is still [#43](https://github.com/projectbluefin/utah-packages/issues/43). |
| **Buildroot** | Solved live against whatever the repos serve at that moment, except on the hermetic lane | Resolve once, write `buildroot_lock.json` as a run artifact, build offline from it | Built as the hermetic lane (`tools/hermetic_build.sh`): `mock --calculate-build-dependencies` resolves every BuildRequires, dynamic ones included, into `buildroot_lock.json`, which records EVR, arch, URL and header digest per package and the bootstrap image by digest; the lock is materialized into a local repository and the build runs under `unshare --net`. The lock is uploaded per package (`lock-s<N>-<pkg>`) and is the cache key's root. Hummingbird's `ci/build_rpms.sh --hermetic` is the same mechanism. |
| **Compiler cache** | `sccache` against the Actions cache service, over the network | Mock's `ccache` plugin plus `actions/cache`; delete `.github/actions/setup-sccache` | Hermetic mock is network-isolated. sccache would degrade to a total miss and look like "builds got slower" rather than failing. |
| **Architecture** | `x86_64` hardcoded in the Hummingbird repository id and the sccache URL | Stay x86_64 only | Deferred deliberately, not overlooked. |
| **Fork state** | `.hummingbird-upstream.json` pins a Fedora commit and tree; drift is invisible | Compute drift against the pinned commit in CI; an undeclared diff fails | Hummingbird labels every package `clean`, `modified` or `independent` and requires a reason for `modified`. Computed rather than declared, so it cannot rot the way the stage integers did. The recorded `tree` cannot be recomputed offline: the import drops files dist-git carries, so pango records tree `bdf8be16` while its three imported files hash to `f80aca67`, the difference being `.gitignore`. Drift detection has to fetch the pinned commit rather than rehash the working tree. |
| **Ship the lock** | The published image contains only `repository/` | Ship `buildroot_lock.json` inside it beside the RPMs | Provenance now records what built the image; the lock is what records what went into the packages. Waits on the lockfile above. |
| **Tooling shape** | 14 scripts in `tools/`, plus workflows that hand-edit config | One authoritative CLI | Hummingbird's `ci/dist_git.py` owns import, update, sync, rebuild, rename and metadata. Their single most transferable practice. |

These rows are a design review's conclusions, and one of them collides with an
already-approved design: `docs/superpowers/specs/` describes a Packit-driven
Mock factory approved by the maintainer, which this review did not account for.
Both agree the build belongs in mock. They differ on whether Packit drives it,
and that difference decides the build container and the fate of roughly 1,445
lines of Packit configuration and tooling. It is
[#43](https://github.com/projectbluefin/utah-packages/issues/43), and nothing
here acts on it.

## Konflux trial and decision (2026-12)

[#1481](https://github.com/projectbluefin/utah-packages/issues/1481) asked
whether to keep building on a self-hosted Konflux (the karnataka k3s cluster)
next to GitHub Actions, and to decide from the evidence. The trial built a
400-package cohort with Pipelines-as-Code from a fork, publishing only to the
cluster's own registry. The detailed tallies and logs are in the maintainers'
comments on #1481. This section keeps what a later reader needs to see why
the choice was made.

### Decision

- **Keep Konflux and make it the publisher.** James decided on 2026-12-19:
  switch now, with no week-long dual-run waiting period. Utah is alpha, so
  the risk of breaking things is accepted and problems are fixed forward. The
  "stop" branch of #1481 was not taken, so its teardown checklist does not
  apply. The trial-only parts (smee forwarding, the trial signing key, the
  GitHub schedule Konflux replaces) are removed at cutover instead.
- **Supporting calls (2026-12-18):** a repository webhook through a
  Cloudflare Tunnel (`konflux.reilly.asia`) instead of smee, dex with GitHub
  OIDC for maintainer login, and keyless cosign signing from the start.
- **What remains is technical, not a waiting period.** The webhook route is
  live, and #1566 merged the `.tekton/` configuration together with the
  pull-request isolation fix (#1565): the first main push created 399 push
  PipelineRuns. Until all cutover prerequisites below are met, GitHub Actions
  remains the publisher (see [`skills/konflux-dual-run.md`](skills/konflux-dual-run.md)):
  - **Keyless signing and GHCR promotion.** Public Fulcio does not accept a
    dex or k3s issuer, so the recommended route is a private Sigstore (Fulcio
    and Rekor) on the cluster, trusting the Tekton Chains service account,
    paired with the GHCR promotion path.
  - **Trusted-only writes to the build cache
    ([#1584](https://github.com/projectbluefin/utah-packages/issues/1584)).**
    The in-cluster zot cache currently accepts unauthenticated writes over
    plain HTTP from any pod in `default-tenant`, and push builds trust cache
    hits without verifying them before publishing. This is accepted for
    Phase 1 while output stays internal and pull-request PipelineRuns no
    longer run on the cluster (#1592), with no cluster change now; before
    Phase 2 publishing begins, the cluster must enforce that the cache is
    writable only by trusted push-lane pods (for example, a NetworkPolicy
    restricting `zot:5000` ingress to push-to-main pods plus zot write
    authentication scoped to the push task).
  - **Stage-ordered build waves and `work/prior` handoff.** GitHub Actions
    solves the BuildRequires graph into waves and passes strictly earlier
    waves' RPMs in `work/prior`. Konflux currently shards
    `config/konflux-cohort.txt` by file size and starts every PipelineRun
    independently with an empty `work/prior`, and does not yet rebuild direct
    dependents when a linked library moves (nor include `SLOW_PACKAGES` on
    shared-file changes). Without wave ordering, a push that updates a library
    and its consumer can build the consumer against the old library or fail to
    resolve a new in-push `BuildRequires`. The wave-ordering design is deferred
    to a follow-up.
  - **Automated refresh of the verified factory repository (`FACTORY_REPO`).**
    `tools/konflux_factory_repo.py` and `.tekton/tasks/sync-factory-repo.yaml`
    pull the published factory image by digest, verify its keyless cosign
    signature with the same policy `build-stage.yml` uses, and atomically write
    `factory/` on the shared cache workspace; `.tekton/tasks/build-rpm-package.yaml`
    fails closed if `factory/` is missing. Before cutover, cluster automation
    must keep `factory/` refreshed after each publish (and rebuild selection
    must stay consistent with it) so builds do not read a stale tree and a
    rebuilt cluster can recreate it from this repository alone.

### Evidence

Success rate, deduped to the latest PipelineRun per package:

| Run | Succeeded / 400 | Notes |
| --- | --- | --- |
| 2026-12-12 trial | 355 | Most failures were trial wiring: no factory repository, so stage ≥3 packages could not resolve in-set BuildRequires (15 lock-resolve exit 30), and BestEffort pods at concurrency 16 got killed (24 exit 255) |
| 2026-12-13 single cohort | 296 | 13h49m wall time, inflated by a missing `konflux-scratch` StorageClass and a Pipelines-as-Code v0.55.0 queue stall |
| 2026-12-14 cohort | 381 | |
| 2026-12-18 cohort, after retriggering transient failures | 390 | The remaining 10 were real package failures, each with its own issue (#1538–#1540, #1547–#1552, #1554), not infrastructure |

- **Throughput:** 28 packages an hour at concurrency 8, up from 19.5 an hour
  before tuning. Concurrency 12 reached 34 an hour but pushed `/var` to 91%,
  so it stays at 8 until pod pruning is automated.
- **Cache:** a content-hash hit was verified on the in-cluster zot cache
  (miss, publish, then `CACHE_HIT=true`), and the cache grew past 400 tags.
  The time a hit saves on a heavy package was not measured. That cache is not
  shared with GitHub-hosted CI.
- **GitHub runners, for context:** successful `rebuild-rpms.yml` runs on
  `main` between 2026-12-02 and 2026-12-19 took from about 4 minutes to 15h27m
  end to end. Each one rebuilds only what changed, so these are not the same
  workload as a full Konflux cohort.
- **Not measured:** the per-package time from opening a pull request to a
  signed artifact, on either system. Konflux had no signing in the trial, and
  GitHub's incremental runs give no full-cohort figure on the same commit.
  Measure it once keyless signing is in place.

### Upkeep log

Breakages the trial hit, so the same ones are recognised next time. Operator
hours were not recorded.

- Pipelines-as-Code reads only about the first 512 KB of a `.tekton` file.
  The single 1.3 MB file silently triggered 166 of 400 packages, so the
  PipelineRuns are now split at most 100 per file.
- A missing StorageClass stalled the start of a cohort for about 40 minutes.
- A Pipelines-as-Code v0.55.0 queue stall froze promotion for about 1h45m,
  until a state-annotation fix.
- Failed pods were pruned before their logs could be read, which left some
  exit-255 failures unclassified.
- Succeeded pods piling up took `/var` from 85% to 91% in about two hours,
  so pruning on a schedule is needed before production.
- A trailing newline in the in-cluster webhook secret made webhook delivery
  fail until the secret was fixed and the main push was redelivered.
- Single-package retriggers need the full PipelineRun name:
  `/test <pkg>-on-pull-request`, not `/test <pkg>`. Pull-request
  PipelineRuns were removed on 2026-12-21: a single `config/` PR fanned out
  399 builds that published nothing, so Konflux now runs push-to-main only
  and GitHub Actions validates pull requests.
