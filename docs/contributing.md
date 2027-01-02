# Contributing

## Adding a package

Use **Actions → Import Rawhide package**. It runs `tools/import_rawhide.py`,
which clones Fedora dist-git at a single commit, copies the recipe — spec,
patches, `sources` — into `packages/<name>/`, records the exact commit and
tree in `packages/<name>/.hummingbird-upstream.json`, and opens a pull request.
It imports a recipe, never a binary RPM.

Name the **source** package, not a binary subpackage: `gnome-desktop3`, not
`gnome-desktop-4`. Fedora's source package name is often not the one you were
looking for, which is why searching for the binary finds nothing to fork.
`perf` is the extreme case: it has no dist-git of its own and is built from
the `kernel` source package (`%package -n perf` in `kernel.spec`, sharing the
kernel's version and release), so carrying it means importing the whole kernel
recipe, not a small tool. `strace` is an ordinary standalone import (see #625);
the `perf` work in that issue remains separate and unresolved.

Flatpak-first (standing policy): do not import recipes for end-user
applications Utah already ships as Flatpaks (see the `[flatpak]` app list in
projectbluefin/utah `contracts/bluefin-desktop.toml` — e.g. Papers,
Showtime). Factory RPM builds are for system components, drivers,
thumbnailers, CLI tools, and libraries. The one narrow exception is a
transitional native payload with no Flatpak-provided equivalent (e.g.
`totem-video-thumbnailer` until a native GStreamer thumbnailer lands);
record the exception and its drop condition in the import PR.

Then give it a source. A recipe with no entry in
`config/upstream-sources.json` is not eligible to build: `tools/validate.py`
fails, because the recipe alone says nothing about which upstream release its
payload comes from. `tools/bootstrap_upstream_sources.py` proposes candidates
by resolving `Source0`, and accepts one only when it is an upstream HTTP(S)
URL whose bytes download directly — never Fedora's lookaside cache.

Some Fedora `Source0` archives exist only in the lookaside because a packager
repacked them by hand: `gpm` removes `doc/specs` from the upstream release for
licensing reasons, and only Fedora's lookaside cache holds that hand-made
tarball. No upstream URL serves those bytes. Do not lock the lookaside copy as
`url`; add a deterministic transformation from the SHA-512-pinned upstream release to
the generators, lock it as a `generate` entry, and repin
`packages/<name>/sources` to the generated digest. Diff the unpacked tree
against Fedora's archive first: for `gpm` they are identical.

`tools/generated_sources.py` is the entry point (the `METADATA`/`GENERATORS`
registries and the CLI) and re-exports every generator name. The code lives in
three siblings: `generated_sources_common.py` (reachability, recipe parsing,
hashing), `generated_sources_archives.py` (rewrites of one upstream archive)
and `generated_sources_vendored.py` (pinned files, OCI blobs, vendored Cargo
trees, git archives). Put a new generator in the sibling that fits, register it
in `generated_sources.py`. In tests, patch `_fetch` and module-level pins (such
as `GSTREAMER_PLUGINS_RS_REMOTE` or `GSTREAMER_PLUGINS_RS_COMMITS`) on the
module that reads them, not on the `generated_sources` re-export, which the
generators never consult.

The recipe-set agreement gate compares the package names in `packages/`,
`.packit.yaml`, and `config/upstream-sources.json`; no document quotes
inventory counts, so an import does not edit prose. The import
pull request also carries `reports/import-source-bootstrap.json` as a
diagnostic report; the agreement gate does not compare that report. Dispatch
`.github/workflows/import-rawhide-package.yml` with the package name (the
workflow runs on `ubuntu-26.04` and opens `import/rawhide-<name>`). Source
bootstrap runs in the pinned `quay.io/packit/packit` image with an isolated
`--output` and `--report`, without `--merge`. Its accepted candidate, report,
and recipe are uploaded as the `import-proposal` artifact. A fresh job uses
`tools/import_proposal.py` to validate that data and insert the candidate into
the source lock at its name-ordered position, then regenerates Packit and runs
the gates before opening the pull request.

`config/upstream-sources.json` keeps `packages` sorted by `name` in
case-sensitive code-point order (`ModemManager` before `acl`), so concurrent
imports insert at different places instead of all conflicting on the file's
last entry. `tools/validate.py` fails on an unsorted lock. Add a hand-written
entry at its sorted position; when a rebase conflicts in the lock, keep every
entry from both sides and run `just sort-source-locks`, which reorders whole
entries and never edits one. See
[`supply-chain-provenance.md`](skills/supply-chain-provenance.md#the-source-lock-is-kept-in-name-order).

The lock step fails the workflow, and no pull request opens, when bootstrap
rejects the recipe — for example a `Source0` hosted on Fedora
infrastructure, a `Source0` that is not a direct HTTP(S) URL, or upstream
bytes that differ from the pin in `packages/<name>/sources`. The failed lock
step stops before artifact upload. To investigate, rerun bootstrap in the
pinned image with `--package <name> --output <candidate-path> --report
<report-path>` and read that report. Keep the report under the gitignored
`work/` directory: `reports/import-source-bootstrap.json` is tracked and
written by the import workflow, so a local diagnostic must not replace it. A
rejected explicit selection returns nonzero and leaves the source lock
untouched; read the report before continuing. The report and the source lock
must name different files, including when using symlinks or hard links. For an
accepted manual import, use `--merge` to retain the other packages in the
source lock: a successful run without it replaces the catalog with only the
selected package. For rejected recipes, lock the upstream release by hand with
Fedora in `fallback_urls` (or as a `generate` entry, above), then run
`just regenerate-inventory` to refresh the derived inventory. When importing
by hand on a workstation without `rpmspec`, lock the source in the pinned
`quay.io/packit/packit` image as the workflow does. See
[`repeated-mistakes.md` section 23](skills/repeated-mistakes.md#23-an-import-pull-request-is-a-recipe-not-a-package).

If the imported name (or any `%package` subpackage the recipe builds) is in
the factory build backlog (`config/factory-build-backlog.toml`), the same
branch must also move it from its `[areas.<area>]` list to `[resolved]`. That
catalog edit is the whole backlog change: no report or total is committed. The
`factory-build-backlog` gate in `just check` and CI holds the catalog to the
pinned audit digest and the recipe inventory, and its printed summary lists a
name left behind as `already_recipe`. See
[`factory-build-backlog/closing-a-backlog-gap.md`](skills/factory-build-backlog/closing-a-backlog-gap.md#closing-a-backlog-gap).

For manual imports, removals, and PR recovery, first combine current `main`
and the PR's recipe, source-lock, and backlog catalog changes, retaining
independent records and existing publication evidence. Then run:

```sh
just regenerate-inventory
```

This rewrites `.packit.yaml` from the combined inventory. Never resolve a
generated conflict by choosing either branch's copy: regenerate from the
combined source inventory even if the file merged without conflicts.
Repeating the command with unchanged inputs produces the same file. The
individual generator commands remain available; `just check` only checks for
drift and does not repair it. Inventory sizes and backlog totals are derived,
never committed: `python3 tools/validate.py` and `just factory-build-backlog`
print them, and CI's *Factory build backlog* job publishes them in its job
summary and a `factory-build-backlog` artifact.

Build order is solved from the recipe's BuildRequires: a package builds after
every factory package it BuildRequires, and a merge that changes it rebuilds it
plus everything that BuildRequires it. You do not assign a `stage`. The one
exception is a BuildRequires cycle that has to be broken on purpose, like
`malcontent-bootstrap` -> `flatpak` -> `malcontent`: give the members distinct
stages and the lower one builds first. The `prepare` job's summary shows the
solved wave and the reason for every package it selects.

Do not hand-edit `.hummingbird-upstream.json`. Re-import instead; it is
provenance, and editing it makes the recipe claim an origin it does not have.

Pull requests validate configuration. They cannot publish packages,
attestations, or image tags.

### Mutter private-API package boundaries

For an add-on that links to Mutter's private Clutter, Cogl, or libmutter APIs,
keep all three pkg-config dependencies on one Mutter API major and bound the
version interval (for example `>= 51.0, < 52.0`). A generic `libmutter`
requirement can silently select a different ABI, while versioned pkg-config
modules make a Mutter ABI transition fail at configure time. Read the pinned
`.pc` metadata for the GIR and private-library directories instead of
hard-coding their locations. RPM's generated SONAME dependencies may already
express the runtime library requirement, so inspect the built RPM before
adding a broader package-name `Requires:`. Static extension compatibility
checks do not establish that a native library builds or loads against the
pinned Hummingbird root; verify that with the factory build.

### Packages Fedora retired

A retired package's rawhide branch ends in a commit that deletes the recipe
and adds `dead.package`, which states the reason. Resurrect the commit just
before it, which is still on rawhide:

```sh
dead=$(git -C <dist-git clone> log -1 --format=%H rawhide -- dead.package)
python3 tools/import_rawhide.py <name> --ref "$(git -C <dist-git clone> rev-parse "$dead^")"
```

The provenance then records a real rawhide commit and tree, and the Fedora
lookaside still serves that commit's `sources`, so it can be a fallback URL.
Read `dead.package` before you import. "Orphaned" (python-blessings) only
means nobody maintained it. A security retirement is different:
NetworkManager-vpnc was retired for an unfixed root escalation and stays
`[wontfix]` (#1045). Nightly re-imports never touch a retired recipe, because
Koji builds nothing new for it.

## Updating a carried package from Rawhide

You usually do not. `detect-rawhide-updates.yml` re-imports, once a day on
`bump/rawhide-imports`, every carried recipe whose Koji Rawhide build moved
and that `tools/rawhide_reimport.py` classifies safe: unmodified here, same
`sources`, `Name:`, `Epoch:`, `Version:` and `Release:`, no new
`BuildRequires`. Everything else it lists in
the pull request body for a human. A recipe with Utah-local edits stays out
of that pull request for good, so update it by hand on its own branch. See
[`skills/rawhide-recipe-reimports.md`](skills/rawhide-recipe-reimports.md).

## Removing a package

Dropping a recipe out of the rebuild set (for example `gcc`, removed because
Hummingbird ships the identical `gcc-16.2.1` and the factory scope is to build
what Hummingbird does not -- projectbluefin/utah-packages#69) means editing the
source inputs and regenerating their derived inventory, or the next
`just check` fails:

- `config/upstream-sources.json` -- delete the package's entry (the recipe with
  no entry is not eligible to build).
- `packages/<name>/` -- delete the whole directory (recipe, patches, sources).
- Any generator special-casing in `tools/generated_sources.py`.
- `config/hummingbird-provided-sources.json` -- when Hummingbird now ships the
  package, add its source name, so publication prunes the factory's old RPMs.

- `config/konflux-cohort.txt` -- delete the name and run
  `python3 tools/gen_tekton.py`.

If the package is a library whose soname changes with the move, edit every
consumer in the same pull request. Removing a recipe selects none of them for a
rebuild, and the published factory repository (priority 5) outranks Hummingbird
(priority 10) and still carries the old library until this change's own
publication prunes it. So a consumer rebuilt without a version floor links the
library that is about to disappear. Give each consumer a floor only
Hummingbird's build meets (`BuildRequires: protobuf-devel >= 6.37`, #1136) and
bump its `Release:`. Find the consumers with the check in
[`skills/repo-inspection.md`](skills/repo-inspection.md).

Then run `just regenerate-inventory` to remove the Packit block from the
remaining inventory. No test or document pins the recipe count, so nothing
else needs hand-editing. If the package (or a subpackage its recipe builds) is
a factory build backlog name, its auditor state changes too; that is computed
live by `just factory-build-backlog`, not stored.

The image manifest (`config/bluefin-packages.toml`) is intentionally left
alone: the image still wants the package, it just resolves from Hummingbird
now. Re-add by reversing `Import Rawhide package` and removing the name from
`config/hummingbird-provided-sources.json`.

Publication also prunes binaries from these Hummingbird-owned sources out of
the previous factory repository before regenerating metadata. Merely stopping
their builds is insufficient: the OCI repository is seeded from its prior
digest, so an explicit prune is what prevents removed RPMs from surviving
forever. The rebuild plan only requests a cleanup publication while such an
overlap is actually present, making the operation retryable and idempotent.

Before removing a package as unneeded, prove nothing in the consumer
transaction reaches it at runtime: `publish` installs every name in
`config/bluefin-packages.toml` from this repository plus Hummingbird, so run
`dnf repoquery --whatrequires` on each of its binary packages and check the
result against that contract, transitively. #244 dropped python-pydantic after
checking only BuildRequires and Utah's own manifests; `input-remapper`, which
is in the contract, requires it at runtime, and the next publish failed on
`nothing provides python3.14dist(pydantic)`.

Leaving one of these behind is what makes `main` red: the other three sources
end up at different set sizes, which surfaces later as an unrelated failing
integer assertion instead of as "you forgot `config/upstream-sources.json`".
`tests/test_recipe_set_agreement.py` catches that by asserting
`packages/`, `config/upstream-sources.json`, and `.packit.yaml` describe the
same set of names and reporting the difference by name, so an incomplete
removal fails legibly.

## Before you commit

```sh
just check   # all CI gates: contract, validate, quoting, runtime contract, factory-build-backlog, tests
just test    # pytest
pre-commit run --all-files
```

CI runs the same three, so a green local run is the gate rather than a second
opinion. `just check` also fails on the factory anti-patterns: a committed
changelog or session-notes file, a skill missing from
[`SKILL.md`](SKILL.md), a skill without front-matter, and any broken
relative link in the documentation.

`pre-commit install` refuses to write the git hook when `core.hooksPath` is set
globally, which it is on machines using shared git guardrails. Do not unset it;
run `pre-commit run --all-files` by hand instead. CI enforces the same hooks
either way.

## Factory contract

This repository is onboarded to the Project Bluefin factory model.
[`AGENTS.md`](../AGENTS.md) is authoritative for it and for anything else about
working here; `projectbluefin/common` is a pinned shared sidecar, recorded in
[`config/factory-contract.json`](../config/factory-contract.json), and never
overrides local authority.

Two rules bind humans as much as agents:

- Every change that teaches something ships the learning in the same pull
  request. See [`skills/skill-improvement.md`](skills/skill-improvement.md).
- No changelog files, no session notes, and no "append here" documents.
  Learning goes into a named skill file.

Pull request titles follow Conventional Commits (`feat:`, `fix:`, `docs:`,
`ci:`, `refactor:`), one logical change each.

## Execution environment

Run package builds in GitHub Actions on GitHub-hosted `ubuntu-26.04` runners
using the hermetic Mock lane, the default since #264, with the digest-pinned
`ghcr.io/projectbluefin/utah-buildroot` image. The pin is recorded in
`config/buildroot-image` and refreshed by `refresh-buildroot.yml`.

The digest-pinned `quay.io/packit/packit` container is for SRPM
generation/import only, through `packit-srpm-chunk.yml` and
`import-rawhide-package.yml`, not binary package builds. Run generated-source
reproduction, reproducibility probes, and other environment-sensitive
validation in the corresponding pinned workflow environment.

Each container owns its toolchain. Do not install toolchain packages into it
at runtime, replace the digest with a mutable tag, or substitute a generic
distro image. Mock resolving and installing locked BuildRequires into an
isolated build root is part of the hermetic lane, not a toolchain override.
If a required capability is missing, change the pinned digest deliberately
rather than patching the container from a workflow step.

This factory is GitHub Actions' replacement for Copr. Copr,
Packit-as-a-Service, Koji, Bodhi, Testing Farm, Kubernetes, Argo, a local Zot
mirror, lab nodes, and self-hosted runners are not dependencies. See
[`architecture.md`](architecture.md).
