---
name: build-failure-triage
description: >-
  Diagnose a failed package build in this factory's GitHub Actions rebuild
  matrix. Use when a rebuild job fails, when asked why a package did not
  build, or when deciding whether a failure belongs to this repository,
  to Fedora, or to the build environment.
---

# Build Failure Triage

This factory forks Rawhide recipes and builds them against Hummingbird. Most
failures are **not** what the last line of the log suggests. This skill exists
because several wrong conclusions were reached by reading too little of a log
and then acting on them.

## When to Use

A job in `rebuild-rpms.yml` or `build-stage.yml` failed, someone asks why a
package did not build, or a failure has to be attributed to this repository,
to Fedora, or to the build environment.

## When NOT to Use

- The run was **cancelled** by a later push, so it was superseded. Nothing
  broke. A single job cancelled at six hours is different: it hit GitHub's
  hosted-runner job limit (grpc in run 47435260838, #1416, cancelled after
  six hours in the offline build with `core_tests` on). Do not fix it by
  skipping tests. The offline step samples the last five lines of mock's
  `build.log` every minute in the Actions log, so a timed-out job can show
  whether it was compiling or running tests even when no artifact is uploaded.
  Use those samples before choosing a runner or test-policy change; they do not
  prove a particular test caused the timeout. Run 49051545638 (#1487) split
  grpc's time: about 4h40m compiling (`[N/14814]` lines), then more than 75
  minutes of serial `%check` that reached only `time_jump_test`. The fix was
  to run the test executables in parallel (`xargs -P %{_smp_build_ncpus}`, as
  upstream's `run_tests.py` does), not to skip any: every test still runs and
  any failure still fails the build. A recipe whose compile alone nears six
  hours needs a larger runner, which is a spend decision for a human.
- The job is `preflight`. It is `continue-on-error` and its output is a
  worklist, not a gate; a package it flags as unsatisfied may simply be built
  by a later wave.
- The failure is `prepare` reporting a wave with no job. The solved
  BuildRequires chain got deeper than `rebuild-rpms.yml`'s fourteen waves;
  add a wave, it is not a build failure.
- Nothing failed and the question is what the factory *should* do. That is
  `docs/architecture.md`, not this skill.

## Rule 0: read enough of the log

`get_job_logs` with a short `tail_lines` usually returns only rpm's summary and
the runner's cleanup, which is worthless. **Ask for 40-70 lines minimum.** The
real error is typically 20-60 lines above the summary.

Some jobs defeat tailing outright. A repository with git submodules emits a
couple of hundred lines of credential cleanup after the build, so on Utah a
125-line tail still had not reached the failure. When a tail comes back as
nothing but `git config --unset` noise, **do not keep guessing at the depth**:
ask for a deliberately large `tail_lines` (1000+) so the result exceeds the
tool's cap and spills to a file, then grep that file for `error:`,
`##[error]`, `No match for`, `nothing provides` and `Failed to`. Grepping a
spilled log is fast and certain; escalating the tail line by line is neither.

Two wrong calls were made this way: "Fedora 44 cannot satisfy GNOME 51's
BuildRequires" (it was a single missing package we build ourselves), and
"libratbag has no Fedora fix" (its actual failure had moved to a missing
D-Bus session). Both reversed once the full log was read.

Hermetic build progress only samples the last few lines of Mock's output.
When Ninja fails near the end of a parallel build, those samples can show
other link commands and omit the first `FAILED:` line entirely. Read
`build.log` from the failed package's check artifact and inspect the failing
target's full link line. In gRPC's fork Canary (run 53229316218), that line
showed system `libupb.a` together with gRPC's bundled upb libraries.
The archive came from shared libprotoc's exported CMake link interface.

### The job name in the run list is the chunk, not the package

A stage is split into chunks, so the Actions UI renders a failure as

```
rebuild6 (["gnome-desktop3", "libadwaita", ...]) / build (nautilus-python)
```

The name in the matrix brackets is the chunk's **first** package. The package
that failed is the one in the trailing `build (...)`. Issue #212 was filed as
"fix gnome-desktop3" from the bracketed name; gnome-desktop3 had built fine in
that very run and the failure was `nautilus-python`. Before triaging, confirm
which package it is:

```sh
gh api repos/projectbluefin/utah-packages/actions/runs/<run>/jobs --paginate \
  --jq '.jobs[] | select(.conclusion=="failure") | "\(.id)\t\(.name)"'
```

## Rule 1: confirm which build root ran

Every job prints this before `builddep`:

```
buildroot openssl: 3.5.7-2.fc44
```

`3.5.x` means `libcrypto.so.3` — the ABI Hummingbird has. If it ever reads
`4.x`, the root has regressed to Rawhide and the resulting RPMs will not
install on Hummingbird, whatever else the log says.

### The build root is not a mock root, despite appearances

`rebuild-rpms.yml` installs `mock` in every stage job and **never invokes it**.
The build is bare `rpmbuild -br` followed by `rpmbuild -ba` in a container that
hand-simulates a build root — the comments say so: *"mirroring Hummingbird
mock.cfg"*, *"mock defines USER in its build root; a bare container does not"*.

Consequences when triaging:

- A failure that looks like a mock configuration problem is not one. There is
  no `/var/lib/mock`, no clean root per build, and no hermetic mode.
- The root is not reset between packages in a matrix job, so contamination
  from an earlier step is possible in a way mock would prevent.
- Anything upstream documents as "mock sets this" is unset here unless the
  workflow sets it by hand. `USER` was one such gap and was patched
  individually; assume there are others rather than that the list is complete.

Moving to real mock is agreed but unbuilt — see *Agreed direction* in
[`docs/architecture.md`](../../../docs/architecture.md). Until it lands, read
the workflow, not mock's documentation.

## Rule 2: check the commit is current

Check-run events arrive for superseded commits. Compare the event's
`head_sha` against the PR's current head before spending time on it. A run whose conclusion is `cancelled` was superseded by a later push, not broken.

### A branch's own published image shadows `latest`

`rebuild-rpms.yml` resolves the factory image per ref: a branch reads its
own published image first and only falls back to `latest` when no branch
image exists. Once a branch has published anything, its later builds never
see packages that merged to `main` afterwards. The symptom is `No match for
argument` on a factory package you just watched publish from `main`
(gtkmm4.0 vs glibmm2.68, October 2026). The branch image digest is printed
in the run log (`<branch> -> ghcr.io/...@sha256:...`); a digest older than
the `main` publish you depend on confirms it. Fix by merging the recipe to
`main`, whose builds read `latest` only — not by rebuilding the branch.

## Rule 3: on a showstopper, kill the runs that cannot pass

A showstopper is a failure that every in-flight job will hit for the same
reason: a bad repository or key, a broken build root, a missing package early
in the ordering. It is not one package failing on its own.

When you identify one, **cancel the runs you already know will not build**,
before writing the fix. Do not let them finish "just in case". Utah's four
image variants each spend roughly twenty minutes reaching an identical GPG
failure; three of them were still grinding toward it when the cause was
already known and understood.

What to cancel:

- Every remaining job in the run whose failure you just diagnosed, when the
  cause is shared rather than package-specific.
- Any run on a commit that later pushes have superseded.

This matters more here than in most repositories because `rebuild-rpms.yml`
sets `cancel-in-progress: false` deliberately, so that a long staged build is
not thrown away by an unrelated push. The cost of that choice is that a doomed
run holds the concurrency group and newer runs queue behind it — and GitHub
keeps only one *pending* run per group, so intermediate ones are dropped. A
stale run left alone does not just waste its own time; it delays the run that
would have answered the question.

Cancelling is not the same as re-running. Never push an empty commit or close
and reopen a PR to kick CI.

## Rule 4: an artifact that uploaded is not an artifact that contains anything

Two separate bugs in this workflow were both a non-recursive glob standing in
for a recursive one, and both were silent for many runs.

`rpmbuild --define "_rpmdir /work/result"` writes to `/work/result/<arch>/`,
not `/work/result/`. `download-artifact` likewise unpacks an artifact under the
common parent of its upload globs. A `*.rpm` pattern misses both; only
`**/*.rpm` matches.

Neither failed loudly. The upload's `if-no-files-found: error` stayed quiet
because the same artifact carries `work/reports/*.json`, so one file always
matched. pango built five RPMs and uploaded a 397-byte artifact containing one
JSON file, and the job went green.

When a later stage cannot see what an earlier stage built, check in this order:

1. Did the earlier job actually write RPMs? Its log ends with `Wrote:` lines
   naming full paths -- read the directory in them.
2. What did the upload say? `With the provided path, there will be N file(s)
   uploaded` is the number that matters, not the step's green tick.
3. What is the artifact's size? A few hundred bytes means metadata only.
4. Only then look at the consuming side.

## Classifying the failure

| What the log shows | What it means | What to do |
| --- | --- | --- |
| `Installed (but unpackaged) file(s) found` for `/lib/firmware/pca200e*` and `sba200e_ecd.bin2` | Regenerating linux-atm 2.5.2's makefiles enables an upstream firmware install hook; the recipe does not include these blobs in its file list (run 43978906232). | Remove the three unlisted blobs from the buildroot after installation to retain the recipe's existing payload; do not disable RPM's unpackaged-file check. |
| `No match for argument: <pkg>` where `<pkg>` is in `config/upstream-sources.json` | Build ordering: the graph did not see this edge, so the provider was not in an earlier wave. Usually a `%generate_buildrequires` requirement, which rpmspec cannot see, or a spec rpmspec failed to parse (`spec not parsed` warning in `prepare`). `Failed to resolve the transaction` with `No match for argument: pkgconfig(...)` for a recipe imported on the same branch (libgedit-gtksourceview on libgedit-amtk and libgedit-gfls, #554) was this too: generated provides came only from the published repository, so an unpublished provider had no edge. `tools/extract_buildrequires.sh` now reads `pkgconfig()` from `.pc` paths in `%files`; a glob such as `pkgconfig/*.pc` still yields nothing until the provider is published. A `python3dist(<dist>)` requirement on a `python-<dist>` package imported alongside its factory library (python-boto3 on python-botocore, #956) is the same: rpmspec does not list the generated provide, so derive it from the recipe name in `tools/build_graph.py`, exactly as `pkgconfig()` is read from `%files` | Check the `build-graph` artifact for both packages. A missing generated edge is a `tools/build_graph.py` gap; do not paper over it with a `stage`, which only orders cycle members |
| `Found X but need: '>= Y'` where the package is one of ours | Same — ordering, not a missing dependency | As above |
| `Failed to resolve the transaction`, naming a Fedora package that a same-stage recipe BuildRequires and an earlier stage's output in the same chain | Ordering again, with no `No match` line to give it away. The earlier stage's RPM is excluded from Fedora by name and pins a soname (ICU is the recurring one), so Fedora's copy of the *same-stage* package can no longer install | Raise the consumer's `stage` above the package it BuildRequires, and add the pair to `tests/test_icu_staging.py` |
| A consumer of `protobuf-devel` builds against `protobuf3-devel-3.19.6` (lock lists `protobuf3-*`), and a later package fails against it -- evolution-data-server's `libphonenumber cannot be used` (run 44224171778) | `protobuf3` also provides `protobuf-devel` and `protobuf-compiler`. When a full rebuild puts both protobuf builds in the earlier-stage repository, dnf can pick the 3.19.6 one for an unversioned requirement. Incremental runs read both from the factory and happened to pick 33.x | Version the requirement in each consumer that needs the current protobuf: `protobuf-devel >= 6.37`, `protobuf-compiler >= 37`, `pkgconfig(protobuf) >= 37` (the C++ packages carry a leading `6.`). The current protobuf is Hummingbird's since #1136. Leave criu and mozc, which want 3.19.6 |
| `No match for argument: <pkg>` where `<pkg>` is a Fedora package | Genuine gap: Fedora predates what the source needs | Import and pin it, like `wayland-protocols` and `accountsservice` |
| `The system library ... required by crate ...-sys was not found` in `%build`, on a recipe built with `%bcond bundled_rust_deps 1` | Fedora's recipe gets that library's `-devel` package indirectly: `%cargo_generate_buildrequires` installs the `rust-<name>-sys-devel` crate RPM, which requires the `pkgconfig(<module>)`. Vendoring the crates skips the generator, so the dependency vanishes from the recipe. gst-thumbnailers lost `gstreamer-video-1.0` this way in run 43630433541 (#1000) | Add an explicit `BuildRequires: pkgconfig(<module>)` for every `-sys` crate in the release's `Cargo.lock` that links a system library, not just the one in the log: cargo stops at the first failure. Leave out target-only crates such as `windows-sys`, `js-sys` and `web-sys` |
| Error inside `/usr/share/cargo/registry/...` or another Fedora-packaged dependency | Fedora packaging bug | Verify it affects more than one Fedora release before calling it release-specific. Do not work around it in the spec |
| `Failed to resolve the transaction` on a Fedora `-devel` for an optional plugin -- `opencv-devel` (frei0r-plugins), `wireshark-devel` (libvirt) -- whose chain ends in a library the factory rebuilds (openapv, ICU 77, FFmpeg, VTK, Qt private API), and fails differently run to run (runs 43823428407, 44010051148, 44224171778) | The stack (OpenCV, Wireshark) comes only from Fedora, so the plugin subpackage could never install on Utah anyway, and its BuildRequires breaks whenever the factory rebuilds something under it | Turn the plugin off in the recipe with a `# Utah:` comment (`%bcond opencv 0` plus `-DWITHOUT_OPENCV=ON`; `with_wireshark 0`). Do not import the whole Fedora stack to keep a plugin nothing can install |
| `lock resolve failed ... (last exit 30)` with `qt6-linguist ... from fedora requires qt6-qtbase = ...` and `package qt6-qtbase-... from fedora is filtered out by exclude filtering` (appstream, utah-packages#1538) | AppStream's Fedora recipe BuildRequires `qt6-linguist`, but 1.1.3 builds its Qt bindings with Qt6Core alone and never invokes `lrelease` or `lupdate`. The unused tool resolves to Fedora's `qt6-qttools`, whose exact `qt6-qtbase` pin cannot be satisfied because Hummingbird's `qt6-qtbase` wins and Fedora's is excluded | Confirm the pinned source does not call `lrelease`/`lupdate` and drop the unused BuildRequires with a `# Utah:` comment, keeping Qt6Core and the Qt subpackages enabled. Do not disable the Qt bindings to work around it |
| `lock resolve failed ... (last exit 30)` with `kf6-kguiaddons ... from updates requires libQt6Core.so.6(Qt_6.11_PRIVATE_API)` and `cannot install both qt6-qtbase-6.12...` (pinentry, run 50484666346, utah-packages#1568) | Hummingbird moved `qt6-qtbase` to 6.12; Fedora's KF6 frameworks still link Qt 6.11's private API, so any Fedora `kf6-*-devel` the factory does not rebuild is uninstallable. Pinentry asks for `KF6GuiAddons` and `KF6WindowSystem` only behind `%bcond kf6`, and its `configure.ac` treats both as optional (Caps Lock hint, Wayland window parenting) | Turn the bcond off with a `# Utah:` comment (`%bcond kf6 0`), keeping `pinentry-qt` itself. Rebuilding the KF6 frameworks for one optional hint is out of proportion; revisit if the factory starts building them |
| A package fails on the hermetic lane (`Build offline from the lock`) but built on the container lane | The clean mock root lacks something the hand-built container root supplies: a running service, a staged sysusers entry, working loopback (`tools/hermetic_build.sh` brings `lo` up in its network namespace because git's HTTP tests serve on 127.0.0.1). Read `lock-s<N>-<pkg>`: the lock says exactly what the root contained | Fix the recipe or give the root what the test needs in `tools/mock_config.py`. Only if neither is possible, add `"build_lane": "container"` with a `build_lane_reason` naming the gap. **Never** skip the test |
| The build step fails with `Failed to download metadata` for Fedora `updates` and `Curl error (28)` immediately after a cache miss, before any lock fetch output | Both phases check for the required tools in separate containers. In run 51900758766 (#1670), tslib resolved its lock successfully, then dnf timed out on the Fedora metalink during the second setup | Check `tool install retry` in the job log. A repeated timeout leaves `tool install` in `infra-failure`. The package build has yet to start |
| `N to download, M already local` then a `urllib3` `ProtocolError` (`IncompleteRead`, `Connection reset by peer`), no `Start: rpmbuild` after it; or the lock phase spends minutes in `Generating the buildroot lockfile` and ends `Command failed: ... dnf5 ... repoquery -q --location ...` with no dnf error text | The hermetic lane's lock and fetch steps -- `mock --calculate-build-dependencies` writing the lock, and `mock-hermetic-repo` fetching the 200-300 RPMs it names -- lost the connection to Hummingbird's repository. Nothing in the package ran. mdadm, setxkbmap (fetch) and dmidecode (lock) went down this way in run 36286494799 (#287) | Not the package. `tools/hermetic_build.sh` retries each online step (`HERMETIC_NET_ATTEMPTS`, default 4) and cleans the half-fetched result between attempts; the `::warning ... retry` lines say how many it took. Fetch retries send Fedora URLs through `download.fedoraproject.org`, so a dead mirror the metalink picked is skipped; never add a hard-coded mirror list. Four failures in a row is an outage or a wrong URL in the lock, not a flake: check the repository, do not raise the count |
| All lock-fetch attempts fail with `ConnectionError`/`Connection refused` against the *same* mirror host, and the URLs in the error keep that host's path layout (e.g. `mirror.dst.ca/fedora-linux/fedora/linux/...`) | The metalink picked a dead mirror and `redirect_fedora_urls` did not recognize the mirror's URL layout, so every retry re-fetched the dead host instead of `download.fedoraproject.org`. Run 48662266208 lost speexdsp and friends this way (#1467); the layout regex now covers any `.../fedora/linux/` path | Not the packages. If a retry storm names one dead mirror repeatedly, check `FEDORA_PATH` in `tools/hermetic_build.sh` matches the mirror's URL prefix and widen it; never add a mirror list |
| `Lock the build root from its BuildRequires (hermetic)` fails with `Curl error (28): Timeout was reached ... Operation too slow. Less than 1000 bytes/sec` and `Cannot download Packages/... All mirrors were tried`, `lock resolve failed 3 times`, in many jobs across later waves, each naming different core RPMs (bash, gawk, srpm-macros) | Hummingbird's CDN (`packages.redhat.com`) stalled for the whole lock window. dnf aborts a download below 1000 B/s for 30 s, so all three attempts fail. Dependents run and fail at their own lock step instead of being skipped, which separates this from a cascade. Run 39898013739 lost 23 packages this way (gnome-shell, mutter, gjs, ffmpeg, cups-filters and more) between 11:06 and 12:08 UTC; it hit hard because the gtk4 4.24.1 bump rebuilt about 100 packages. The tracking issue then closed on a later three-package dispatch, while the image's `failed` state still named 20 | Not the packages. Check that `packages.redhat.com` answers, then dispatch `rebuild-rpms.yml` on `main` with `packages` empty: an empty dispatch retries every name in the published `failed` state. Before calling a "Factory: packages failing on main" issue done, read the `failed` map in the image label (`tools/package_index.py` prints it as `totals.failing`), not just the last run's report |
| `error: File not found: .../BUILDROOT/<path>` on the hermetic lane for a file the recipe lists and the container lane used to ship | The build installs that file only when the build root already has something -- v4l-utils' meson installs its udevd drop-in only if `systemd-udevd.service` in the root carries `SystemCallFilter`, and a mock root has no `systemd-udev`. The container root happened to; the lock says what the mock root did. Fedora's mock root matches ours, which is why Fedora's spec never listed the file | Install the file explicitly in the recipe when the target needs it (v4l-utils: `install -Dpm 0644` in the install section), so the file list stops depending on the build root. Do not add the missing package as a BuildRequires just to steer a probe, and do not drop the file if consumers need it |
| `pass1 / preflight` red at `Resolve BuildRequires`, the install of `dnf-plugins-core rpm-build @buildsys-build` ending `>>> Interrupted` on every remaining download and `Cannot download Packages/... All mirrors were tried`, a different RPM each run, on many PRs and on main | Hummingbird's CDN dropping downloads, hitting preflight's install before any recipe is read. Ten open PRs went red this way on 2026-11-16 (#1170) | Not the PRs. Preflight retries that install three times; if all three fail, the CDN is down for the window: re-run the job later, do not touch the PRs |
| `are you running as root?` or `Cannot run ... tests as root` on the hermetic lane | mock was run as root, so the build ran as root | `tools/hermetic_build.sh` runs mock as `mockbuilder`; a change that drops the `runuser` brings this back |
| An issue *Utah install set: <pkg> does not resolve*, or a `Utah cannot install` warning on `publish` | Something Utah installs does not resolve against the published factory plus Hummingbird. The issue quotes dnf's problem line, e.g. `xdg-desktop-portal … requires libfuse3.so.4()(64bit), but none of the providers can be installed` | Follow the named requirement to the package that should provide it, and fix that package; the issue closes itself on the first run in which it resolves. The check is advisory by design and does not block publication |
| `flaky %check retry` warning, then `flaky %check` (passed on retry) | `build-stage.yml` reran the whole build once after a `%check` failure, and the second attempt passed. The first attempt's logs are in the `check-s<N>-<pkg>` evidence only if the retry also failed; otherwise they are in the job log | A flaky test, not a fixed one. Open an issue naming the test; do not rely on the retry for a test that fails most runs. A `%check` that fails twice fails the package as before |
| `Bad exit status ... (%check)` needing a bus, display or device | The container lacks a service the test needs | Give the container the service. **Never** skip or disable the test |
| One test `killed by signal 14 SIGALRM`, no output, at the same second on every run | The test armed its own `alarm(N)` and hung inside it | A hang, not slowness. Prove it by serializing `%check` before theorising about starvation, then root-cause the hang. Raising the alarm only moves the deadline |
| rpmbuild exit **11**, `*.buildreqs.nosrc.rpm` written | Dynamic BuildRequires (`%generate_buildrequires`, all Rust packages) | Install what the generated SRPM declares, then retry, bounded |
| `undefined: json.SkipFunc` in vendored `go-json-experiment/json` | Go toolchain's experimental `encoding/json/v2` API drift vs vendored shim | Export `GOEXPERIMENT=nojsonv2` in `%build` to use vendored implementation |
| Go `%check` passes on GitHub-hosted runners but fails inside CPU-limited Konflux pods with `GOMAXPROCS` != `runtime.NumCPU()` (containerd `TestRuntimeWithNonEmptyMaxEnvProcs` in `pkg/shim/shim_test.go`, #1539) | Go 1.25+ (`golang1.27` in Hummingbird) defaults `runtime.GOMAXPROCS(0)` to the Linux cgroup CPU quota (`containermaxprocs=1`) while `runtime.NumCPU()` still returns the host core count. GitHub-hosted runners run without a cgroup CPU quota, whereas Konflux pods cap `limits.cpu` below the node core count | Patch the test to assert against the pre-call `runtime.GOMAXPROCS(0)` value (nudging away from any fallback value such as `2` so the assertion stays meaningful) rather than `runtime.NumCPU()`. **Never** skip the test or weaken `%check` |
| Go `%check` fails on Konflux with `TestSetPositiveOomScoreAdjustment` reading 985 instead of 123 (containerd `pkg/sys`) | Raising `oom_score_adj` needs no privilege, lowering it does. A Kubernetes build container can already run at 985, so the test's 123 is refused, and `SetOOMScore` ignores the refusal when unprivileged | Patch the test to raise the value it inherited instead of setting a fixed one. **Never** skip it |
| Build step OOMKilled (exit 137) inside a memory-limited container or pod at its configured limit, while the same recipe builds on a GitHub-hosted runner (webkitgtk, #1552, and highway, #1550, on Konflux at 32 Gi) | RPM's `%limit_build` macro reads `/proc/meminfo`, which in a container reports the host's total memory rather than the pod/cgroup limit, so `%limit_build -m 3072` leaves far more parallel compile jobs than the pod can hold | Cap the recipe explicitly with `%global _smp_build_ncpus 4` (or another job count sized to the pod) rather than raising a global pod limit blindly; keep `%limit_build` for hosts with less memory, where it can only lower the count further. Pin multi-GB phases such as debuginfo extraction separately (`_find_debuginfo_opts -j1`): at Fedora's 32 GB per job a 32 Gi pod holds only one |
| ``error: specification `<crate>` is ambiguous`` from `cargo build --package <crate>` in `%build` (glycin 2.2.2, `glycin-image-rs`) | A vendored crates.io dependency has the same name and version as a workspace member, so the bare name matches both | Patch the build to pass the member as a package ID with its path, `path+file://<source>/<member>`. Do not drop the vendored copy: another crate depends on it |
| grpc's `src/core/ext/upb-gen/*.upb_minitable.c` fails with `incompatible pointer types initializing 'const struct upb_MiniTableField *'`, or `upb/reflection/def.hpp` is missing | grpc's checked-in upb code only matches the upb it was generated for. protobuf 37 changed `struct upb_MiniTable` and dropped `def.hpp`, so a system upb from another protobuf release cannot compile it (#1136) | Build grpc with its own `third_party/upb` and `third_party/utf8_range`. Do not restore Fedora's use-system-upb patch on a re-import unless the two versions match |
| `ImportError` for `google.protobuf.runtime_version` (or a similar `protobuf` name) inside a package that regenerates its protobuf bindings at build time | The factory pins an old protobuf **runtime** (`python3-protobuf3-3.19.6`) but ships a new **protoc** (`protobuf-compiler` 6.x). `protoc` 6.x regenerates the `.py` bindings from the `.proto` into code using `runtime_version`/`builder` that the pinned 3.19.6 runtime cannot import. criu's `lib/pycriu/rpc_pb2.py` failed this way (utah-packages#983) | Do not bump the factory protobuf pin (it is factory-wide and ripples across every package that imports protobuf), and do not strip `runtime_version`/`builder` from the shipped file (that silently breaks serialization at runtime). Ship the file regenerated by the *pinned* protoc (from the pinned `protoc` wheel) as a `Source`, and patch the build to copy it into place instead of regenerating it, passing the path on the make line |
| `sphinxygen ... read_typedef` `AssertionError` (`assert target_text[-2:] == "(*"`) in `%build`, on a drobilla library that builds Sphinx docs (zix, serd, sratom, lilv) | Doxygen 1.18 in the build root closes a function-pointer typedef inside `<type>` (`void *(*)`, argsstring `(args)`); sphinxygen 1.0.12, the newest release, still expects `void *(*` and `)(args)`. Rawhide pairs the same two versions. zix, serd and lilv failed this way in run 41383080340 (#872) | Build without the Sphinx API reference: `%bcond docs 0`, its doc BuildRequires, doc `%install` steps and `%files` entries under `%if %{with docs}`, and `-Ddocs=disabled`. Man pages are a separate option and still ship. Turn the bcond back on once a sphinxygen that reads the 1.18 form is in the root; a Rawhide re-import restores the docs and must keep them off until then |
| `<tool>: command not found` in `%check` (or `%build`) for a tool the recipe never BuildRequires -- cldr-emoji-annotation's `xmllint`, run 45319471835 (#1293) | Fedora's own recipe relies on the tool arriving indirectly in Fedora's build root. The hermetic mock root is resolved only from the recipe's BuildRequires, so it is not there. The `check-s<N>-<pkg>` artifact's `build.log` names the command; the job log only says `failed in %check` | Add `BuildRequires: /usr/bin/<tool>` with a `# Utah:` comment, as gnome-app-list and mobile-broadband-provider-info do for `xmllint`. A file path survives Hummingbird moving the binary between subpackages. **Never** drop the check |
| `all source URLs failed:` with a timeout or 404 during source fetch (sratom on `download.drobilla.net`, run 45319471835, #1293) | No configured URL served the archive. Check the per-URL errors and other locks on the same host: lilv and sord shared sratom's gap. Fedora's lookaside URLs for libXfixes 6.0.2 and libxkbfile 1.2.0 returned 404 during the freedesktop.org outage (run 50484666346, #1568) | Download the exact locked archive from Fedora's lookaside cache if it carries the file, or from an independent upstream mirror (e.g. `www.x.org` for `xorg.freedesktop.org`). Compare the download's SHA-512 to the existing lock before adding the URL to `fallback_urls`. Keep the primary and digest unchanged when fixing only the backup. See [Dead upstream hosts](../../../docs/skills/supply-chain-provenance.md#dead-upstream-hosts-releasespagureorg) |
| `nothing provides requested (python3dist(protobuf) >= 6...)` at the lock step (grpc, run 45319471835, #1293; every run through 47028634699, #1381) | The only Python protobuf runtime in the root is the factory's `python3-protobuf3` 3.19.6 (Fedora 44 ships the same). Hummingbird ships no `python3-protobuf` at all, only the C++ `protobuf-*` packages, so retiring the factory protobuf for Hummingbird's (#1136) does not supply one. grpc's Python bindings need 6.x, and so does every `googleapis-common-protos` new enough to accept 6.x | Do not move the runtime for one consumer: that moves the factory-wide pin the `ImportError` row above says not to move, needs `python-protobuf` and `python-googleapis-common-protos` imports, and breaks criu's pycriu bindings. Build without the Python side behind a `# Utah:` bcond (grpc: `%bcond python 0`), as with an optional plugin. Gate the Python BuildRequires, subpackages, `%build`/`%install` steps and Python `%check` suites on it, and check what the C/C++ `%check` still needs from Python: grpc's port server imports `six`, which only the Python test dependencies used to pull in |
| `./autotools: No such file or directory` in `%build` (linux-atm, utah-packages#1184) | Upstream ships an `autotools` bootstrap script (libtoolize, aclocal, autoconf, autoheader, automake --force-missing --add-missing --copy), but the SourceForge 2.5.2 release the factory downloads is a stale pre-generated snapshot that omits it, so `./autotools` fails. Deleting the line is wrong too: `%autosetup` drops `zntune`/`ilmidiag` from `Makefile.am` while the shipped pre-generated `Makefile.in` still lists them, and `zntune.c` uses the `ZATM_SETPOOL`/`ZATM_GETPOOL` ioctls removed in kernel 5.19, so a plain `%configure` against the shipped files still builds them and fails. Regeneration is required, not optional. | Replace `./autotools` with `autoreconf -fi`, which runs the same steps the shipped script does. It regenerates `configure` and the per-directory `Makefile.in` from the patched `Makefile.am`, dropping the stale targets — the factory's own convention (ppp uses `autoreconf -fi`). Confirm the tarball actually lacks the script first; some upstreams ship a working one. |
| `fg: no job control` immediately after a literal `%setup` in `%build` (linux-atm, run 43962023530) | RPM expands macros inside spec comments: a comment mentioning `%autosetup` injected its multi-line expansion into the build script, where the unexpanded `%setup` ran as a shell job command. | Remove the macro from the comment or escape its percent sign as `%%`; inspect the parsed spec, not just the source. |
| `make: *** [Makefile:N: doc/<page>.3] Error 1` with no message from `xmlto`, in `%build` under `-j` (libieee1284, run 44224171778) | `Makefile.am` gives every man page one rule, `$(man3_MANS): doc/interface.xml`, whose single `xmlto man` writes all of them. Under `-j`, make runs that recipe once per page, the copies overwrite each other's output, and one exits 1 silently. Passes or fails with scheduling. | Make one page serially before `%make_build` (`make doc/libieee1284.3`); the rest are then up to date. Do not drop `%make_build` to serial for the whole build. |
| `Compatibility with CMake < 3.5 has been removed from CMake` at `cmake_minimum_required` in `%build` | The build root's CMake is 4.x, which rejects a project whose minimum is below 3.5. Old upstreams that never raised it fail before compiling anything; ydotool (minimum 3.4) failed this way in run 43639711441 (#1000). The same root's `%cmake` passes `-G Ninja`, so a recipe that follows `%cmake` with a hand-written `make -C %{_vpath_builddir}` fails next, with no Makefile to run | Add `-DCMAKE_POLICY_VERSION_MINIMUM=3.5` to the recipe's `%cmake` line, as freeglut, libebur128 and libvncserver do, and build with `%cmake_build` rather than `make`, so the recipe follows whichever generator `%cmake` chose. Do not patch upstream's `CMakeLists.txt` for this |
| `Hunk #N FAILED` in `%prep` with `--fuzz=0`, on a patch `git apply --check` accepts | The patch's hunk has fewer trailing than leading context lines (or the reverse), so GNU patch anchors it to the end (or start) of the file. Hand-trimmed copies of Fedora's patches in cryfs and pyscard did this (#872). On the hermetic lane it can surface only as `lock resolve failed 3 times (last exit 10)` after `rpmbuild -br ... Command failed`, with no download error: `-br` runs `%prep` | Restore the patch byte-for-byte from the dist-git commit in `.hummingbird-upstream.json`, and dry-run it with GNU `patch -p1 --fuzz=0 --dry-run` against the locked tarball. Never rewrite an imported patch by hand |
| The bump gate's hermetic build of a package with a carried patch fails within seconds, the job log ends at `ERROR: Command failed` with no `Hunk` line, and `bump-holds.json` gains a hold for that package at release after release (flex 2.6.4 -> 2.7.x, run 52474278976) | The patch no longer applies in `%prep`, often because the new release already has it. The reason is only in `build.log` inside the `gate-check-s0-<name>` artifact (flex: `1 out of 1 hunk FAILED -- saving rejects to file configure.ac.rej`). The bump tool changes versions, not patches, so each release is held in turn | Follow the carried-patch entry in [`upstream-version-bumps.md`](../../../docs/skills/upstream-version-bumps.md#when-a-bumped-recipe-fails), which starts with `patch -p1 -R --dry-run`. A failed reverse apply does not rule out an upstreamed patch: flex's fails because the lines around it moved, so read the new source too. If it is upstream, drop the patch and move the version in one pull request (`tools/upstream_bump.py --package <name> --apply` also clears the hold), and compare Fedora's current spec for new `%files` entries |
| `File must begin with "/": %{_udevdir}/...` in `%files` | `systemd-rpm-macros` defines `%{_udevrulesdir}` and `%{_udevhwdbdir}` but no `%{_udevdir}`, so the macro stays literal | Spell the path `%{_prefix}/lib/udev/...`, as prefixdevname does (#872) |
| `fatal error: openssl/engine.h: No such file or directory` in `%build`, or `Installed (but unpackaged) file(s) found` under `%{_libdir}/engines-3/` (openssl-pkcs11, run 44224171778) | The Rawhide recipe targets OpenSSL 4, which has no ENGINE API, so it neither BuildRequires the engine headers nor lists an engine. Hummingbird has OpenSSL 3.5: the source builds its ENGINE too, and Hummingbird ships `openssl/engine.h` only in `openssl-devel-engine` | Add `BuildRequires: openssl-devel-engine` and list the engine as the Fedora 44 branch of the recipe does. Check the matching Fedora release branch before writing anything new |
| `/usr/include/pcre2.h:... error: expected declaration specifiers or '...' before 'cur_term'` on `PCRE2_TYPES_STRUCTURES_AND_FUNCTIONS` in `%build` (zsh `Src/Modules/pcre.c`, run 50721243499, #1577) | PCRE2 10.50 added parameter names to `pcre2.h` (`newline` in `pcre2_get_newline` and `pcre2_set_newline`). When a C file includes ncurses `<term.h>` before `<pcre2.h>`, `<term.h>`'s `#define newline` macro expands to `cur_term` inside the prototypes | `#undef newline` immediately before `#include <pcre2.h>` (for zsh, upstream commit `3702a0ff84`, zsh-workers 55380), keeping PCRE2 support enabled; do not drop `--enable-pcre` |
| `Transaction failed: Rpm transaction failed.` then `file ... from install of <new-pkg> conflicts with file from package <old-pkg>`, both from Hummingbird, same version, different release | Hummingbird moved a file to a newly split package without `Obsoletes`/`Conflicts`. The root already holds the pre-split owner, builddep asks only for the new one, dnf never upgrades the old one, and rpm refuses. libxml2 -> libxml2-16 at 2.15.4-1.1 took out 14 packages at once in run 36032253217 | A showstopper, not a package bug: every recipe reaching that library fails. Add the old name to the `for split in ...` upgrade loop in both containers of `build-stage.yml`, so it moves to the split release (pulling the new package) before builddep. Report the missing `Obsoletes` to Hummingbird |
| Exit **125**, `manifest unknown` | A container image digest was pruned upstream (quay.io repushes `latest` and prunes old digests, several times a day for `fedora:44`) | For the build root: nothing. `prepare` pulls it once by tag and shares it as an artifact (`f1f1e4e`); a per-job registry pull is the bug, and `tests/test_buildroot_sharing.py` rejects it. For any other image still pulled by digest in a job, repin, and note that three repins died in five days before the build root moved to the shared artifact |
| Exit **125**, log under ~1 KB (transient) | `docker run` failed before the build; infrastructure | Not the package. Re-run once at most |
| `Signature verification failed` after a clean download | The repo's `gpgkey` is a multi-key bundle and one key in it fails to import | Point `gpgkey` at the single release key. Verify its fingerprint against the one the failing transaction named. **Keep `gpgcheck=1`** |
| `Import of the key didn't help, wrong key?` for a Fedora or Hummingbird package, or `cannot open file: ... RPM-GPG-KEY-...` in a lock resolve | Those repos verify signatures against `config/keys/`. Either a key rotated (Fedora branched, Hummingbird added a signing key: its RPMs carry a v4 signature from Red Hat release key 2 and a v6 one from release key 4, and dnf5 needs every one trusted), or a mock caller did not install `config/keys/` into `/etc/pki/mock` | `rpmkeys --dbpath "$(mktemp -d)" --checksig -v <rpm>` names every signature and key. Pin a new key per `docs/skills/supply-chain-provenance.md`; for the file error, install the keys as `hermetic_build.sh` does. **Keep `gpgcheck=1`** |
| `wrong key?` on a third-party repo whose content the build does not need | A repo signed by a key the image does not trust | Disable that repo for the build |
| A package is listed in *Factory: packages failing on main*, or a `package not published` error on the `report` job | It failed this run (build, or lost precedence) and consumers still get its previous build, or nothing if it never built. The other packages published | Triage it like any build failure. It stays in the issue until a run builds it; the issue closes itself on the first run with no failures. A `Not published.` line means the Hummingbird-only transaction refused the whole candidate: fix that first, since nothing moves until it resolves |
| `nothing provides <dep> needed by <pkg> from factory` in `publish`'s Hummingbird-only transaction, where `<dep>` is a subpackage of a factory recipe that has never published (gdm's `Requires: pam_oo7` while oo7 failed on missing `crate()` providers, run 44010051148) | A recipe was changed to require a sibling's output before that sibling ever built. The gate refuses the whole candidate, so every package the run built waits, including ones unrelated to the change; re-running cannot help, and neither the mirror nor the package server is the cause even when the same run also shows timeouts | Make the provider build first, or let the consumer accept the provider that is already published as a rich dependency, `Requires: (pam_oo7 or gnome-keyring-pam)`, until it does. Before adding a `Requires` on a factory subpackage, check it is in the published repodata, not only in `packages/` |
| `cosign verify` fails in `publish`'s "Verify and seed repository" step | The image at `:latest` (or the branch tag) is not signed by this workflow's own keyless OIDC identity -- either GHCR served a tampered image, or the certificate-identity ref (`refs/heads/main` for `latest`, the branch ref otherwise) no longer matches how `Sign the published image` signs | **Do not weaken or drop the check to unblock a run.** Confirm who/what pushed to the GHCR package outside this workflow; if the identity itself is wrong, fix the `--certificate-identity` construction, not the fact that it is enforced |

### An optional backend can add unavailable build requirements

When `builddep` reports missing libraries, check whether the recipe requires
them only for an optional upstream backend. Verify the backend's Meson or
CMake option in the pinned source and check whether any in-repository consumer
needs that backend. If it is unused and its dependencies are absent from the
pinned build root, disable it with a repository-specific bcond. Gate its
BuildRequires, subpackage, recommendation, and backend-only files together;
do not leave package metadata for files the disabled feature will not produce.

Weston 16.0.2 is one example: its optional VNC backend requires both `libaml`
and `neatvnc`, and upstream explicitly supports `-Dbackend-vnc=false`. The
Hummingbird build root could resolve neither `pkgconfig(aml1)` nor
`pkgconfig(neatvnc)` in run 49143962195 (#1493). Weston has no in-repository
consumer for the VNC backend, so disable that backend while keeping the
separate RDP backend enabled.

### A listed Fedora package may still be unusable

A package can appear in Fedora's repository and still be impossible to install
when its dependencies conflict with Hummingbird's newer libraries. Read the
whole solver error and compare the required SONAME and versions with the
Hummingbird providers before diagnosing a missing `BuildRequires`. In run
49051545638, Fedora Weston required `libdisplay-info.so.3`, while the
factory's current `libdisplay-info` 0.4.0 did not provide that SONAME. Keep
Weston declared for packages whose `%check` needs a display; provide a Weston
recipe compatible with Hummingbird's `libdisplay-info` and `pixman` instead of
removing the test dependency. For Qt, if `HUMMINGBIRD_WINS` excludes Fedora's
`qt6-qtbase`, keep that protection and align the local Qt modules and their
helper packages to the Hummingbird Qt version. Pin each helper's
`qt6-rpm-macros`, `qt6-qtbase-devel`, and `qt6-qtbase-private-devel`
BuildRequires at `= %{version}`; `qt6-qttools` must also exact-pin its QtBase
static and Qt Declarative dependencies. A `>=` requirement can select a newer
QtBase minor and make the matching module family unsatisfiable or ABI-incompatible.

### Unreadable downloads before repository verification

`rpmReadPackageFile()` in the lock fetch can be a bad transfer, not a
recipe failure: `mock-hermetic-repo` runs `createrepo_c` before it returns.
Read the subsequent lock-verifier messages for the RPM filenames, then
check their URLs in the lock to distinguish Hummingbird from Fedora.
The fetch retries only missing or rejected RPMs; a successful retry still
has to verify the whole lock before the offline build.

### Measuring package-server failures

For a rebuild failure census (#1208), take the latest 20 `rebuild-rpms`
runs and enumerate failed `build (<package>)` jobs with the paginated
Actions jobs endpoint. Include jobs that finished before a run was cancelled;
exclude cancelled jobs and publish, report, and preflight failures.

Count each failed job once, by the first cause that prevented the build:

- **Hummingbird transfer:** a terminal download error names the Hummingbird
  host, or the rejected RPM maps to that host in the build-root lock.
- **Other network:** the terminal error names another download host or service.
- **Dependency cascade:** a required factory package failed earlier in the
  same run and its missing output explains this failure.
- **Recipe:** download and dependency setup succeeded, and the recipe's
  build or tests failed.
- **Unclassified:** report missing logs, ambiguous errors, and other
  infrastructure failures separately. A retry warning that recovered is not
  a cause, and a failed jobs page is not evidence of zero failures.

Report counts by run, the sample window, and unclassified jobs. To evaluate
the fewer-than-1-in-20 target, use a completed full rebuild after the shared
retry policy lands; a cancelled run or a sample with missing evidence
cannot establish the target.

Do not add whole-job retries before measuring the existing package-download
retries: a full rerun repeats work and can add load during an outage. If
Hummingbird transfers still dominate, consider an availability-only cache
for locked RPMs. It must preserve package verification and pinned signing
keys, and should not be mistaken for a fallback for dependency resolution
or repository metadata.

### A hanging test is not a starved test

`%check` failures that report **no output at all** and land on the same
wall-clock second every run are hangs. The clue is the signal: `SIGALRM` is
not something the test runner sends, so the test armed `alarm(N)` on itself
and never reached the line that would have disarmed it.

PipeWire's `pw-test-endpoint` (issue #132) is the worked example.
`src/tests/test-endpoint.c` arms `alarm(5)`, then drives five sequential
`pw_main_loop_run` round trips through a `pw_context` with
`module-session-manager` loaded. Meson recorded an empty `<failure />` at
`5.0048s`, which says only that the process died — not why.

The first hypothesis was starvation: one process per core on a 4-vCPU runner.
Re-running `%check` with `--num-processes 1` disproved it. Serialized, with
the whole runner to itself, the same test failed at `5.00s`, while in that
same run `pw-test-filter` was handed **18 seconds** and passed. Wall-clock
capacity was never the constraint.

The order matters more than the conclusion: **measure before theorising, and
believe the measurement over the fix you already wrote.** Serializing is a
diagnostic, not a remedy, and it belongs in a workflow dispatch rather than in
a recipe. Raising the test's own `alarm()` is not a remedy either — a hung
test fails at 60 seconds exactly as it fails at 5, having burned 60.

### Touching a recipe is what schedules its rebuild

`prepare` in `.github/workflows/rebuild-rpms.yml` decides the matrix with

```python
if full or name in changed or name not in published or norm(published[name]) != norm(version):
```

`changed` is `git diff --name-only BASE_SHA..HEAD` mapped through
`^packages/([^/]+)/`, and it is tested **before** the published repository is
consulted. So:

- A package the published repository already carries at the same version is
  skipped — which is why a broken `%check` can sit unnoticed until something
  touches the recipe.
- Restoring a recipe byte-for-byte to the published build's contents does
  **not** restore the skip. The pull request still changed
  `packages/<name>/`, so it still schedules the rebuild and still hits the
  failure. A revert cannot freeze a package; only leaving it alone can.
- The version compared is the one in `config/upstream-sources.json`, not the
  spec's `Version:`.

### `tests_nonfatal` is gated, and here is why

Fedora's audio recipes end `%check` with
`%{!?tests_nonfatal:exit $TESTS_ERROR}`, so one `%global tests_nonfatal 1`
above it turns any failing suite green while still printing `test failed` into
the log. For `pipewire` that would have published a desktop image whose audio
stack had a known hang in it, and nothing downstream would have said so:
Hummingbird ships no `pipewire` at all, this factory is its only source, and
`pipewire-libs-extra` — which `config/bluefin-packages.toml` does install —
carries `Requires: pipewire >= %{version}`, so the recipe cannot be dropped
either.

`tools/check_suppressed_tests.py` now refuses any new definition of
`tests_nonfatal`, and `tools/validate.py` runs it. `pulseaudio` is recorded
there as the one inherited case — Fedora's own, arch- and release-gated, not
added here. The gate fails if that recipe stops defining it, and
`tests/test_check_suppressed_tests.py` fails if the recipe is dropped, so the
exception cannot quietly outlive its reason either way.

The gate is a tripwire on the likeliest route, not proof that no recipe
silences its tests. It greps for a definition line in `packages/*/*.spec`, so
deleting the `%{!?tests_nonfatal:exit $TESTS_ERROR}` guard outright, appending
`|| :` to the test command, or defining the macro in an `%include`d source
file all still pass it. Those are covered by **Never** below, which is prose —
read the `%check` diff rather than trusting a green gate.

## Verify against primary sources

Do not infer a version from what Rawhide ships or from a package name.

- **What a source actually requires** — read its `meson.build` from the release
  tarball. GNOME 51 needs glib `2.86`, not the `2.89` Rawhide carries; assuming
  the latter sent one attempt down a dead end.
- **What a repository actually has** — read its `repodata/primary.xml`.
- **Binary versus source names** — `wayland` the source RPM ships as
  `libwayland-server` and `wayland-devel`. A name lookup that misses is not a
  missing package.
- **Direct-upstream vs Fedora dist-git** — packages like `pipewire-libs-extra`,
  `liblc3plus`, and `libfreeaptx` carry `branch: upstream` in
  `.hummingbird-upstream.json`. They are built by the factory from upstream
  releases, not imported from Fedora dist-git. Do not triage them as Rawhide
  import gaps or declare them unavailable in the runtime contract.

### A C++ binding header collision can be a stale generated-wrapper stack

When a C++ binding fails against newer C-library headers with conflicting
`G*Class` declarations, compare the binding release with the exact C-library
version in the build root before patching the consumer. GLib 2.89.2 made
`GEmblem` and `GDBusActionGroup` final; glibmm 2.89.0 then stopped deriving
its `Emblem` and `DBus::ActionGroup` wrappers from the generated `gtkmm__Gxxx`
types, and glibmm's own release configuration requires GLib >= 2.89.4.
Thus glibmm 2.88.1 with GLib 2.90.1 is a dependency-stack mismatch; importing
the current Fedora `glibmm2.68` recipe (2.90.0) is the source-backed fix to
test, not a speculative patch to the consumer. Fedora's Rawhide spec currently
declares a lower 2.81.0 minimum, so follow the upstream release's `meson.build`
for the real dependency minimum. Require the hosted build against the actual
build root before claiming resolution. A successful unrelated pipeline canary
does not prove the failing package builds.

## Never

- Skip, disable or quarantine a test to make a build pass.
- Define `tests_nonfatal`, or any other macro whose only effect is to stop a
  failing `%check` failing the build.
- Treat a content-restoring revert as a way to skip a package's rebuild.
- Push an empty commit, or close and reopen, to re-trigger CI.
- Report a package as fixed without a green job to point at.

## Common Rationalizations

| Thought | Reality |
| --- | --- |
| "The last line of the log says what failed." | It usually says what gave up. The cause is 40-70 lines earlier. Rule 0 exists because acting on the last line produced several wrong conclusions. |
| "The test is flaky, skip it." | Twice it was the build root missing something mock would have supplied — a system bus for libratbag, `USER` for just. Supply what a real build root has. |
| "The test is starved, give it the machine." | Measure it. Serialized, `pw-test-endpoint` failed at the same 5.00s while a neighbour was handed 18s and passed. A constant failure time is a hang, and a hang does not care how much machine it gets. |
| "Reverting the recipe restores the skip." | `changed` is tested before `published` in `prepare`. The pull request touched `packages/<name>/`, so it rebuilds either way. |
| "This one package can be `tests_nonfatal`, it is only tests." | For `pipewire` it is the audio stack of a desktop image, and this factory is its only source. `tools/check_suppressed_tests.py` refuses it. |
| "It is a mock configuration problem." | There is no mock. It is installed and never invoked; the root is hand-simulated. See Rule 1. |
| "The artifact uploaded, so the package built." | Every artifact also carries `work/reports/*.json`, so one file always matches and the upload reports success while shipping no RPM. Rule 4. |
| "This package is missing from Fedora." | Check whether it is one of ours in an earlier wave, and whether you are searching for a binary name that its source package does not use. |
| "Rawhide resolver reports a package as unavailable from Fedora Rawhide." | Check if the package is maintained directly by the factory (e.g. `pipewire-libs-extra` with `.hummingbird-upstream.json` `branch: upstream`). The Rawhide import resolver must skip factory-sourced packages rather than flagging them as missing Rawhide sources or recording them as contract debt in `runtime-contract.toml`. |
| "It is a network blip, re-run the job." | For the hermetic lane's lock and fetch steps, the script already re-ran it -- read the `retry` warnings. If all attempts failed, something is wrong with the repository or the lock URL, and re-running the job is the same guess a fourth time. |
| "The autotools script is missing, just delete the line." | Regeneration is required, not deletion. The shipped `Makefile.in` is stale (still lists targets `%autosetup` removed from `Makefile.am`), and one of those targets (`zntune`) will not compile on a modern kernel. `autoreconf -fi` rebuilds from the patched sources. |
| "Re-running will fix it." | Only for transient infrastructure exit 125 with a sub-kilobyte log, and only once. Exit 125 with `manifest unknown` means a digest was pruned upstream; for the build root the answer is the once-per-run pull in `prepare`, not a new digest (see `docs/skills/repeated-mistakes.md`, pattern 7). |

## Red Flags

Signs the triage is going wrong, not the build:

- Reading fewer than 40 lines of log before forming a conclusion.
- Editing a spec to work around what turns out to be a Fedora packaging bug.
- Editing a package unrelated to the one that failed to make its build green.
- Pointing a source lock at a Fedora tarball to unblock a checksum failure.
- Concluding "flaky" without naming what the build root lacked.
- Explaining a failure without saying which build root produced it.

## Verification

Before reporting a cause:

- [ ] Read at least 40 lines around the failure, not the tail.
- [ ] Confirmed the build root: `buildroot openssl` reads `3.5.x`, not `4.x`.
- [ ] Confirmed the run is for the current head commit, not a superseded push.
- [ ] Classified the failure against the table above, and it fits a row.
- [ ] For an ordering failure, named the wave that has to build it first.
- [ ] For a claimed fix, have a green job to point at.
