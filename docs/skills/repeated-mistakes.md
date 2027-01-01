---
name: repeated-mistakes
description: >-
  Mistakes this repository's history has already made at least twice, with
  the commits that made and unmade them. Load before changing the rebuild
  workflow, a stage assignment, a container pin, a spec's bconds, or before
  dropping a recipe, so the next fix does not repeat one of these.
metadata:
  type: reference
---

# Mistakes the history already made

`git log` on `main` is a record of fixes that undid earlier fixes. This file
lists the patterns that recurred, names the commits so the reasoning can be
read in full with `git show`, and states the rule each one settled. It is a
reference, not a changelog: add a pattern only when it has repeated, and keep
the rule, the evidence, and nothing else.

Read [`AGENTS.md`](../../AGENTS.md) first, then this file when the task
touches one of the areas below.

## 1. A recipe is not dead because nothing here consumes it today

**What happened.** `56b2973` dropped spirv-tools on the argument that nothing
in the runtime contract asked for it and mesa resolved it from the build
root. The first full publish run then failed the Hummingbird-only consumer
transaction on `nothing provides libSPIRV-Tools.so` for mesa-dri-drivers:
Hummingbird does not ship spirv-tools, so the runtime RPM had linked the
factory's own build and the factory had stopped producing it. `bf72d53`
restored it. The same shape closed `gcc` (`4bb0711`) and Firefox
(`20eae7a`) correctly, because Hummingbird ships gcc and Utah takes Firefox
as a Flatpak; the difference is whether the removed provider exists outside
the factory.

**Rule.** Before dropping a recipe, prove the provider exists in Hummingbird
(`repodata/primary.xml`, not a name search) or that no published binary
requires anything it provides. "Not in the contract" is about source names;
sonames are what the publish gate checks. `tools/rebuild_plan.py` now marks a
published build stale when its Requires are unsatisfied by factory plus
Hummingbird, which is the same check done early.

## 2. Two halves of one project cannot be pinned separately

**What happened.** spirv-tools built green on 2026-09-13 and failed a week
later with no change to the recipe, because `spirv-headers` comes from
outside the factory and moved. `3d2da97` switched off `-Werror`; the build
then died one layer down on a generated table naming an enum the pinned
spirv-tools did not know (`56b2973`). Relaxing the warning was treating a
version skew as a compiler setting.

**Rule.** When a package and its headers or grammar are released together
upstream, either build both here at matching versions or track the version
Fedora pairs them with. `bf72d53` moved spirv-tools to the release Rawhide
builds against Fedora 44's headers. A `-Werror` toggle is never the fix for a
missing symbol.

## 3. Same-stage siblings do not exist for each other

**What happened.** Four soname breaks in the first complete consumer
transaction were one mistake made four times (`33109b1`): gvfs and libnfs,
mozc and abseil-cpp, ntfs-3g and hwinfo, gnome-shell and
evolution-data-server were each in the same stage as their provider, so each
consumer linked whatever Hummingbird offered while the factory's newer build
won at install time and did not carry that soname. Before that, `8e8183f` and
`0bf1ee8` had to stop a stage from downloading its own siblings' artifacts,
because the ordering-dependent buildroot made the failing set move between
runs of one commit. libheif linked Fedora openjph 0.25 for the same reason
(`6940ae0`, `4d05fe0`).

The rule then regressed without anyone deciding it should. `build-stage.yml`
downloaded earlier stages with `pattern: ${{ steps.prior.outputs.pattern }}`
while no step had that id, so the pattern was empty and download-artifact
fetched every artifact the run had produced so far -- same-stage siblings that
happened to finish first included. The `prior` step now names
`rpm-s{0,...,N-1}-*` explicitly.

**Rule.** A consumer of a library this factory rebuilds goes in a strictly
later wave than the provider. Waves are now solved from real BuildRequires by
`tools/build_graph.py`, which puts every consumer after its provider by
construction; a hand-assigned `stage` only orders the members of a
BuildRequires cycle. The hand stages had missed real edges: the solved graph
is twelve waves deep where the config went to ten, and put 194 packages in
the first wave where config put 321. A failure naming a soname the factory used to
provide, or that Hummingbird provides at a different major, is an ordering
question before it is a recipe question: check the `build-graph` artifact
for the edge.

## 4. A config change that alters a build has to invalidate the published copy

**What happened.** `33109b1` moved mozc and gnome-shell to later stages, and
the next run skipped both as already built: neither Version nor Release had
changed, so they matched the published listing and came back from the seeded
image as the very builds the move was meant to replace (`67cae1c`). The same
gap let stale libheif, gvfs, mozc and gnome-shell builds sit in the witness
for a week while their specs were already correct (`bf72d53`).

**Rule.** The plan trusts a published build only when nothing that produced it
changed: spec, patches, sources, stage, source URL, checksum, dist_bump
counter, and now the satisfiability of its Requires. Extending what the plan
considers "changed" is the fix; bumping Release by hand to force a rebuild is
not.

This is now structural. Each published image carries
`org.projectbluefin.factory.state`, the input digest (recipe files, inventory
entry, build-root pin and Hummingbird repo) of every build in it
(`tools/factory_state.py`), and `prepare` rebuilds exactly the packages whose
digest moved, plus their direct BuildRequires dependents. A change to
anything that decides how a package is built belongs in that digest.

The first labelled image learned the state of every package it did not
rebuild from the older NEVR comparison, and libgphoto2 slipped through: #269
changed its recipe (dropping lockdev) at the same Release, the run that would
have built it was cancelled, and the label then recorded the new recipe as
published. Utah found `liblockdev.so.1` still required. Bump Release when a
recipe change changes the binaries; the label catches everything after it.

## 5. A global exclusion fights a local dependency

