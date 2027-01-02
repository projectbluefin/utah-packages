---
name: upstream-version-bumps
description: Preserve RPM release and rebuild-counter semantics when changing upstream versions, and how the daily bump gates and merges itself.
metadata:
  type: procedure
---

# Upstream version bumps

When changing `tools/upstream_bump.py`, keep the spec version, source lock,
and source manifest together. A changed `Version:` resets the numeric leading
literal of `Release:` to `1`; preserve following macros and comments. Leave
macro-only releases (`%autorelease`, `%{baserelease}`, `%{samba_release}`)
alone because their expanded value cannot be inferred from the recipe.
A no-op version rewrite must preserve the release.

When the version changes, prepend a dated entry to an existing manual
`%changelog`, preserving the old history. Leave `%autochangelog` sections
alone, and do not add entries on same-version relocks or repeated applies.
Record the RPM spelling of the new version and the reset literal release
without `%{?dist}` or `%{dist}`, prefixed with the main package's literal `Epoch:` as
`epoch:version-release` so rpmlint sees coherent history. If the release still depends on macros, record the known
version alone: executing macros is outside this rewrite's scope, and leaving
live macros in history would make later bumps change old entries. Use an
English UTC date and the automation identity; a bump must not attribute its
new entry to the packager who wrote the previous one. Cover manual history,
automatic history, and both feed paths in `tests/test_upstream_bump.py`.
A fix to this rewrite only reaches later bumps: specs already bumped keep the
stale history until backfilled. Backfill through `update_changelog` itself,
dated by the commit that changed `Version:`, so the entry matches what a bump
writes today (projectbluefin/utah-packages#604).

Retire the package's `dist_bump` entry when applying a new upstream version,
for both GNOME and forge feeds. Its baseline records only the release, so a
reset from `1` to `1` cannot invalidate it automatically: without removal the
new version inherits a rebuild counter that belongs to the old sources.
Preserve counters on same-version applications.

Cover these cases in `tests/test_upstream_bump.py`, including an unchanged
numeric release across a version bump and both feed paths. Use fake downloads
and scratch trees so validation does not depend on live upstream releases.

A proposal's `module` key means two different things: a GNOME module for
`final`/`relock`, and the feed label (`github.com/<owner>/<repo>`) for a forge
`update`. `apply()` may take the module from the proposal only for a
`relock`; everything else reads it off the lock (`gnome_module(entry)`).
Reading a forge label as a GNOME module built
`download.gnome.org/sources/github.com/...` URLs that 404ed, and because one
failed download aborted the batch, every scheduled run from 2026-09-20 to
2026-10-02 applied nothing. `main()` now skips a bump whose bytes cannot be
fetched (as `plan()` already skips an unreachable feed) and fails only when
none applied. A CI log that names a package right before a traceback is not
evidence that package failed unless stdout is line buffered, which `main()`
now forces.

The `sources` manifest pins more than the primary tarball: bundled files
fetched from Fedora's lookaside by digest (`source_pipeline.py`
`bundled_sources`), such as `ppp-watch.tar.xz`, `krobelus.gpg`, a vendored Go
tree. `rewrite_sources()` replaces only the primary line, in place, and
keeps every other line verbatim, in either manifest form: the BSD
`ALGO (file) = hex` lines and the legacy md5sum `hex  file` lines ten carried
recipes used at the time of #326. Keeping only the BSD lines dropped those pins too.
Rewriting the manifest to the tarball alone dropped them, and in the first
gated bump (run 37129679613) adw-gtk3-theme, fish, gum and ppp all died in
`rpmbuild -bs`, reported as "lock resolve failed 3 times", before
anything compiled.

> MD5 is collision-weak; the lookaside fetch path is gated only by the
> manifest's recorded digest (#385). `tools/validate.py`
> `check_sources_digests` refuses any `sources` file with a line that is
> not a `SHA512 (file) = <128 hex>` pin, so an MD5 pin in either form
> fails. `rewrite_sources()` only writes the SHA-512 form for the primary
> pin; bundled entries are kept verbatim, so a legacy md5 line on a bundled
> entry survives the bump and the tree then fails `check_sources_digests`
> (see `rewrite_sources()` in `tools/upstream_bump.py`). Repin bundled entries by hand;
> a hand edit that re-introduces one fails the gate.

For a manifest repin, distinguish the primary Source0 from bundled lookaside
objects. The nine legacy primary pins in #388 already had SHA-512 entries
in `config/upstream-sources.json`: streamed downloads matched those locks and the new
manifest lines. That changes the recorded algorithm without changing source
bytes or requiring a new lookaside object. A bundled-file repin needs its own
verified bytes and reachable digest URL; a passing format check proves neither.

For the nine primary manifest repins in #388, streamed archive downloads
matched both the existing `source_locks.json` SHA-512 values and the new
manifest lines. No source bytes changed and no new lookaside object is
needed for those Source0 entries. Bundled-file repins need separate byte
verification and a reachable digest URL; a format check proves neither.

`check_bumpable()` refuses, before fetching anything, two
recipes a bump cannot move on its own: a bundled entry whose name carries
the old version, in either its RPM or tarball spelling
(`gum-2.0.0-vendor.tar.bz2`, `fish-4.6.0.tar.xz.asc`,
`glycin-2.2.beta-vendor.tar.xz` for `2.2~beta`, whose successor someone has
to produce), and a `Version:` computed from macros that a `Source` line also
reads, directly or through another macro (alsa-sof-firmware's
`%{sof_ver_pkg}`, re2's `%{tag}`). A macro `Version:` whose sources read only
`%{version}` (pipewire, alsa-utils) is still overwritten with a literal. Both
refusals are skipped with a reason, like a failed download.

A vendored Rust recipe (`%bcond bundled_rust_deps 1`, as glycin, librsvg2
and papers carry because Hummingbird has no crate RPMs) moves by hand, with Fedora's
vendor tarball. Wait for Koji's Rawhide build at the new version, then
`tools/import_rawhide.py <pkg> --ref <Koji commit> --replace`, put the local
bcond back, and drop the inert `.gitignore`. The vendor tarball stays out of
`config/upstream-sources.json`: its only lock is its `SHA512 (...)` line in
`packages/<pkg>/sources`, which `source_pipeline.py` `bundled_sources()`
fetches from the lookaside by that digest. Move the Source0 lock as a GNOME
bump would (`planned_entry()`: URL, filename, SHA-512), and check both
digests against the bytes you download (GNOME's `.sha256sum` for Source0,
the lookaside URL for the vendor tarball).
glycin 2.2~beta -> 2.2.2 (Rawhide `f3250ea`) took this path. The vendor
tarball was cut after Fedora's patch 0001, so take Rawhide's patch set as
it is: 2.2.2 dropped the gufo backport (0005) that 2.2~beta needed.

Check that the bcond really is local before relying on it: librsvg2 up to
2.62.3 carried Fedora's `%if 0%{?rhel}` switch unchanged, and the build root
leaves `%rhel` undefined, so it built against Fedora 44's crate RPMs. The
2.63.2 re-import (Rawhide `59329d8`) pins `%global bundled_rust_deps 1`
instead. On that path `%autosetup -N` applies none of Fedora's crate patches
(they only adapt to system crates) and the crate RPMs no longer pull in
`pkgconfig(dav1d)` for the AVIF feature, so the recipe BuildRequires it.
Fedora ties its bundled branch to `BuildRequires: rust-toolset`, a RHEL-only
package: the build root has none, and the lock resolve fails with `No match
for argument: rust-toolset` (run 43803193911). Key that line on `%{?rhel}`
and keep `cargo-rpm-macros` otherwise, as glycin does.

## When a bumped recipe fails

`--apply` moves the version only; the recipe can still need the change a new
release forces. Fix it on a `fix/recipe-<name>` branch that carries the bump
and the recipe change together, using Rawhide's spec at the same version as
the reference when Fedora has one. Seen so far:

- A new hard dependency in `configure`/`meson` needs its BuildRequires
  (ddcutil 2.2.7: `pkgconfig(libacl)`).
- The mobile-broadband stack (libqrtr-glib 1.4, libqmi 1.38) replaced
  gtk-doc with gi-docgen under the same `gtk_doc` meson option: BuildRequire
  `gi-docgen`, pass `-Dgtk_doc=true`, and ship `%{_docdir}/<lib>-1.0/`
  instead of `%{_datadir}/gtk-doc/html/<lib>/`.
- A tag is not a release: stixfonts tagged `v2.14` on an interim,
  source-only commit with no built fonts while its latest release stayed
  `v2.13b171`, and the daily bump proposed the tag. `forge_versions()` now
  reads a forge's releases API first (GitHub and GitLab, one extra request
  per tag feed) and polls tags only when the project publishes no stable,
  non-draft release at all. If a project's releases lag its real versions,
  give the lock an Anitya `feed` rather than reading tags again. Do not
  build an interim tag; leave the lock where it is.
- A lock with no forge URL, no GNOME module and no explicit feed is skipped by
  `candidates()`: the daily scan cannot see releases for it. Query Anitya's
  exact-name API (`/api/v2/projects/?name=<rpm>`) and add
  `feed: https://release-monitoring.org/project/<id>` only when Anitya's
  current version equals the lock's version. The same name alone is not
  evidence; a generic name can name a different project. An Anitya feed lists
  versions, not downloads. On a lookaside primary it stays review-only, but on
  an upstream primary that carries its version a same-major release is derived
  and applied unattended, so check `config/bump-review-only.txt` first. A
  package that runs as root or handles login belongs on that list before its
  feed lands (#1189). Locks with no primary URL (`generate` entries) stay out
  of such a batch: Anitya lists versions but supplies no tarball to move.
  `generated-behind.yml` reports the ones behind Fedora (or Dakota) in one
  tracking issue each day (#1716). Bodhi lists only updates, so a package never
  updated is read from Koji's `f44` tag (#1746); one Fedora builds under another
  source name needs a `FEDORA_NAMES` entry in `tools/generated_behind.py`. The
  report applies nothing, so move them by hand:
  freerdp sat at 3.32.2 through two security releases (#1715), and hplip sat
  at 3.26.6 through HP's December fixes (#1716). Re-import with
  `tools/import_rawhide.py
  <name> --replace`, pin the new input SHA-512 in
  `tools/generated_sources_archives.py`, and generate twice to confirm the
  digest equals Fedora's `sources` line.
  Move the version inside the lock's `generate.input` and `generate.method`
  too: they record what the source was made from, and no build reads them.
  `tests/test_generated_sources.py` compares them with the resolver.
  `tests/test_feed_coverage.py` holds the fed set.
- A suffixed lock is compared by its numeric prefix (`newer()`): a
  prerelease suffix (`rc`, `alpha`, `beta`, `pre`, `dev`) sits below it, any
  other suffix above. Without that, `version_key` read `2.13b171` (a build
  after 2.13) and `1.1.1^20251205git...` as older than every release sharing
  their major, and proposed 2.13 and 1.1.1 as "updates". `2.0b3`-style
  betas with a bare `b` read as post-releases; give such a lock a hold or
  a feed if it ever matters.
- Some forge projects spell alpha/beta/rc as a large micro with no marker:
  weston's `16.0.92` is a release candidate, and `is_prerelease()` cannot
  see it (#1503). Give such a lock an integer `"prerelease_micro": 90` in
  `config/upstream-sources.json`. `forge_proposal()` then excludes any
  three-component numeric version whose micro is at or above that floor
  (`is_numbered_prerelease()`). Do not widen the rule to all forge locks:
  libdrm 2.4.134 and libfprint 1.94.100 are stables with large micros. A
  hold blocks only one exact version, so it is not a substitute.
- A carried patch that stops applying was usually merged upstream. Check
  with `patch -p1 -R --dry-run` against the new tarball: a clean reverse apply
  means drop it, along with anything the spec marks as needed only for it
  (libgphoto2 2.5.34 dropped an `autoreconf`; libmtp 1.1.23 and libheif
  1.23.5 dropped theirs too).
  When the reverse apply fails, look for the patch's upstream pull
  request or commit between the two release tags (for example
  `gh api repos/<owner>/<repo>/compare/<old-tag>...<new-tag>`) before
  rebasing the patch; a merged pull request means drop it too.
  The bump gate shows this only as a hermetic build that fails within
  seconds of starting, with no `Hunk` line in the job log: wildmidi 0.5.1
  (run 47494960051) carried PRs 293 and 294, both merged upstream before
  the release. Their reverse apply failed anyway: each patch was a
  multi-commit series that upstream squash-merged, then changed again.
- A patch's context also moves when another patch in the same recipe stops
  being applied, without any tarball change. #1449 dropped ffmpeg's
  fdk-aac patch because no external fdk-aac is linked; that patch had
  removed `libfdk_aac` from `EXTERNAL_LIBRARY_NONFREE_LIST` before the
  DeckLink patch's hunk matched, so with it gone the hunk expected
  `decklink` immediately above `libmpeghdec`. Rebase the dependent patch
  against the lists `%prep` now hands it (run 48556571245).
- A patch that upstream still needs but whose context moved has to be
  rebased, not dropped. gflags 2.3.1 changed `cmake/package.pc.in` from
  `bindir=${prefix}/...` to `bindir=${exec_prefix}/...`, so Fedora's
  `gflags-fix_pkgconfig.patch` stopped matching and the held 2.3.1 build
  died in `%prep`. A failed forward apply together with a failed reverse
  apply is how the two are told apart: the reverse apply is clean when
  upstream took the patch, and the patch is still needed when neither
  direction applies. Rebase it onto the new file and keep its effect (the
  `libdir` line the patch fixes), rather than dropping the patch and
  shipping the `.pc` it corrects.
- Rawhide at the same version has often already dropped, rebased or added a
  patch (libayatana-appindicator 0.6.0 needed Rawhide's gapi metadata patch
  for its mono bindings).
- A bundled detached signature (`fish-4.6.0.tar.xz.asc`,
  `libdisplay-info-0.3.0.tar.xz.sig`) has no successor in the lookaside
  until Fedora imports the release. Move the check into the source
  pipeline: set `signature_url` and `gpg_key` (a tracked key file under
  `packages/<name>/`) on the lock, drop the signature and key lines from
  `sources`, and drop `%gpgverify` and its Sources from the spec (fish
  4.9.3, libdisplay-info 0.4.0). `forge_planned_entry()` moves
  `signature_url` with the tarball, so later bumps stay automatic.
  When upstream rotates its signing key, keep the old key in the same file
  until the locked version is signed by the new one. Import both keys into a
  temporary `GNUPGHOME` and export them together; gpg reads only the first
  block of two armored files joined with `cat`. fish 4.10.0 failed the daily
  bump this way.

- A new test can need a new build tool too. sso-mib 0.10.2's `client-app`
  test runs a private bus with GTestDBus, which spawns `dbus-daemon`, so
  `%check` aborted with `Error spawning dbus-daemon` (gate run 40032133559).
  BuildRequire `dbus-daemon`, as ModemManager already does.

- A Fedora 44 doc tool can need what Hummingbird's Python dropped.
  Hummingbird's setuptools 83 no longer ships `pkg_resources`, so
  Fedora 44's `python3-linuxdoc` cannot load as a Sphinx extension.
  libfyaml 0.9.6 (Rawhide's CMake recipe) then failed in `%install` with
  `No module named 'pkg_resources'` (run 43803033571). Drop the Sphinx
  BuildRequires when upstream ships pre-built man pages (libfyaml's
  `doc/canned-man`) and install those instead.
- A detached signature the spec only lists (`Source1: ...tar.gz.asc`, never
  passed to `%{gpgverify}`) makes `check_bumpable()` refuse the bump: its
  `sources` pin is bound to the old version, and the factory fetches every
  non-primary source from Fedora's lookaside, which has no object for a
  release Fedora has not packaged. liburing 2.15 and libpcap 1.11.0 dropped
  the `Source1` line and its `sources` pin, with a `# Utah:` comment, then
  `apply()` ran. A spec that does verify (fish) needs the signature and key
  in the lock (`signature_url`, `gpg_key`) instead.
- A minor release can still move a soname. libtheora 1.1.1 -> 1.2.0 bumped
  all three libtool `-version-info` triples (`libtheora.so.0` -> `.so.1`,
  `libtheoradec.so.1` -> `.so.2`, `libtheoraenc.so.1` -> `.so.2`). Compare
  `current - age` in `configure.ac` between the two tarballs, then follow
  "Soname-coupled bumps" below. Its merged patches also took `./autogen.sh`
  and the `autoconf automake libtool` BuildRequires with them, and those
  were the only thing pulling in `gcc`: `configure` died with "C compiler
  cannot create executables" until the recipe BuildRequired `gcc` itself.
- Fedora's dist-git can be ahead of Koji. wpa_supplicant's rawhide branch
  carried 2.12 (`ca343e8`) for three months with no Koji build at all.
  `getLatestBuilds` alone says Rawhide has not moved; `git log` on the
  dist-git branch says it has, and its patch set is the reference for the
  bump. Import it with `--ref` and say in the pull request that the commit
  is not Koji-built.
- A Fedora lookaside path built from a new filename and digest does not prove
  Fedora has uploaded those bytes. When a version or SHA-512 changes, the
  bumper downloads the new lookaside candidate and retains it only if its
  SHA-512 matches; otherwise it drops the Fedora fallback. Unchanged pins
  keep their existing fallbacks. Other mirrors have their versions substituted.
- A URL that pins a commit and names the version only in its file name
  (`github.com/<o>/<r>/archive/<commit>/<name>-<version>.tar.gz`) does not
  move when the version is substituted: GitHub serves the commit whatever the
  file is called. antiword went out as 0.38.1 while it still built the v0.37
  commit (#1490). The bumper now refuses a new version whose download has the
  locked SHA-512 and reports the package as skipped. Bump such a package by
  hand: move the spec's commit macro and the lock URL to the release tag's
  commit and re-hash.

Verify a fix with `rebuild-rpms.yml` dispatched on the `fix/recipe-<name>`
ref with `packages=["<name>"]`; a non-main ref publishes only a
branch-named tag.

### A daily bump that reached `main` without the gate

A daily bump pull request that merges by any route other than the gate's
own enqueue (a fixer commit, then a plain merge) never built its bumped
recipes: its checks build only what the Canary lanes pick. #942 merged
that way on 2026-11-08 and broke eleven recipes at once (cryfs, fastfetch,
ffmpegthumbnailer, fribidi, libkrun, libplist, python-click, python-dns,
python-pydantic, sso-mib, vvdec), first seen in run 43358822069 (#990):
rejected patches, moved sonames, a new `libsasl2` dependency, a `trio`
floor Hummingbird lacks, a `%check` regression. Consumers kept the previous
builds, so nothing was lost, but the failures repeat every run.

Undo it the way the gate would have, with the gate's own tool, run against
the bump's parent instead of a merge base:

```sh
python3 tools/bump_gate.py trim --base <bump-commit>^ --head HEAD \
  --hold '["<name>", ...]' --run-url <failing run>
```

`trim` restores each recipe directory and lock entry byte for byte and holds
the failed version, so later bumps skip it until the next upstream release.
Check first that nothing after the bump touched those recipes
(`git log <bump-commit>.. -- packages/<name>`); `trim` would drop that work
too. `trim` now regenerates and stages the multimedia-closure report after
restoring each held package to its base version, so the report stays current
without a separate step (its recipe records codec versions, and a held codec
like ffmpegthumbnailer would otherwise make the next gate fail its report
check). Moving a held package forward is then an ordinary
`fix/recipe-<name>` pull request, as above.

## GNOME locks follow GNOME's newest stable release

Utah is a rolling release. A GNOME package tracks GNOME's own newest stable
release automatically and never stays on an old or development series.
Fedora supplies the recipe and the build root, never the version decision.

Why the scheduled bump needs GNOME's word for it: version numbers alone
cannot separate GNOME's development series from its stable ones (pango
1.58.2 is stable, 1.90.0 is the development line toward 2.0; see
`cycle_final`). The old rule therefore never crossed a release cycle, and
two locks imported mid-cycle stayed on development releases after the stable
series shipped:

- gtk4 sat at 4.23.4 while 4.24.0 and 4.24.1 were out, until nautilus 51.1
  failed meson configure with `gtk4 ... found 4.23.4 but need: '>= 4.24.0'`
  (#565). Nautilus's spec still said `pkgconfig(gtk4) >= 4.22.0`, so the
  BuildRequires resolved and only meson knew the real floor.
- gjs sat at 1.89.2 (the 1.89 development series) after 1.90.0 and 1.90.1
  shipped. Every run printed `needs review gjs: 1.89.2 -> 1.90.1 (crosses a
  release cycle or a major)` and applied nothing.

GNOME's release definition is GNOME/gnome-build-meta (BuildStream).
download.gnome.org stopped publishing `core/<NN>/<ver>/versions` after 47.
`plan()` reads gnome-build-meta through the audit's own parser
(`tools/audit_gnome_build_meta.py`: `Loader`, `resolve_element`,
`_gbm_version`, `_gbm_gnome_modules`). Do not write a second one.

- **Which release**: the highest tag matching `^\d+\.\d+$`
  (`newest_gbm_tag`). `51.1` counts; `52.alpha`, `52.beta`, `52.rc`,
  `49.alpha.1` and `49-branchpoint` do not. One `git ls-remote --tags`,
  then a depth-1 clone of that tag (about 13 MB, about 2 s).
  `--gbm-dir DIR` reuses a tree that already holds files, and otherwise
  clones into it and keeps it. The daily workflow passes
  `$RUNNER_TEMP/gnome-build-meta`, so its report and apply steps read the
  same release. A git checkout at a non-stable tag is refused. A tree that
  is not a checkout is named after its directory.
- **Which element**: `config/gnome-build-meta.json` `mapping` (RPM name to
  element, through `factory_alias`) first. Then the element whose own
  source is on a GNOME host and whose stem is the lock's module. The
  element's primary source must belong to that module. A library-scheme
  element on another major is another API, so it counts as unmapped: gbm
  builds gcr 4.x, not a successor to the gcr3 lock at 3.41, and
  gtksourceview 5.x, not a successor to gtksourceview4 at 4.8.
- **What moves** (kinds; `main()` applies `final`, `stable`, `update`,
  `relock`):
  - The lock's series is older than the `release_cycle()` of the version
    that release ships: kind `stable`, to the newest final of that series
    in cache.json (`is_gnome_prerelease` filters out `1.89.90`-style
    betas). gjs 1.89.2 goes to 1.90.1 under GNOME 51.1.
  - The lock is on that series: the in-cycle rule as before (`final`). A
    newer series GNOME does not ship is printed as a `note`, not as review
    (pango 1.90.0).
  - The lock is ahead of that series: a `note` says so, and the in-cycle
    rule still applies (`final`), so it is never frozen. A human put it
    there with `--cycle`. No unattended run moves it to a newer series that
    GNOME does not ship, or back to GNOME's series.
  - An app-scheme module (major 40 and up, prereleases spelled with a
    marker) that gnome-build-meta does not map: kind `stable`, to its
    newest final across majors. It never moves to `52.beta`.
  - A library-scheme module gnome-build-meta does not map, and every forge
    feed: cross-cycle or cross-major releases are still `review`.
- `config/bump-review-only.txt` still wins. A `stable` move of a listed
  package (gdm) is demoted to `needs review`, the same as a `final` one.
- If gnome-build-meta cannot be reached, the run reports `skipped
  gnome-build-meta: ...` and every GNOME lock falls back to its own cycle.
  Cross-cycle releases are then only reported.
- `--cycle N` is the manual override: it skips gnome-build-meta and moves
  within cycle N (GNOME-next branches, or one package by hand):

```sh
python3 tools/upstream_bump.py --package gtk4 --cycle 4.24          # report
python3 tools/upstream_bump.py --package gtk4 --cycle 4.24 --apply
```

After a manual move, check the new tarball against GNOME's `.sha256sum`,
and check that the lookaside fallback URL serves the same bytes. If Rawhide's recipe at
the new version differs only by `Version:` and `sources`, re-pin provenance
with `tools/import_rawhide.py <pkg> --ref <Koji-built commit> --replace`
(take the commit from Koji's `getBuild().source`) and delete the inert
files it extracts (`.gitignore`, `.packit.yaml`, `monitoring.toml`): a version
bump alone leaves `.hummingbird-upstream.json` on the old commit, which
`rawhide_reimport.py` then reports as factory divergence and never
re-imports again. gtk4's 4.23.4 bump had done exactly that (pin at the 4.23.3
commit); after the 4.24.1 re-pin the tool reports it `current`.

`--replace` writes Fedora's recipe over the factory's own edits too. gjs
carries a `%check` that skips the `gtk` suite (the hermetic buildroot has no
portal service); its 1.90.1 re-pin restored Fedora's `xwfb-run` line until
the hunk was put back. After the import, `git diff upstream/main --
packages/<pkg>/<pkg>.spec` must show only the `Version:` line.

A stale development series does not always fail a build. gjs stayed at
1.89.2 after 1.90.0 shipped: gnome-shell only needs `>= 1.87.1`, so nothing
broke, but 1.89.1 to 1.89.2 carry GBytes memory accounting that upstream
reverted in 1.89.90 for GC thrash (gjs#742), and 1.90.1 fixes a GObject
wrapper reference leak. A long-running GNOME Shell 51.1 on 1.89.2 ran about
109 SpiderMonkey GC slices a second, mostly `TOO_MUCH_MALLOC`, and froze for
seconds at a time; a fresh one did not, so the cost builds up over a session.
The only warning was the GNOME audit's `needs_review` row, "release line
1.89 (factory) vs 1.90 (gbm)". Treat that row as a pending cross-cycle bump,
not as information.

## Soname-coupled bumps

The gate builds each bumped recipe on its own, against the published
factory, so it cannot move a library and its consumer together. When a
library release changes its soname, both have to move in one hand pull
request, and the build graph orders the consumer after the library (a
`pkgconfig()` BuildRequires is an edge through the published provides).
Version arithmetic does not catch this (#576): libjwt 1.12.1 -> 1.18.3 is
not a major bump, but it moves the soname to `libjwt.so.2`, and the recipe
packages `*.so.1*`.

Before you couple two bumps, read the consumer's `build.log` from the gate's
`gate-check-s0-<name>` artifact. The sso-mib 0.10.2 hold in #575 looked like
a libjwt problem. Its log shows `libjwt found: YES 1.12.1` and a clean link.
The real failure was the `%check` `dbus-daemon` failure listed above, so
sso-mib moved on its own. Then check Koji's Rawhide build of the library
(`getLatestBuilds` on the `rawhide` target's tag). On 2026-10-24 Fedora
still shipped libjwt 1.12.1, and there was no compat package.

A `bump-holds.json` entry blocks only one exact version, and the trim can
lose it. The libjwt hold that #575's commit message names never reached
`main`. A soname move needs a consumer rebuild for every newer release, so
the library goes on `config/bump-review-only.txt` with the reason, the same
way as libcdio.

An abseil-cpp LTS move (`libabsl_*.so.2605` -> `.2608`) rebuilds its
consumers against the new sonames, but a consumer that names Abseil's
libraries itself can still break: mozc's `mozc-use-system-abseil-cpp.patch`
lists `-labsl_*` flags by hand, and 20260817.0 renamed
`libabsl_crc_cpu_detect` to `libabsl_base_cpu_detect`, so mozc failed to link
(`cannot find -labsl_crc_cpu_detect`, run 43803202467). Fedora had adjusted
the patch in the same mass rebuild; re-import the consumer at the Koji commit
that says "Rebuilt for abseil-cpp <version>" in the abseil pull request.
Dispatch `rebuild-rpms.yml` on the branch with the library and every recipe
that BuildRequires `abseil-cpp-devel`, so the consumers build after it in the
same run.

## The bump gate

The daily pull request on `bump/upstream-sources` merges itself
through `.github/workflows/bump-upstream-gate.yml`, and only when every
bumped recipe builds and none of its direct BuildRequires consumers fail.
Decisions live in `tools/bump_gate.py` and are covered by
`tests/test_bump_gate.py`; the workflow only acts on them.

Constraints that shaped it, so they are not rediscovered:

- Branch-side planning, builds and Canary dispatches use `GITHUB_TOKEN`.
  A successful gate sends `repository_dispatch: bump-gate-built` with only
  its run ID. This event runs `.github/workflows/bump-upstream-enqueue.yml`
  from the default branch even when sent by `GITHUB_TOKEN`.
- The trusted receiver verifies that exact gate attempt completed successfully,
  the readiness step passed on the same SHA, and the unique open daily PR
  still names that head. It reruns main's diff allowlist and review-only
  checks without checking out or executing candidate code. The jobs API can
  list the finished merge job before its steps (#1396), so it re-reads that
  attempt for up to 75 seconds until the readiness step is listed; a missing
  step is never read as a pass.
- Only a separate fresh-runner job mints a repository-scoped mergeraptor App
  token with contents and pull-request write access. It enqueues the exact
  built head when a queue exists, retrying for up to 20 minutes while the
  queue refuses it only because a required check has not finished (the gate
  releases the parked required checks after the build and then waits for Canary
  alone, so a short Canary hands off before Unit tests finish); otherwise it
  waits for required checks and requests a one-shot, SHA-pinned merge. Discovery
  failures do not fall back to direct merging. No persistent auto-merge request
  may authorize a later, unbuilt daily head.
- App/queue merges trigger `rebuild-rpms.yml` through its normal `main` push
  filters (`packages/**`, `config/**`). Do not dispatch publication when a
  candidate is merely enqueued: publication belongs after the actual merge.
  Org secrets `MERGERAPTOR_APP_ID` and `MERGERAPTOR_PRIVATE_KEY` and an App
  installation with the requested permissions are prerequisites.
- The build is `rebuild-rpms.yml` called as a job (`workflow_call`), not a
  dispatched run to find and poll: its `build_list`, `failed` and
  `consumer_providers` outputs are job outputs, and no single job has to
  outlive a factory run.
  It runs with `packages` = the bumped recipes,
  `include_direct_buildrequires_dependents: true`, `factory_tag: latest`,
  `skip_publish: true` and `artifact_prefix: gate-`. The build matrix adds
  each bumped recipe's direct consumers from the complete `BuildRequires`
  graph, so a version-coupled library and its immediate consumers build
  against the same proposed release before auto-merge. If any recipe is
  missing from or fails to parse in that graph, the gate stops instead of
  claiming consumers were checked. The same graph maps a failed direct
  consumer back to every bumped provider it BuildRequires, so the gate can
  hold those provider bumps and re-gate the rest. If any failure has no such
  mapping, the gate holds nothing and leaves the pull request open for a
  person. It does not compare a consumer against a baseline build on main, so
  a consumer already failing there may still hold its bumped provider; the
  other daily bumps can proceed. Packages outside that one-edge set remain
  out of the gate; the post-merge run still catches downstream runtime
  breakage and opens the usual tracking issue.
- Fail closed: no named packages, a build that was skipped or cancelled, a
  missing output, a bumped package that was not selected, or any failure
  blocks the merge. The diff from main may touch only
  `config/upstream-sources.json`, `config/bump-holds.json`,
  `reports/multimedia-closure.json` and `packages/**`.
- Review-only packages never self-merge. A bump pins the SHA-512 of
  whatever the forge serves, and the gate merges it once it builds, so the
  forge is the only party vouching for the bytes. `config/bump-review-only.txt`
  names the packages where that is not enough -- root daemons, the boot
  chain, firmware (gdm, fprintd, microcode_ctl, tpm2-tools, plymouth, ...).
  `upstream_bump.py` reports their releases as `needs review` and applies
  nothing; `bump_gate.py plan` refuses a pull request that moves one of
  their lock entries, whoever pushed it (a recipe-only change, such as a
  Rawhide re-import, still passes). Bump them by hand in an ordinary pull
  request, as in the section above. The list is outside what a bump may
  commit, so only a reviewed pull request can shorten it, and
  `tools/validate.py` fails on a name the lock does not carry.
- ABI holds: `libcdio` stays review-only until gvfs is rebuilt for its new
  soname. An exact-version entry in `bump-holds.json` blocks only that version;
  the next release retires it. Use the review-only list when a consumer rebuild
  is required for every newer release, and remove it only with transaction
  evidence for the matching consumer.
- Staleness: the gate works on `github.sha`, the branch head when it was
  dispatched. The trusted receiver rechecks that head, then uses
  `expectedHeadOid` for queue entry or the merge API's `sha` for direct
  landing. A newer bump's gate cancels an older one through the concurrency
  group; a later branch push cannot reuse a successful build verdict.
- Partial failure holds instead of blocking — on `bump/upstream-sources`
  only. When the only problem is that bumped packages or their direct
  consumers failed (the build reached a verdict, its outputs are present,
  every bumped package was selected, each failed consumer maps to at least
  one bumped provider, and no failure is unrelated), `bump_gate.py holdable`
  names the failed bumped packages and implicated providers. The gate's
  `Hold the failed packages and gate the rest` step runs
  `bump_gate.py trim`: their lock entries and `packages/<name>/` go back to
  the merge base exactly, and `config/bump-holds.json` records
  `{"holds": {"<name>": {"version", "run"}}}`. It commits that on top
  of the commit it built, pushes as a fast-forward (a moved branch refuses
  it), and dispatches itself on the new head. That run rebuilds only what
  is left, mostly from the package cache the first run pushed, and merges
  normally, holds included. If every bumped package failed, what is left
  is the holds file alone: `plan` reports `holds_only` (only the holds
  changed, lock content equal to base), the build is skipped, and it
  merges after Canary. Each round removes at least one package, so this
  converges. The dispatched run cancels the trimming run through the
  concurrency group, so the trimming run can show as cancelled.
  Rawhide recipe re-imports (`bump/rawhide-imports`) never hold:
  `config/bump-holds.json` records a version that only `upstream_bump.py`
  reads, and pushing a hold commit from a Rawhide run would target
  `bump/upstream-sources` with the wrong branch's changes. Both
  `bump_gate.py decide --branch` (`holdable`) and the hold step's
  `github.ref == 'refs/heads/bump/upstream-sources'` guard restrict holding
  to the upstream bump branch, so a failed Rawhide build stays open with a
  comment naming the packages and `bump/rawhide-imports`.
- A download outage is not a failure to hold. A version that never got a
  build proved nothing, and a held version is never proposed again: run
  43825333649 held 16 good bumps while the Hummingbird package server was
  down (#1179). When a lane's online step (hermetic `online`, container
  `with_backoff` in `tools/dnf_backoff.sh`) runs out of retries with a
  download error in its output, or when `tools/source_pipeline.py` cannot
  fetch a named package's main source from any configured address (including
  a host outage, challenge page, HTTP/TLS error, or SHA-512 mismatch such as
  GitLab re-packing `/-/archive/` bytes, #1661),
  it writes `work/reports/infra-failure`; `build-stage.yml` uploads it as
  `infra-s<stage>-<package>`, `publish_gate.py report
  --infra-failed-output` names those packages, and `rebuild-rpms.yml`
  exposes them as `infra_failed`. If that list is non-empty or missing,
  `holdable` holds nothing and the comment names the affected packages
  (and warns to compare any `SHA-512 mismatch` against the upstream tag
  before re-pinning); the next daily bump retries. In `source_pipeline.py`,
  the build still fails and blocks the merge, while a failed signature, a
  file absent from the upstream SHA-256 manifest, a failed bundled extra
  source, a non-outage generator failure, or a full-inventory audit never
  writes `infra-failure`.
  The container helper marks only terminal download
  errors. The hermetic helper checks the combined log from every attempt
  in the same step, so it still sees an early outage if the remaining
  attempts fail on a corrupt download. Dependency errors take precedence
  over transfer warnings, so a recovered download does not prevent a hold.
- `upstream_bump.py` skips a proposal whose exact version is held and
  logs `held <name>`. A newer upstream release is proposed as usual, and
  applying it deletes the hold, which is why `bump-upstream-sources.yml`
  commits `config/bump-holds.json` with the lock and recipes. To retry a
  held version sooner, delete its entry, normally in the pull request that
  fixes the recipe. A hold set by a flaky build waits for the next release
  unless a human deletes it.
- Unmerged gate holds survive across daily bump runs (#1509). When the gate
  commits a hold on `bump/upstream-sources` and that pull request does not
  merge before the next scheduled bump run, `main` does not yet carry the
  hold. Before `upstream_bump.py` runs, `bump-upstream-sources.yml` checks
  for the unique open same-repository `bump/upstream-sources` pull request
  into `main` and runs `bump_gate.py carry-holds` against its merge base with
  `HEAD`. Holds added or updated on that branch are merged into the working
  tree's `config/bump-holds.json` without resurrecting holds deleted or
  updated on `main` and without carrying a hold whose lock on `main` has
  already moved or been removed. `upstream_bump.py` then skips the held
  versions and `create-pull-request` keeps them on the branch until a gate
  run merges them. Relock dispatches (`bump/upstream-sources-relock-<pkg>`)
  drop carried holds so they do not mix unrelated daily holds into a
  single-package relock pull request. Drop only entries carried from the daily
  branch: restoring the whole file from `HEAD` after `--apply` can undo a hold
  retirement for the relocked package. Restore a carried update to its main
  value, remove a carried addition, and leave a hold retired by `--apply`
  absent. `CarryHoldsBehaviorTests` invokes `jq` through its `gh` stub, so the
  class skips when `jq` is unavailable.
- Any other failed verdict leaves the pull request open with one comment per
  verdict per commit (marker `<!-- bump-gate: sha=... failed=[...] -->`).
  Other non-merge outcomes leave no comment: a refused diff or a failed or
  missing Canary fails the gate run (the Canary result is also the check on
  the head commit), and a moved head is a notice in the run. The next
  daily bump re-dispatches the gate even when nothing new moved, which
  retries a flaky build.
- A merge queue drop is gated again, once per drop. The queue's Canary
  refuses a group whose pipeline differs from the pull request head, so a
  gated bump is dropped (`failed_checks`) when main changes a pipeline
  path after the gate's Canary ran (utah-packages#1259). Every two hours
  `.github/workflows/bump-upstream-requeue.yml` asks
  `bump_gate.py requeue` whether the open bump was last removed from the queue for
  failed checks, with no gate running or started since and main ahead of
  the branch. If so, it merges main into the branch (`update-branch`
  pinned to the head it read) and dispatches the gate, which decides
  everything again. It never merges, enqueues or mints the App token, and
  runs only main's code. Any other drop, or a branch already up to date
  with main, is left for a person or the next daily bump.
- The daily PR branch is built on the newest main, not the main the run
  started from. The bump takes over an hour, and
  `peter-evans/create-pull-request` builds the branch on the commit the run
  checked out (it fetches the base again only when the working base differs
  from it). When main changed a workflow file meanwhile (Renovate bumps the
  core-runtime digest in `recalculate-hummingbird-gaps.yml` several times a
  day), the branch carried the older workflow and GitHub refused the
  `GITHUB_TOKEN` push ("refusing to allow a GitHub App to create or update
  workflow … without `workflows` permission"), so no PR opened (runs
  44994964065 and 45127407515). The step "Move the bump onto the newest
  main" fetches main, stashes only the `add-paths`, resets onto it and
  restores them; keep its path list equal to `add-paths`. A conflict with
  the newest main fails the run there. When main moved, the next step
  rebuilds the multimedia closure report and reruns the unit tests,
  `tools/validate.py` and the quoting check on the moved tree, so the PR
  body's "verified before this PR was opened" holds for the branch that is
  pushed. Keep the push on `GITHUB_TOKEN`
  rather than an App token with workflow rights: branch-side work uses
  `GITHUB_TOKEN` by design (first constraint above).
- A `target-cycle` (GNOME-next) run is never gated; it stays a human merge.
- GitHub does create `pull_request` runs for the bot-opened PR, parked in
  `action_required`; their pending `Canary` blocked the first gated merge
  ("the base branch policy prohibits the merge"). The merge job approves
  parked runs on the exact commit it built before waiting for Canary.
- Approving a parked run RESTARTS it, so waiting on the check-runs API
  after the approval is racy: the completed `Canary` check-run it sees can
  predate the restart while the merge policy already sees the fresh pending
  run, and the merge fails the same policy refusal the approval was meant
  to clear (bump gate run 37418964510 on utah-packages#374). The wait tracks
  the approved `Canary` run IDs through the runs API instead, whose
  per-run status cannot go stale; the check-runs query stays only as the
  final confirmation. Only `Canary`-named runs are tracked: other parked
  runs are still released, but a non-required check must never gate the
  merge.
- A relock (a dispatched `--package` run that moves a primary off the Fedora
  lookaside) changes `config/fedora-primary-sources.txt`, which the gate
  refuses: moving a source's origin stays a human merge.

## Release feeds for lookaside locks (issue #134)

A lock whose primary is the Fedora lookaside names no feed in its own URLs.
It carries an explicit `feed` instead, which `parse_explicit_feed()` accepts
in three shapes:

- a git-forge Source0 URL (`github.com/<o>/<r>/archive|releases/...`, a
  `*gitlab*` host's `/-/archive/`), polled for tags or releases;
- `https://download.gnome.org/sources/<module>/...`, polled through the
  module's `cache.json` — needed whenever the module and the package differ
  (gtk3 → `gtk`, rest → `librest`), since the `--package` relock guess uses
  the package name;
- `https://release-monitoring.org/project/<id>` (Anitya), for upstreams that
  publish only a directory listing. Take the id from Fedora's own mapping,
  `GET /api/v2/packages/?distribution=Fedora&name=<pkg>`, then
  `/api/v2/projects/?name=<project>&ecosystem=<ecosystem>`.

Derive the feed from the spec's `Source0:` (expand it with `rpmspec -P` in a
Fedora container), and add it only when the feed lists the locked version in
the same spelling. Prefer a forge feed where its tags are clean — it is the
only kind that can be relocked — and fall back to Anitya when tags carry the
name (`libX11-1.8.12` strips to `11-1.8.12`), use another spelling
(`V3-6-0`), or include stray tags (`thin-provisioning-tools` has one that
reads as `2`).

What a feed on a lookaside lock can do:

- The **scheduled run only reports** it ("needs review", with the reason
  `primary_blocker()` gives). It never applies, by design: the new bytes are
  not in the lookaside, and no unattended run moves a primary off it.
- A **`--package <name>` dispatch relocks** a GNOME or forge feed: the
  primary moves to the feed (the forge URL is the feed with the version
  substituted, so the feed must contain the locked version). The old lookaside
  URL is kept for unchanged bytes; for changed bytes the replacement is kept
  only if its downloaded SHA-512 matches. The explicit `feed` is dropped,
  and the package is deleted from
  `config/fedora-primary-sources.txt`. Before that last step existed, every
  relock left a stale ratchet entry and failed
  `tools/validate.py`. The workflow's PR step commits the ratchet file too.
- An **Anitya feed never relocks**: it names versions, not a download URL.

The lookaside candidate is keyed by the Fedora package, not the GNOME module
(`rpms/gtk3/gtk-3.24.52.tar.xz/...`). Historically, `planned_entry()` used
the module, which produced incorrect paths for gtk4 and gnome-desktop3.

### Same-major moves on a project primary

Most explicit feeds sit on a lock whose primary is already the project's own
download: archive.mesa3d.org, gstreamer.freedesktop.org,
kernel.org, SourceForge. Until 2026-11, `plan()` still treated every release
read through an explicit feed or a fallback mirror the same way as a lookaside
lock. It printed `needs review X: A -> B (the release feed is tracked through
the lock's explicit feed; the new bytes must be ingested through the primary
first)` for ordinary point releases: mesa 26.2.1 -> 26.2.6, gstreamer1 and
its plugins 1.28.6 -> 1.28.9, bluez 5.87 -> 5.88, ffmpeg, lcms2, SDL3, the
X.org libraries. Only `primary_tracks_forge()` (a GitHub or GitLab primary)
let a move through, so these locks stayed pinned.

Now a release that already counts as an `update` (same major,
`forge_proposal`) is applied whenever `primary_blocker()` finds the new
primary derivable from the current one:

- `swap_version()` replaces the locked version in `url`, `filename`,
  `sha256_url` and `signature_url`, and only as a whole number. It skips a
  match that follows a hex digit or another component, or runs on into one.
  A plain `replace` also rewrote a digest that contained `238` and turned
  `1.0.1` into `1.1.1`. `signature_url` was missing from that list until
  2026-11-06. cryptopp's bump to 2026.11.0 would have kept the 2026.10.0
  `.sig`, and `source_pipeline.py` would have rejected the new tarball. The
  `gpg_key` belongs to the project, not the release, and does not move.
- When a version or SHA-512 changes, `apply()` downloads the SHA-512 Fedora
  lookaside candidate and keeps it only if its digest matches; unavailable
  or mismatched candidates are dropped. An unchanged pin keeps its Fedora
  fallbacks, including md5 and legacy forms. Other mirrors get the version
  swapped.
- `apply()` pins the SHA-512 of whatever the derived URL serves, as for
  every bump. A URL that is not served fails as `skipped X: derived
  download <url>: HTTP Error 404`, naming the URL to fix. On 2026-11-06 that
  was hyphen 2.8.10 and linux-atm 2.5.2 (SourceForge), libao 1.2.2 (xiph),
  and python-pam 2.1.1 (not under the old `pypi.python.org/packages/source` path).

Three primaries are never derived from, and each prints its own `needs
review` reason so it can be fixed per package:

- **The primary is Fedora's lookaside.** The reason names the fix:
  `--package <name>` for an explicit forge or GNOME feed. For an Anitya feed
  or a fallback mirror, a hand re-pin. A primary is never pointed at Fedora,
  and `apply()` refuses one.
- **The primary does not carry its version**, e.g. a `latest` URL. The
  reason quotes the URL.
- **The primary is filed under a content hash**, e.g. PyPI's
  `files.pythonhosted.org/packages/38/61/<blake2b>/` (python-argcomplete).
  The next release lives under a hash nobody can predict, so re-pin it by hand.

Cross-major releases stay `review`, and `config/bump-review-only.txt` still
wins. grub2 was added to it with this change. Its Anitya feed makes every
2.x a same-major update, and the bootloader is boot chain. bluez,
wpa_supplicant and tailscale stay off the list: they flow as same-major
releases under the rolling policy.

### Re-pinning a primary by hand, at the locked version

Use this when a lock's `needs review` reason says the primary is Fedora's
lookaside, or is filed under a content hash. Re-pin once, without changing
the version; the daily run moves the lock from then on.

1. Find the project's canonical download for the **locked** version. Usually
   this is the spec's `Source0` with macros expanded. For PyPI, use the
   stable form `files.pythonhosted.org/packages/source/<l>/<name>/<sdist>`,
   which redirects to the hashed path and can be derived for the next
   version.
2. Stream it and compare its SHA-512 with the lock's `sha512`. Only an exact
   match is the same tarball. On a match, set `url` to it and put the old
   lookaside URL first in `fallback_urls`. Delete the package from
   `config/fedora-primary-sources.txt` (the ratchet only shrinks; validate
   fails if a non-Fedora primary is still listed). The file name, `sources`
   manifest and spec do not change.
3. If the bytes differ, stop. A re-pin that changes the digest is a new
   source, not a re-pin.
4. Check that `upstream_bump.py --package <name>` now proposes the next
   release as an update, and that the derived URL is served. Move the version
   in a separate commit, or let the daily run do it.

Done on 2026-11-06 with matching bytes: device-mapper-persistent-data (GitHub
archive), mozjs140 (ftp.mozilla.org), webkitgtk (webkitgtk.org), xmlrpc-c
(SourceForge), and python-argcomplete (the PyPI `source` form). All five then
proposed their next release.

Left stuck, with the reason:

- **Kept on the lookaside on purpose:** python-typing-inspection. The
  upstream PyPI `source` URL matches its bytes, but it is Canary's perturbed
  package. `tests/test_canary.py` requires every Canary source to stay on
  the lookaside, so a flaky upstream host cannot fail Canary.
- **The upstream bytes differ.**
  - enchant2: the GitHub release asset's regenerated autotools files differ
    from Fedora's copy.
  - noopenh264: Codeberg's regenerated archive has the same contents but a
    different gzip stream.
  - samba: Fedora recompresses upstream's `.tar.gz` as `.tar.xz`
    (`#/samba-....tar.xz` in `Source0`). The tar inside is identical.
  - Each needs a decision to re-lock new bytes, and samba also needs a
    recipe change.
- **No upstream equivalent:** xevd and xeve lock Fedora-generated `-free`
  tarballs (`*_gen_free_tarball.sh`).
- **libao 1.2.2 exists only as a git tag.** The tag archive has no
  `configure`, only `autogen.sh` and `configure.ac`. The recipe edits
  `configure` in `%prep` and runs `%configure` directly, so moving it needs
  autoreconf and its BuildRequires. Of the carried patches, the pulse
  latency fix is already in 1.2.2, while the CVE-2017-11548 diff and the
  nanosleep patch still apply. That is a recipe change for a reviewer, not
  a hand bump.

### Hand version moves (2026-11-06, 2026-11-25)

Each move is a separate commit with an upstream primary, a SHA-512 lock, and
the spec's `Version:` and `sources` changed together. Add a lookaside fallback
only after downloading it and checking that it serves the locked SHA-512.

- **When Rawhide already builds the target version**, re-import its recipe
  at the Koji-built commit (`tools/import_rawhide.py <pkg> --ref <commit>
  --replace`), delete the inert files, and lock the URL Rawhide's `Source0`
  names. Check that its SHA-512 equals Rawhide's `sources` line.
  - webkitgtk 2.53.91 -> 2.54.2: its `.asc` stays a bundled `sources`
    entry. The lock now carries `signature_url` and `gpg_key`
    (`packages/webkitgtk/webkitgtk-keys.gpg`), so `source_pipeline.py`
    verifies the signature too. gpg reports a good signature, notes that
    the key has expired, and exits 0.
  - hyphen 2.8.8 -> 2.8.10: the GitHub release asset.
  - python-pam 2.0.2 -> 2.1.1: Rawhide moved `Source0` to the GitHub tag
    archive, not the renamed `python_pam` sdist, and the lock follows the
    recipe.
- **Rawhide can mask a test that the factory may not.** Rawhide's hyphen
  2.8.10 appends `||:` to `make check` for a ppc64le failure, and
  `tools/validate.py` refuses that. Keep the suite fatal, with a comment, on
  top of the import. This factory builds no ppc64le.
- **When Fedora has retired the package** (linux-atm, `dead.package`), keep
  the factory recipe. Move `Version:` and `Source0` by hand with
  `upstream_bump.rewrite_spec()`/`rewrite_sources()`. Check that every
  patch applies with fuzz 0, and that the library `-version-info` (the
  soname) did not move. Retire `dist_bump` and its `rebuild_reason`.
- `webkitgtk`'s version-bound `.asc` still makes `check_bumpable()` refuse
  its next release, so each webkitgtk move stays a hand move like this one.
- **gnu-efi 3.0.18 -> 4.0.4.** Upstream moved from SourceForge to
  `github.com/ncroxon/gnu-efi` and attaches no release asset, so the
  payload is the tag archive
  (`.../archive/4.0.4/gnu-efi-4.0.4.tar.gz`), pinned like any other
  primary, and the recipe's provenance flips from a Rawhide import to
  `branch: upstream`. The release also rewrote the build: one top-level
  `make` now builds the library, the headers, the EFI runtime and the
  sample applications, `VERSION=` overrides the tree's own stale `4.0.3`
  in `gnu-efi.pc`, and upstream states the terms of each directory in its
  `LICENSE`, so the recipe installs those texts. Both carried patches go:
  `0049` is upstreamed (4.0.4 already passes `objcopy --output-target`)
  and `0048` was never applied.
- **gflags 2.2.2 -> 2.3.1.** The daily gate proposed this release and held
  it against run 44765133559: 2.3.1 changed `cmake/package.pc.in` from
  `bindir=${prefix}/...` to `bindir=${exec_prefix}/...`, so
  `gflags-fix_pkgconfig.patch` no longer applied and the build died in
  `%prep`. A hold blocks only that version, and the gate will not make a
  recipe change, so the fix is a hand move. Rawhide still builds 2.2.2, so
  the payload is the upstream tag archive; the patch was rebased onto the
  new template with its effect unchanged (the generated `.pc` keeps the
  absolute `libdir`). Upstream takes the soname from major.minor, so the
  move also turns `libgflags.so.2.2` into `libgflags.so.2.3`, and every
  minor release moves it again: gflags joins
  `config/bump-review-only.txt`. The tag archive still declares
  `PACKAGE_VERSION` 2.3.0, so `pkgconfig(gflags)` and `cmake(gflags)`
  report 2.3.0 and the library file is `libgflags.so.2.3.0`, while the RPM
  `Version:` is 2.3.1. At this move, checked against the published
  repository, glog is the only recipe whose binary requires the soname;
  librime and jpegxl are rebuilt by the build graph through their
  `gflags-devel` BuildRequires. Prove the move with
  `rebuild-rpms.yml` dispatched over
  `["gflags","glog","librime","jpegxl"]`; a fork pull request cannot
  dispatch that run, so a maintainer runs it on the pull request's Canary
  copy.

### Locks left without a feed

A successful daily run is not proof that every carried package was checked.
`plan()` reports each lock without a supported feed as a `note` saying
`not scanned for updates`; it does not guess a GNOME module during full scans.
These notes are not update proposals and never change a source lock. Review
notes, feed errors, review-only proposals and holds before claiming the set is
current. The final `no automatic update proposed` message describes only the
automatic proposals, not upstream freshness. To investigate an omitted lock,
follow the explicit-feed procedure above; an intentional compat or generated
pin should stay pinned rather than receive a guessed feed.

Left without a feed on purpose (2026-10-03): git snapshots (aribb24),
sources with no upstream release (color-filesystem, kde-filesystem,
kde-settings, kf5), generated sources whose `generate.input` the tool does
not read (gpm, intel-media-driver-free, python-pydantic-core), a compat pin (protobuf3), a prerelease lock that the
feed spells differently (ibus 1.5.35~beta2, Xwayland 26.0.99.901), and
versions that cannot be compared with the lock's (enca's revival fork,
libappindicator's Ubuntu snapshot, libisoburn and libisofs `.pl02`, mozc,
spandsp date snapshots, fxload `2008_10_13`, and Vulkan headers/loader, whose
tags mix spec `v1.4.365` with SDK `vulkan-sdk-1.4.350.0`).
- xorg-x11-font-utils' lock names the x11-utils release (7.5) while its
  payload is the bundled font-util tarball, so the two versions cannot be
  compared and the tool leaves it alone. Moving the bundled source is a hand
  move: `%global font_util` and the `Release:` counter change, the RPM
  `Version:` does not, and the lock's URL, file name and digest move with the
  tarball (font-util 1.4.1 -> 1.4.2 in 7.5-65).
- A `--package` dispatch that proposes a relock — a move that also shifts the
  primary URL — writes to `bump/upstream-sources-relock-<pkg>` instead of
  the daily branch and stays human-merged. Writing it to the daily branch
  would let the next scheduled create-pull-request run rebuild that branch
  from a non-relocking plan and force-update the relock commit away (#341).

## Carrying a base package ahead of Hummingbird

The remit is what Hummingbird does not ship, and `precedence` notes every
name both repositories provide. The one reason to carry a base package anyway
is a released upstream fix that a Utah image needs before Hummingbird ships
it. Import the recipe as usual, bump it to the release that carries the fix
(`tools/upstream_bump.py --package <name> --apply`; a GitHub release `url`
is its own feed, so the daily bump keeps it moving), and state in the pull
request the upstream change, the Hummingbird merge request that will make the
copy unnecessary, and the drop condition. When Hummingbird ships that
version, remove the recipe (see `docs/contributing.md`, "Removing a
package") instead of letting two builds of the same base package race.

`ostree` was carried this way: 2026.7 contains ostreedev/ostree#3690, without
which `ostree-finalize-staged` fails on Utah once systemd-gpt-auto-generator's
`/boot` automount has expired, and every staged update is dropped at shutdown
(projectbluefin/utah#1823, bootc-dev/bootc#2622). Hummingbird shipped 2026.4
then. The recipe was removed once Hummingbird published 2026.8
(projectbluefin/utah#1853).

## Tests must not pin versions

The bump tool rewrites the version inside non-Fedora fallback URLs. A test that
hard-codes a versioned URL (as `tests/test_xorg_source_fallbacks.py` once did)
fails on the next bump PR. Derive the expected URL from the lock's `filename`.