**What happened.** The ICU 77 versus 78 split was fought across fifteen
commits on `main` (`git log --grep=icu -i`). `012cb6a` removed a blanket libicu-77 exclusion because it broke
Fedora build-only dependencies. `47bf42a` put the exclusion in the publish
gate only. `49b3b56` put it back in every build root, which broke gvfs and
ffmpeg exactly as `012cb6a` had recorded. `57925d9` moved the requirement
into samba itself (`BuildRequires: libicu-devel >= 78`), and `65dec69` then
had to disable samba's Ceph VFS modules because libcephfs dragged ICU 77
back in, which `f8e7154` had already done once before the re-import undid it.

**Rule.** Express a version requirement in the one package that has it. A
build root legitimately carries both majors of a library when Fedora
build-only dependencies link one and the factory ships the other, so an
exclusion wide enough to remove the old major removes those dependencies
too. `GLOBAL_EXCLUDE` is for a stale duplicate of a Hummingbird package,
identified by exact release, never for a library at large.

**The same ICU, from two repositories (#1214).** `507b2bf` stopped building icu
and `publish-repository.yml` drops any carried-forward `libicu-*.bfin`, but the
`icu` recipe stayed in `config/upstream-sources.json`. A run that built it
resolved every libicu consumer's build root to the factory copy in
`/work/prior`; a run that did not resolved it to Hummingbird's higher-release
`libicu-78.3-9.hum1`, because nothing published carries ours. The two roots
hash to different package cache keys, so gtk4 and eight other packages missed
the cache depending only on what else was in the run. `priority` cannot fix
this: it already ranks stages above the factory above Hummingbird, and the
published repository simply has no libicu to rank. **Rule:** a package whose
published copy is removed on purpose must not be built in the run either, or
the build root depends on the run. `tests/test_icu_staging.py` pins it.

## 6. A re-import silently reverts every local decision

**What happened.** samba's Ceph modules came back with the re-imported spec
(`65dec69`). The openjph bcond on libheif was added, retired, and added
again across `6940ae0`, `4d05fe0` and `4d2af41`. gstreamer-bad had
chromaprint declined, then onnx and opencv one run later because the first
had masked them (`718d4e4`); pipewire then hit the identical onnx conflict
(`fa7c3fc`).

**Rule.** After importing or re-importing a recipe, diff the new spec against
the previous one for `%bcond` lines and BuildRequires the factory had
changed, and check whether a sibling recipe already declined the same
feature for the same reason. When a feature is declined, decline every
feature that pulls the same unresolvable dependency in the same commit, not
one per run.

Not every local decision is a bcond. The factory's flatpak drops Fedora's
`flatpak-add-fedora-repos.service` (Source1, its install line, scriptlets and
`%files` entry): it adds Fedora's OCI flatpak remotes on first boot, and
Bluefin/Utah ships Flathub only. A hand re-import of `packages/flatpak` must
diff for that unit and leave it out, along with the `%autorelease -b 2` that
records the drop.

A declined runtime dependency is a local decision too. Utah declined
`adobe-source-code-pro-fonts` and `open-sans-fonts`
(`config/factory-build-backlog.toml`), and wayland's `book` bcond made
`wayland-doc` Require both, so the factory's wayland sets `%bcond book 0`
(issue #612). A re-import restores Fedora's `%{undefined rhel}`; keep it off.
When a font or other runtime package is declined, grep `packages/*/*.spec`
for `Requires:` on it in the same commit.

## 7. Repinning a digest that upstream garbage-collects is not a fix

**What happened.** `quay.io/fedora/fedora:44` and `quay.io/packit/packit`
publish only mutable tags and prune previous digests. `3a6e77a` pinned by
digest to satisfy the policy; the digests died within days and were repinned
by `abf267d`, `15a9dd5` and `3da8724`, each claiming to have settled it. The
third repin died four hours later, mid-run, killing thirty-seven jobs that
had started on a pin that was valid when the run began (`f1f1e4e`). One
commit claimed Renovate would track it; Renovate cannot run faster than the
rot.

**Rule.** The build root is pulled once, in `prepare`, and shared with every
job as an artifact. `config/buildroot-image` records the expected digest and a
mismatch warns. `tests/test_buildroot_sharing.py` fails any workflow that
pulls the build root from a registry per job. Do not add a per-job pull, and
do not "fix" an exit 125 `manifest unknown` on the build root by editing a
digest.

**Why the mirror exists.** Pulling the moving tag kept runs alive but let the
root change under the factory several times a day, and the package cache key
includes the root digest, so late stages never hit: webkitgtk built cold in
two consecutive runs because fedora:44 moved from `2cdfedd` to `94e175d`
between them. The fix is not pulling quay by digest (that is this section's
failure again) but owning the bytes: `refresh-buildroot.yml` copies fedora:44
weekly to `ghcr.io/projectbluefin/utah-buildroot` under a dated tag, which
nothing prunes, and opens a PR moving the pin in `config/buildroot-image`
(`tools/buildroot_pin.py`). A mirror pin is pulled by its digest, fatally,
because that digest cannot rot. Do not add a cleanup policy to that package.

## 8. A gate that has never run has never proved anything

**What happened.** The publish job's Hummingbird-only consumer transaction is
the one check that decides whether Utah can install what this factory ships.
It had never executed: a scratch image with no CMD failed `podman create`
(`33b820a`), the job had no checkout (`cafad84`), and it validated the first
five stages of an eleven-stage repository (`d5d733c`). Each fix exposed the
next, and the first real run found 27 problems. The `%check` evidence
capture likewise uploaded nothing for several runs because the container
wrote as root (`85ddb22`), and RPM artifacts were empty because of a
non-recursive glob while their upload step stayed green (triage skill,
Rule 4).

**Rule.** When a check is added or changed, find one run where it produced a
non-trivial result before trusting a green tick from it. A step that "passes"
on every run including the ones that should have failed is a step that is
not running. Read the artifact size and the upload's file count, not the
step's colour.

## 9. Re-triggering is not a fix

**What happened.** `ad11e3b` and `8a3a20c` are empty commits pushed to
re-run the matrix. Both times the underlying failure was real and returned.
`AGENTS.md` now bans this.

**Rule.** Re-run a job at most once, and only when it died before any test
body ran (exit 125 with a sub-kilobyte log, runner loss, artifact 403 at
finalisation). A failure that reproduces has a cause; find it. Never push an
empty commit, close and reopen a PR, or skip a test to get green.

## 10. Read the whole failure list, then fix the cause once

**What happened.** The stage matrix was pushed forward one failure at a time
for weeks: `10462ce` "clear the last three failures", then more failures
behind them. `60e6a6e` is the first commit written from a complete
eleven-stage traversal and it acted on all five failures at once. `1047aec`
noticed that two cycles had been lost to single-host source outages and gave
76 sources a lookaside fallback in one commit instead of one per outage.
`718d4e4` declined the second and third unresolvable feature in the same
commit as the first once it saw chromaprint had been masking them.

**Rule.** A run that reached the stage you care about is worth more than a
fast fix that supersedes it. When several failures share a shape (same
soname, same host, same exclusion), fix the shape. When one fix exposes the
next in a known chain, read ahead in the log or the dependency graph before
pushing.

## 11. A workaround for one lane has to be applied to both

**What happened.** `2d49b94` stopped uploading debuginfo, and `22acabd`
stopped building it with `debug_package %{nil}`. `7b35dbc` found that on the ten MinGW specs this
orphaned `.debug` files, because `%mingw_debug_package` sets
`__debug_package` itself and only `__debug_install_post %{nil}` stops
`find-debuginfo`. The fix had to land in both the container lane and the mock
lane, and `tests/test_factory_witness.py` asserts both defines appear in
both.

**Rule.** `build-stage.yml` has two build lanes that must agree. A `--define`
or environment fix goes in both, with a test that counts occurrences, or the
next run finds the lane you forgot.

Network retries agree the same way. `with_backoff` in `tools/dnf_backoff.sh`
escalates its waits 5, 15, 45 seconds because librepo's own four retries land
inside one bad minute; `online()` in `tools/hermetic_build.sh` now takes four
attempts and escalates on the same schedule (#1208). It came from #288 with a
fixed 15-second pause and three tries, which waited 30 seconds in total; five
and fifteen wait only 20. Keep four tries so the last one still lands after the
long pause. `online()` keeps its own cleanup between attempts, because a
half-fetched root must not count as a whole one. `HERMETIC_NET_RETRY_BASE`
changes the first delay only.

## 12. Two tools reading one field have to agree on its empty value

**What happened.** `3b8d574` made `dist_bump.spec_release` return `""` for a
macro-only Release. `tools/rebuild_plan.py` read the same function and
treated `None` as "no comparable release", so a merge of the two branches
failed a test neither had failed alone (`c6a4b77`, carried as #138 because
the original PR was on a fork). `13c7410`'s zstandard pin had to be
re-applied by hand onto a rewritten prepare job for the same reason
(`bc1ce6a`).

**Rule.** A long-lived branch that touches `tools/` or the workflows has to
be merged with `main` and tested after the merge, not before it. A change
that alters what a shared helper returns names every caller in the commit.

## 13. Reporting a fix without a green job

**What happened.** `65dec69` opens with "I reported that 57925d9 made samba
link ICU 78. That was wrong: samba did not build at all." The failure one
stage later was read as progress on the ICU work when it was fallout from a
build the previous commit had broken. `56b2973` claimed spirv-tools could not
be fixed and was out of scope; both halves were wrong.

**Rule.** A fix is reported with the job that proves it, by run and stage.
When a later stage fails after a change, first check whether the package the
change touched actually built. The triage skill's verification checklist
applies to every claim, including claims about your own previous commit.

## 14. A serialized publish must validate its seed after it acquires the lock

**What happened.** The `publish` job serialized writes to the consumer tag, but
its seed came from the image `prepare` resolved before the build ran. Two
independent reviews of #133 caught the same lost-update window: a concurrent
`main` run could publish a newer image first, then an older run could acquire
the publish lock and replace it with artifacts built from the older witness.
Re-resolving the tag alone would make the seed newer while still allowing those
older artifacts to overwrite it.

**Rule.** A serialized writer must compare the current tag's digest with the
prepare-time witness inside the critical section. If they differ, refuse to
publish and rerun the newer commit. The lock protects the check and the copy
together; it does not make a stale build current.

The one image that may differ from the witness is one published by an
earlier attempt of the same run (`org.projectbluefin.factory.run`). Once
publication became incremental, a run with failures still publishes, and a
"re-run failed jobs" -- which keeps the first attempt's prepare outputs --
otherwise always refused over its own first attempt.

## 15. A failed package must not discard successful build work

**What happened.** The published repository was the only witness and the only
reuse mechanism. When any late package or final gate failed, the repository
correctly stayed unchanged, but the next run recompiled every package absent
from that old witness. WebKitGTK alone compiled repeatedly for hours with
unchanged inputs. A cache-key helper was then merged without workflow wiring,
which documented the intended identity but preserved no work in practice.

**Rule.** Publish a successful package to its content-keyed cache immediately,
then restore it into the ordinary stage artifact on a later exact-key hit. The
cache never replaces rebuild selection or final repository gates, and stale or
directly changed packages never reuse it. Read
[`package-build-cache.md`](package-build-cache.md) before changing this path.

The cache kept the work but not the result: the repository still moved only
when every selected package built, and one flaky test (fish) held back all of
them -- 3 of 117 full runs published in four weeks. Publication is now
incremental (`tools/publish_gate.py`): each package this run built replaces
its own previous build, a failed one keeps its previous build and is named in
the tracking issue, and only the Hummingbird-only consumer transaction over
the whole candidate can stop the tag. Do not reintroduce a wave result into
the publish job's `if:`; `assert_gate_enforced` rejects it.

## 16. An observability tool that parses one line of external output crashes the whole run

**What happened.** `tools/scan_rawhide_state.py`'s `query()` unpacked the first
non-empty repoquery line into four tab-separated fields:
`name, evr, arch, sourcerpm = lines[0].split("\t", 3)`. dnf5 writes warnings and
progress to stdout under some conditions, and a package whose query returns
something unexpected does the same, so a single line that was not in that exact
shape raised `ValueError: not enough values to unpack` and took down the scan of
all ~300 packages on a scheduled run (issue #172, red nightly since at least
09-19). The existing unit tests only fed well-formed output, so the crash only
ever surfaced on the live workflow.

**Rule.** A scan or report tool that consumes the stdout of an external command
(dnf repoquery, rpm, a parser) must skip any line that is not the expected shape
and pick the first line that is, logging the discarded line to stderr rather
than crashing. Treat external command output as untrusted: one malformed line
must never lose the whole report, and the discarded line must be visible so a
systematically malformed query is noticed. When the skipped-line guard restates
a validation that another function already performs, validate with *that*
function's grammar (here `rawhide_sources.SRPM_NAME`), not a weaker stand-in
like a `.src.rpm` suffix check: a weaker guard lets garbage into state and moves
the crash downstream instead of removing it. A record that parses cleanly but is
then dropped by a *selection* rule (here the x86_64/noarch arch preference) must
be logged too — a silent drop is the same invisibility as a silent parse
failure. Cover the mixed-good/bad case in a
unit test that mocks the command — tests that only feed clean output let this
class of bug reach a scheduled run.

The lesson is not "dnf writes warnings to stdout". It is that #99 assumed dnf4
`--qf` semantics on dnf5: dnf5 expands only `\n`, not `\t`, in the query format,
so a `\t` is copied through as two characters and the per-arch records glue into
one line, making `query()` return `None` for every package and turning the red
nightly into a green nightly that reports nothing. The fix emits real tabs and a
trailing newline and prefers the x86_64/noarch record over `lines[0]` (i686
sorts first). Pin the real tab in a test so a return to a dnf4-style escape
cannot happen unseen.

## 17. CUPS 2.x and cups-filters 2.x package split

**What happened.** Historically, `cups-filters` contained all filters, PPD
helpers, braille printing, and `cups-browsed`. In upstream 2.x, this was
split across separate source repositories: `libcupsfilters`, `libppd`,
`cups-filters`, `cups-browsed`, and `braille-printer-app`. Fedora Rawhide
dist-git packages each independently. Attempting to build `cups-filters`
or `cups-browsed` without importing `libcupsfilters` and `libppd` fails build
dependency resolution (`pkgconfig(libcupsfilters)` and `pkgconfig(libppd)`).
Furthermore, `cups-filters` only weakly recommends `braille-printer-app`, which
carries heavy dependencies (`liblouis`, `ImageMagick`, etc.) not in the
Hummingbird base.

The first import then built against Fedora 44's `ghostscript` and `libexif`,
which the publish gate's Hummingbird-only transaction cannot see: `libppd`
Requires `ghostscript >= 10.0.0`, and `libcupsfilters` links `libexif.so.12`.

**Rule.** When importing cups-filters 2.x or cups-browsed into the factory,
import `ghostscript` (stage 1) and `libexif` (stage 0) as well, then
`libcupsfilters` (stage 2, BuildRequires both), `libppd` (stage 3, depends on
libcupsfilters and ghostscript), and `cups-filters` / `cups-browsed` (stage 4,
depending on both libraries). The factory's ghostscript uses its bundled
jbig2dec, ijs and `Resource/` fonts and CMaps and builds without libpaper, gtk,
X11 and dvipdf, because their runtime providers are in neither Hummingbird nor
the factory; the spec's bconds say why each one is off. Do not pull
`braille-printer-app` into the core printing closure unless Braille printing
is explicitly required.

A runtime library whose Fedora source no upstream serves cannot be imported:
`lockdev` is a 2011 alioth snapshot pinned by MD5, so `libgphoto2` builds with
`--disable-lockdev --disable-ttylock` instead. This is the same call ffmpeg
made for libqrencode and openal in #249.

## 18. Broad credential or tool exposure across build matrix jobs

**What happened.** `setup-sccache` ran unconditionally for every matrix package
in `build-stage.yml`, writing `ACTIONS_RUNTIME_TOKEN` and cache credentials into
`$GITHUB_WORKSPACE/work/tools/sccache.env`. Because `/work` is mounted into every
package's build container, untrusted upstream build code (`%build` / `%check`)
across all packages had access to the live Actions runtime token and cache service,
even though `mozjs140` was the sole consumer of sccache.

**Rule.** Gate any workflow tool setup that exposes credentials or sensitive
tokens to the specific matrix package that requires it
(`if: matrix.package == 'mozjs140'`). Never mount live Actions credentials or
compiler cache credentials into build environments for packages that do not
consume them.

## 19. A trusted seed must be verified, not just fresh

**What happened.** Entry 14 made the publish job's seed step compare the
resolved digest against the prepare-time witness, which stops an *older* run
from overwriting a newer one. It does nothing about a *bad* image being
current: the step still pulled `ghcr.io/<owner>/utah-packages:latest` (or the
branch tag) and copied every RPM out of it with no check that the image was
ever signed by this workflow. Anyone able to push to the GHCR package once --
a leaked token, a compromised workflow holding `packages: write`, or a
registry-side compromise -- could plant RPMs in the tag and have every
subsequent run copy them forward, sign `repomd.xml` over them, and publish a
new signed image containing them: freshness was being confused for trust.

**Rule.** Before creating a container or copying anything out of a seed
image, `cosign verify` the digest actually pulled -- never the mutable tag,
which can move again after the check -- against this same workflow's own
keyless OIDC identity. `latest` is only ever published from `refs/heads/main`;
a branch tag is only ever published by this workflow running on that branch.
(Since publication moved into the reusable `publish-repository.yml`, which
signs as itself, the check admits exactly two workflow files -- that one and
`rebuild-rpms.yml`, which signed every earlier image -- by an anchored
pattern, still at the one ref that matched.)
Pin `--certificate-identity` to whichever ref actually matched, not a regex
wide enough to accept either -- a regex scoped to `main` alone breaks every
branch-tag seed, since those are signed under their own ref. `cosign verify`
reads `$DOCKER_CONFIG/config.json`, not podman's own auth file, so a
`podman login` without a matching `--authfile` is invisible to it (the
"Publish the repository" step hit the same split; see its comment on
`DOCKER_CONFIG`).

The seed is not the only consumer. The same image is extracted by
`.github/actions/load-factory-repo` in `prepare` and in every `build-stage`
job, where its RPMs are installed into each build root with `gpgcheck=0`
inside a privileged container holding a `packages: write` token -- so a
planted RPM's scriptlets ran as root in CI long before the seed check could
refuse the image at publish time. The action therefore runs the same
`cosign verify` (same two signer files, same OIDC issuer) on the digest it
pulled before `docker create`. Its `signer_ref` input pins the ref the way
the seed check does, and every caller passes it (#540): prepare's
`factory_image` step records which candidate tag matched and derives the
signer exactly as the seed check derives `current_ref` -- `latest` gives
`refs/heads/main` (also on a `bump/*` run of the bump gate, which reads
`latest`), anything else (the run's branch tag, or a tag or digest named by
`factory_tag`, such as the canary's pass1 digest under `refs/pull/N/merge`)
gives the run's own `github.ref`. It leaves prepare as the `factory_signer_ref`
output, which preflight's loader and every `build-stage.yml` wave forward.
Derive the signer from the tag that resolved, never from the run's ref
alone: a branch run that fell back to `latest` holds an image signed on
`main`, not on the branch. The action's own empty default (`refs/heads/main`
on `main`, any ref of this repository elsewhere) is only a backstop for a
caller added without it. `tests/test_factory_witness.py` holds the order, the
identity, every call site, and runs the derivation for each tag shape.

**Again, in the package cache (#1694).** `build-stage.yml` restored cached RPMs
from GHCR without checking who pushed them. Entries are now signed, and
restored only after verification (`tools/package_cache.sh`).
`tests/test_package_cache_trust.py` fails when a workflow step, action or
`tools/*.sh` script runs `podman cp` or `docker cp` before verifying.

## 20. Bypassing the source-lock contract with direct JSON parsing

**What happened.** `prepare` originally ran an inline heredoc that parsed
`config/upstream-sources.json` directly (`#101`). When the rebuild plan logic
was extracted into `tools/rebuild_matrix.py`, `main()` continued parsing
`config/upstream-sources.json` via `json.loads` instead of using
`tools.package_inventory.source_locks`. Consequently, validation against
duplicate lock entries and out-of-range stage assignments was bypassed at matrix
planning time.

**Rule.** Every factory tool and workflow step must consume
`tools.package_inventory.source_locks` or `inventory` rather than parsing
`config/upstream-sources.json` directly from the working tree. (Historical reads
across git ranges, such as `git show ${base_sha}:...`, remain raw JSON, and so do
the tools that rewrite the document itself.) The lock file is parsed and
validated in exactly one place.

**It recurred.** After this rule was written, three more read-only tools grew
their own `{entry["name"]: entry ...}` reader — `rawhide_reimport.load_locks`,
`audit_gnome_build_meta._load_factory_sources` and `package_index.inventory` —
each letting the last duplicate win. They now call `source_locks` /
`load_source_locks`, and `tests/test_source_lock_readers.py` feeds each one a
duplicated lock and expects the shared refusal. A new read-only consumer adds a
case there.

## 21. `continue-on-error` on a matrix job leaves a red check run on the Checks API

**What happened.** The canary ran `pass4` with `inject_failure: '["vulkan-loader"]'`,
and `build-stage.yml` implemented that with `continue-on-error: true` on the
`build` matrix job, exiting 1 on purpose in the job step. While `continue-on-error`
kept the overall workflow run green, GitHub Actions still reported
`conclusion: failure` to the Checks API for that matrix job against the commit
head. Every PR touching the pipeline paths had its Checks API status marked
`UNSTABLE` by this permanent red check
(`pass4 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)`), preventing
automated merge gates from passing (issue #285).

**Rule.** Do not use `continue-on-error` with an intentional job failure to
simulate a failed package. The proof that a failed package preserves its previous
published build and is reported depends on missing build artifacts
(`publish_gate.py report`), not a failed job conclusion. Drop the injected
package from the matrix before the build job runs (via a planning step) so no
artifact is produced and no red check run is recorded against the commit.

## 22. The tracking issue speaks only when the run reached a verdict

**What happened.** The `report` job names every selected package with no
`rpm-s<stage>-<package>` artifact as failed and files or refreshes the
`Factory: packages failing on main` issue. Twice it spoke for a run that had
decided nothing. A canary dispatched on `main` reused the production issue
(`b858eee`, `#261`) until the artifact prefix told them apart. Then a run
cancelled by hand one minute into `rebuild0` (`#267`) reported all 215
selected packages as failed and the publish job as `cancelled`: the job ran
on `always()`, no wave had uploaded anything, and the report read that
silence as a verdict.

**Rule.** The report is a statement about builds that finished. Its `if:` is
`!cancelled()`, the same shape as `publish`: a failed wave or a failed
publish gate still reports, a cancelled run reports nothing, and a pass that
is not production (canary prefix, `publish_tag`) does not touch the issue.
`tools/publish_gate.assert_gate_enforced` rejects `always()` on the report
job. Before extending the report or the issue step, ask what the run proved;
"no artifact" is proof of failure only when the wave was allowed to finish.

## 23. An import pull request is a recipe, not a package

**What happened.** `d088a14` (#312) merged the bot's *Import Rawhide
package* pull request for plymouth as-is. The workflow only runs
`tools/import_rawhide.py`, which copies the dist-git recipe; it does not
write the source lock, the Packit block, or the recipe counts. `main` went
red in `validate` ("packages missing source locks: plymouth", "packages
missing Packit config: plymouth") and in eleven count tests (`401 != 402`),
failing Canary, Unit tests and Package factory configuration on every open
pull request.

**Also.** `7231f42` moved the source-lock step into the packit container
with `--cap-drop=ALL`. That drops `CAP_DAC_OVERRIDE` too, so the container's
root could not write the runner-owned `/output` directory, and every import
failed with "Permission denied: /output/candidate.json" until the container
ran as the runner user (`--user "$(id -u):$(id -g)"`), which also keeps the
untrusted spec expansion off uid 0. A hardening change to a
dispatch-only workflow needs one real dispatch before it merges: nothing
else exercises it, and this one sat broken for nine days.

**Also.** The first `main` build of the screen-reader stack (#466) failed
liblouis and brltty the same way: a documentation BuildRequires
(`texlive-xetex`, `linuxdoc-tools`) drags TeX Live, whose xetex requires
Fedora's `libicuuc.so.77`, and the root excludes ICU 77 by default. The two
fixes differ by whether the package itself links ICU. liblouis does not, so
it opts in with `"buildroot_icu77": true`, as libvdpau does. brltty links
ICU, so admitting ICU 77 would ship a brltty the consumer set rejects; it
drops `linuxdoc-tools` instead (configure then skips the manuals). Before
reaching for `buildroot_icu77`, check the package's own `libicu-devel`.

**Rule.** Before merging an import, finish it on the import branch:

- Lock the source with `tools/bootstrap_upstream_sources.py --package <name>
  --merge`. It needs `rpmspec`; run it inside the pinned
  `quay.io/packit/packit` image (digest in `packit-srpm-chunk.yml`) when the
  host has none. Add the Fedora lookaside as `fallback_urls`, never as `url`.
  An explicit rejection must leave the existing lock byte-for-byte unchanged
  (or absent) while writing its diagnostic report and returning nonzero.
  The report and source lock must be distinct files; reject path aliases
  before processing a recipe so the report cannot overwrite the lock.
  Check that path with and without `--merge`: omitting the flag used to empty
  the catalog before reporting the rejection (#520). A successful command
  without `--merge` still replaces the catalog, so keep the flag for imports.
- Regenerate `.packit.yaml` and the source-lock order with `just
  regenerate-inventory`.
- Do not add inventory counts to documentation or tests: every import would
  have to edit them, and concurrent imports conflicted on them.
  `tests/test_recipe_set_agreement.py` and `tools/validate.py` read the
  inventory directly.
- `just check` green on the import branch, not after merge.

Several imports for one feature (the #447 screen-reader stack: orca,
speech-dispatcher, espeak-ng, brltty, liblouis and their libraries) land as
one branch that merges each `import/rawhide-<name>` in turn. Every bot branch
inserts at its name's sorted position in `config/upstream-sources.json`, so
merges conflict there only when two names are neighbours: resolve it as the
union of both sides' `packages` (an entry present on both sides must be
identical), then run `just sort-source-locks`, keeping `json.dumps(..., indent=2)`
formatting. Do not hand-resolve `.packit.yaml` or other generated files;
after the last merge rerun `just regenerate-inventory`, because each bot
branch generated them from itself alone and git can merge those edits
silently into stale output. Then move every imported name
and subpackage from the backlog in the same branch. Run the full test suite
on the combined branch, not only per import: an edge between two of the
imports appears only once both recipes exist. orca BuildRequires brltty's
`brlapi-devel`, and brltty BuildRequires `libicu-devel`, so
`tests/test_icu_staging.py` (which still reads hand `stage` values, unlike
`build_graph.py`) failed until orca got `"stage": 1`, as ptyxis and vte291
did in #413.

A Fedora `sources` file that pins by MD5 (`<md5>  file`, libao) fails both
the bot's lock step and `tools/validate.py` (`check_sources_digests`). Import
it by hand: download the upstream release, confirm its MD5 equals Fedora's
pin (the same bytes), repin `sources` to `SHA512 (file) = <hex>`, and lock
the upstream URL with Fedora in `fallback_urls`. Old lookaside uploads exist
only under the `/md5/<md5>/` path (the `/sha512/` path 404s), so the fallback
uses that form; verify it serves the same bytes.

Two more ways the bot import fails, both seen on 2026-10-22:

- **Plain-http `Source0`** (powertop, brltty before it). The lock step
  accepts it and copies the URL verbatim, then the propose job's
  `tools/validate.py` rejects the lock ("source lock fetches over plain
  http://"). The bootstrap download already proved the bytes match Fedora's
  `sources`, so lock the same URL as `https://` with the Fedora
  `/sha512/` lookaside in `fallback_urls`, and leave the spec's `Source0`
  alone: the build stages from the lock.
- **"needs explicit mapping: 1"** (fpaste). The workflow does not upload the
  report, so rerun the bootstrap locally to read the `rejected` reason; for
  fpaste the `Source0` URL 404s because pagure.io, its host, was sunset in
  2026. Find where the project went (fpaste: Codeberg) and compare
  bytes. A forge tag archive is not Fedora's tarball: fpaste's lookaside copy
  is a hand-made `fpaste-<v>/` tarball, while Codeberg's archive has the
  `fpaste/` prefix, a pax commit comment and a `.gitignore`. When no upstream
  serves Fedora's bytes, unpack both, and if the trees agree, add a generator
  to `tools/generated_sources.py` (with tests), repin `sources` to the
  generated digest, and lock it as a `generate` entry
  ([`contributing.md`](../contributing.md)). Do not add a Fedora fallback to
  that entry: it would serve different bytes.

Three more import findings from the tuned/powertop runtime-provider wave
(2026-10-24, utah#388):

- **A retired Rawhide recipe is not the provider.** `python-inotify` is a
  `dead.package` ("Obsoleted by python3-pyinotify"); the import succeeds and
  leaves only that file. Read the replacement recipe: `python-pyinotify`
  carries `Provides: python3-inotify`, so import it and close the
  `python3-inotify` backlog name with it.
- **Same tarball, different compression.** kernel.org's
  `python-linux-procfs-0.7.4.tar.xz` differs from Fedora's lookaside copy,
  but the decompressed tars are byte-identical (compare `xz -dc | sha256sum`).
  Lock the upstream xz and repin `sources` to its digest instead of locking
  the lookaside as primary and growing `config/fedora-primary-sources.txt`.
- **Find the missing runtime Requires from repodata, not from the spec.**
  Resolve each published RPM's `rpm:requires` against the provides of the
  factory primary plus Hummingbird primary
  ([`repo-inspection.md`](repo-inspection.md)); a spec's conditionals hide the
  answer. Rich `(x if y)` deps are not missing providers.

The daily re-import of carried recipes (`tools/rawhide_reimport.py`, the
`bump` job in `detect-rawhide-updates.yml`) cannot repeat this: it only
replaces recipes already in every inventory, refuses any move that would
touch the source lock or the spec's NEVR (`sources`, `Version:` or `Release:`
changed), and fails the run if
`.packit.yaml` or `config/upstream-sources.json` differ afterwards. It never
adds a package. Keep it that way; see
[`rawhide-recipe-reimports.md`](rawhide-recipe-reimports.md).

## 24. One package that breaks the transaction must not hold back every package that resolves

**What happened.** Incremental publication (mistake 15) stopped one failed
*build* from holding back the rest, but the Hummingbird-only consumer
transaction still judged the candidate whole. Run 35413902261 lost its
publication after 331 green builds over one libicu soname. Run 44224171778
built libnfs 8.0.0 (`libnfs.so.18`) in wave 0, while the published gvfs-nfs
and qemu-block-nfs needed `libnfs.so.17`. All five of its publications failed
on `nothing provides libnfs.so.17()(64bit) needed by gvfs-nfs`, so 491 source
packages that broke nothing were not published. The plan state moves only on
a publish, so the next run had to build all of them again. Replayed with all
1,732 artifacts, the final publication still fails: gdm 51.0 needs a
`pam_oo7` that nothing provides. dnf reports only the first problem it meets,
so it had never named that one.

**Rule.** A publication holds back what would break it and publishes the rest
(`tools/publish_holdback.py`). The decision is made before assembly, from
repository metadata and not from dnf's error text, which names only the first
problem dnf meets. Only a *regression* against the seed counts, and only
inside what the transaction installs (the contract, plus everything its
Requires reach). There are two kinds: a capability that a published package
needed and a new build dropped, and a Requires of a new build that nothing
provides. A hold spreads, so nothing ships against a held library. Any
other build in the publication that was built against a held build is held
too. It counts as built against when it BuildRequires the held build
directly (the build graph), or when its binaries need what only the held
build provides. Do not follow the graph through other builds: in run
44478890278 that held 215 builds because one consumer of abseil-cpp
(libphonenumber) failed to build. abseil-cpp has 6 direct dependents and
126 through the graph. The held source keeps its
seed build whole, and that is how the old gvfs-nfs goes on resolving against
the old libnfs. The same dnf transaction then gates exactly what will be
pushed. Replayed with the run's own RPMs, dnf resolves both cases. Wave 0
holds libnfs and publishes 415 sources. The whole run holds gdm, and with it
sssd and gnome-initial-setup, which BuildRequire it directly, and publishes
851 sources. Held builds are recorded as `withheld` in the state label
and retried by every run, and they are named in the tracking issue. The final
publication pushes the resolvable subset and then fails the run in its last
step. Do not move that step before the push or the signature.

The alternative was rejected: publish a build only once every in-run
dependant of it has built, decided from the build graph alone. On run
44224171778 it defers 225 of wave 0's 416 sources, 129 of them to the final
publication, whether or not anything's ABI moved. It also does nothing for
the final publication, and that is where gdm broke.

## 25. A superseded Hummingbird build under one package name still counts as provided

**What happened.** Hummingbird keeps superseded releases of a library under
the package's current name, so dnf installs exactly one of them. When the
stale model counts the superseded build's capabilities, a published factory
package linked against the old soname looks satisfiable, is skipped as fresh,
and fails the consumer transaction the model exists to predict. libicu 77.1
beside 78.3 did it once (run 35413902261 lost its publication after 331
green builds); jbigkit-libs 2.1 beside 2.2 did it again (#1463): splix and
c2esp, still linked against libjbig85.so.2.1, failed every Utah factory bump
with "cannot install both jbigkit-libs-2.2 and jbigkit-libs-2.1" while
foo2zjs and ImageMagick-libs had already moved to libjbig.so.2.2.

**Rule.** When Hummingbird migrates a soname under one package name, add the
superseded version to `EXCLUDED_EXTERNAL` in `tools/rebuild_plan.py` so its
capabilities stop counting as provided: the packages still linked against it
then read as stale and rebuild against the current build root, which is the
only cure. The entry is a (binary package name, version prefix) pair matched
against the package's `Name:` and `Version:` -- not the source name, and not
`GLOBAL_EXCLUDE`, which mistake 5 shows is for stale duplicates of a
Hummingbird package by exact release, never for a library at large. Ship a
closure test in `tests/test_rebuild_plan.py` that pins both halves: the
excluded build provides nothing, and a published package linked against it is
stale while one linked against the kept build is not.

## Validate imported metadata without reformatting it

Fedora gating YAML can contain several documents and custom `!Policy` tags.
Use `check-yaml --unsafe` (syntax-only) specifically for `packages/*/gating.yaml`;
retain safe loading for all other YAML. Do not edit imported recipe bytes to
satisfy a single-document or standard-tag assumption. Shell variables populated by Actions `env:` still
need explicit `${VAR:?}` assertions when a similarly named lowercase variable
causes shellcheck's SC2153 heuristic. Keep those checks specific rather than
disabling shellcheck globally. README inventory descriptions should reference
the live inventory tool instead of freezing another recipe-count snapshot.

## Imported specs must not rewrite trusted proposal tools

`rpmspec` expands executable macros. `persist-credentials: false` and a PR
`add-paths` list do not make a writable checkout safe: a spec could replace a
host script which runs later with the write token. The import job therefore
has `contents: read`, mounts only trusted tools and the selected recipe
read-only, and gives the container a disposable JSON output directory. A fresh
proposal job accepts exactly one recipe and source candidate, rejects links,
then renders configuration with its own trusted checkout. No artifact script
runs in the write-permission job. Keep these job and filesystem boundaries
when extending import automation.

## Validate bot heads without giving candidate code a write token

Dispatch on the proposed bot branch, require an open same-repository bot PR
whose current head matches the dispatch SHA, and check out that SHA without
persisted credentials. Candidate tests run with read permissions. A separate
reporter has PR write access but never checks out or executes candidate code;
it repeats the identity and SHA guard before commenting. Allow Fedora package
names containing `+` in both guards. Checking out a different head does not
move a workflow’s check suite; a moved PR must be redispatched on its new head.
Re-review force-pushed heads: a passing check on discarded repair commits
proves nothing about their replacement.

## A workflow check is not automatically a merge requirement

Separate execution coverage from ruleset enforcement when documenting gates.
The bot-only validator reports failures but is not required by the main
ruleset. Check live required contexts with the rules API rather than inferring
protection from a red check or comment. Before requiring a new static gate,
provide the same aggregate context on ordinary PR heads and explicitly
triggered bot heads; then bind that context to GitHub Actions in the ruleset
and verify both failing and passing candidates. Requiring the existing
bot-only job globally strands ordinary PRs. See the operator procedure in
[`architecture.md`](../architecture.md#checks-versus-merge-requirements).

## Only runtime dependencies have to exist in Hummingbird or the factory

The build root is Fedora 44 plus `public-hummingbird`
([`targeting-hummingbird.md`](../targeting-hummingbird.md)), so a recipe's
`BuildRequires` on `bison`, `flex`, `texinfo`, `asciidoc`, `libappstream-glib`
or `sequoia-sqv` resolve from Fedora at build time and need no import. Checking
BuildRequires against the Hummingbird primary metadata alone wrongly marks
those recipes as blocked, and answering by editing the spec (dropping man
pages or signature checks) trades shipped behavior for a problem that does not
exist. Check the *binary* `Requires` of the built RPMs against Hummingbird and
the published factory image instead.

Two import quirks from the dev-tools wave (utah#392):

- Fedora renamed the `tree` source package to `tree-pkg` (`packages/tree/` only
  holds `dead.package`). Import `tree-pkg`; the binary package is still `tree`,
  so the backlog entry is `tree`.
- `lsof`'s Source0 is the Linux-only `-rh` repack (`upstream2downstream.sh`) and
  `words`' only copy is a 2006 Wayback tarball. Neither has a verbatim upstream
  URL, so they lock Fedora's lookaside (sha512 path for lsof, md5 path for
  words) and sit in `config/fedora-primary-sources.txt`. Never run
  `bootstrap_upstream_sources.py` without `--merge` on a populated lock: the
  default output path is `config/upstream-sources.json` itself and the run
  replaces the whole lock with the one candidate.

## Quick checks before pushing a fix

- [ ] Does `git log --oneline -- <file>` show this file being fixed for the
      same reason before? Read that commit.
- [ ] Does the commit body of the change you are undoing say why it was
      made? Answer that reason explicitly.
- [ ] Is the provider you are removing available from Hummingbird by soname?
- [ ] Is every consumer of a rebuilt library in a later stage than it?
- [ ] Did a config change alter how a package is built without changing its
      NEVR? Then the plan has to know.
- [ ] Is the fix applied in both build lanes?
- [ ] Does a cache change preserve the invariants in
      [`package-build-cache.md`](package-build-cache.md)?
- [ ] Is there a run, on this head, that reached the gate this fix claims to
      satisfy?
- [ ] Does a change to `report` or the tracking issue still stay silent for
      a cancelled run and a canary pass?
- [ ] Is a new recipe source-locked, in `.packit.yaml`, and counted, in
      the same pull request that imports it?

When rebasing a package import, keep the current data-driven inventory assertions rather than replacing them with old hardcoded package counts. Verify the primary archive bytes against both the SHA-512 lock and manifest before a pinned GitHub Actions package build. A passing build proves the recipe; GPU monitoring still needs a separate hardware check.
