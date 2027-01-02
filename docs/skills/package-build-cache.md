---
name: package-build-cache
description: >-
  Correctness contract for preserving successful package builds across failed
  factory runs. Load before changing cache identity, eligibility, OCI storage,
  restore ordering, or publication in the RPM rebuild workflow.
metadata:
  type: reference
---

# Per-package RPM cache contract

The package cache preserves completed work across factory runs. Publication is
incremental -- a failed package keeps its previous build and the rest publish
-- but the whole candidate still has to pass the Hummingbird-only consumer
transaction, and a run that fails that gate publishes nothing. That must not
force every successful package to compile again on the next attempt.

This is a correctness mechanism with a performance benefit, not a second
publication path. Keep these two witnesses separate:

| Witness | Answers | Contents | May consumers install from it? |
| --- | --- | --- | --- |
| `ghcr.io/<owner>/utah-packages` | Is the complete repository coherent and published? | The signed repository | Yes |
| `ghcr.io/<owner>/utah-packages-cache:<key>` | Was this exact package already built under these exact inputs? | One package's RPM output | No |

The cache never decides whether a package needs rebuilding. `rebuild_plan.py`
does that first. A cache hit only changes how a selected package's RPMs are
obtained. The restored RPMs enter `work/result`, are uploaded as the ordinary
stage artifact, and pass through the same precedence, transaction, signing and
publication gates as a fresh build.

## Lifecycle

For each selected, cache-eligible package, `build-stage.yml`:

1. Resolves its BuildRequires against the prepared build root, the published
   factory witness, and RPMs from earlier stages.
2. Records the resolved RPM NEVRAs and derives the Hummingbird disttag.
3. Computes the key with `tools/package_cache_key.py`.
4. Pulls `utah-packages-cache:<key>` and verifies it (`tools/package_cache.sh`):
   `build-stage.yml` must have signed that digest on this run's own ref, or for
   `main` also on a bump branch, and its label must name this key. Anything
   else is a miss.
5. On a hit, copies `/rpms` into `work/result` and skips compilation.
6. On a miss, builds normally and immediately pushes and signs `/rpms` under that key.
7. Uploads `work/result` as the normal stage artifact in either case.

Publishing a miss happens per package, immediately after a successful build.
It does not wait for the stage or factory run to finish. If stage 4 fails after
100 earlier packages succeeded, those 100 entries are available to the rerun.

Cache authentication, pull and push failures are availability failures. They
warn and fall back to compilation; they never invalidate a valid RPM build.
A missing or wrong signature, or a `cosign` that could not be installed or
could not sign, is handled the same way: the package is built.
A verified entry that contains no RPM is not a hit and must fail loudly.

## Key and invalidation

The key is the first 32 hexadecimal characters of a SHA-256 over canonical
JSON containing:

- cache schema version (current: 3);
- source-package name;
- digest of every file and relative path in `packages/<name>/`;
- prepared build-root image digest;
- sorted, de-duplicated resolved build-root NEVRAs;
- complete disttag, including any local rebuild suffix;
- digest of the tools a build runs (`BUILD_TOOLS` in
  `tools/package_cache_key.py`) and of every file in `.tekton/`.

Hashing those (schema 4) keeps tooling and pipeline changes from reusing an RPM
built by different tooling, including the Konflux task and the cache-key script
itself. Schema 3 hashed all of `tools/`, so an edit to a script no build runs
recompiled every package. `tests/test_build_tools.py` follows what the build
lanes run and fails when `BUILD_TOOLS` misses a file.

The published factory image digest is deliberately not a field (schema 2). The
resolved root already records the exact NEVR of every package the build took
from the factory, so a factory change that matters reaches the key through it.
Keying on the digest as well made every publish invalidate every entry, and the
run after a successful publish (36159982139) rebuilt unchanged packages cold.

Every field can change the binary. Removing one can serve an RPM built from a
different recipe or ABI. An empty resolved root is therefore an error, never a
cacheable value. Bump the schema whenever the meaning or collection of any
field changes.

The tag is the bare hexadecimal key. Do not prefix it with the RPM name: RPM
names such as `gtk+` are legal but are not legal OCI tag components. The
package name is already bound inside the hash.

## Eligibility is separate from identity

`tools/rebuild_plan.cacheable()` narrows the selected build list for cache
lookup. Two selected classes must compile:

- A directly changed recipe. Its recipe digest should already miss, but a real
  build is part of the review contract and does not rely on that assumption.
- A stale published package whose binaries require a capability no repository
  now provides. Its recipe may be unchanged, so an old cache entry can match;
  restoring it would reproduce the defect the run is trying to repair.

A package changed only because the build root moved is not a directly changed
recipe. After a build-root merge every package's state digest changes, but
`tools/factory_state.shared_only()` recomputes each digest with the shared
digests recorded on the published image (the label's `shared` list, each with
the build-root pin it covered). A package whose recipe and inventory entry
reproduce its published input digest under a recorded digest for a different
build-root pin is cacheable. It compiles on the first run, because its key
carries the new build-root digest, and it writes the cache, so a rerun before
the next successful publish restores instead of compiling. Before #1207 these
packages were excluded, nothing was cached, and a failed publish after a move
cost a second full cold rebuild (run 44309582836: 850 packages, 36.8
compile-hours).

The list keeps several entries because publishes that replace only some
packages (early stages, or a run with failures) stamp the new digest while
the rest keep inputs recorded under the old one. A change to
`config/hummingbird.repo` alone does not qualify: the cache key does not carry
it. A label without `shared`, a new package, or an edited recipe or inventory
entry does not qualify either, so the classification can only withhold the
cache.

Dependency-closure rebuilds may use the cache only when their full key matches.
The resolved earlier-stage RPMs change the root portion of the key when the
dependency actually changed.

## Invariants future changes must preserve

- Never share the consumer image's tag namespace with cache entries.
- Never seed the final repository directly from the package cache.
- Never let cache presence decide the rebuild plan.
- Never restore an entry before verifying who signed it and for which key.
- Never treat a package as changed only by the build root unless its current
  recipe and inventory entry reproduce its published input digest under a
  recorded shared digest for a different build-root pin. Without that proof,
  it is a directly changed recipe.
- Never restore stale or directly changed packages.
- Never compute a key before dependency resolution or from an empty root.
- Never omit recipe paths, the build-root digest, resolved NEVRAs, disttag, or
  the `BUILD_TOOLS` + `.tekton/` tooling digest from the key. Do not add the factory
  image digest back (see above).
- Never treat a cache outage as a package-build failure.
- Never delay cache publication until the final publish job.
- Never remove the final precedence and Hummingbird-only transaction gates for
  cached RPMs.
- Keep the dependency-resolution probe aligned with the actual container build
  policy. A repository, exclusion, stage-input or disttag change belongs in
  both paths and in a regression test.
- Add helpers sourced by the build scripts or cache-key step to `BUILD_PATH`
  in `tools/canary.py`. Otherwise a helper-only change can restore pass 1
  cache hits without exercising the changed code.
- The mock backend is not cache-enabled until it records and keys its own mock
  root. A container-lane entry must not be reused by mock merely because the
  source recipe matches. The hermetic lane does record its root -- the
  NEVRAs in `buildroot_lock.json` -- and keys on them under the salt
  `hermetic`, so its entries and the container lane's can never meet.

## Proving progress survives

The useful test is two runs of the same factory inputs, not one green build:

1. Start a run with an empty cache and allow several packages to finish.
2. Cancel or let a later package fail before final publication.
3. Rerun the same commit and prepared inputs.
4. Verify those completed packages log `cache hit`, contain RPMs in their stage
   artifacts, and do not execute the compile step.
5. Verify changed and stale packages log a real build even if an older cache
   entry exists.
6. Verify the final repository still passes precedence and the consumer
   transaction before publication.

A full matrix containing cache-hit jobs is acceptable; a full recompilation is
not. The distinction is the compile step and cache-hit evidence, not the number
of matrix jobs GitHub displays.

## Triggers, queueing and batching

A merge to `main` that changes `packages/**` or `config/**` runs the factory,
and that run builds only what changed since the published image plus the
direct BuildRequires dependents of what changed. It is not a several-hundred-job
matrix any more, which is what made per-merge triggers affordable:
the state label on the published image (`tools/factory_state.py`) says what
every published build was made from, so a run compares recipes, not commits.

Runs on one ref are serialized and a merge never cancels one. GitHub keeps
one run pending behind the running one and replaces an older pending run
with a newer one; that is safe, because the newer run selects against the
published state and so covers every change the replaced run would have
built. N merges in quick succession therefore cost at most two runs, and the
second builds the union.

A run cancelled by hand has no verdict: its waves uploaded nothing, so the
`report` job runs on `!cancelled()` and leaves the job summary and the
tracking issue alone rather than naming every selected package as failed
(`#267`). The next run selects against the published state as usual and
builds whatever the cancelled one did not finish.

Pull requests do not run the factory. Pipeline changes are proven by the
canary (`.github/workflows/canary.yml`) on their pull request, and recipe
changes, including new lock entries, are validated there and built on merge.

A failed run's successful packages are published (incremental publication)
and also cached, so a retry recompiles only what failed. The daily scheduled
run retries every package whose last attempt failed; push runs hold a
package that failed at exactly its current inputs, since rebuilding it
unchanged on every merge buys nothing. The weekly scheduled run rebuilds
everything, against the cache, as a safety net.

Canary perturbations must include both `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT`
in planner and build checkouts. A retried run reuses its run ID; an identical
perturbation correctly hits the previous cache, contradicting the test that the
perturbed recipe must compile. Keep baseline cache namespaces stable, change
only the deliberate perturbation, and execute both workflow bodies in tests.

Batch the root move with the weekly full run. `refresh-buildroot.yml` opens
its pin PR on Saturday 04:23 UTC, and the rule is to merge it on Saturday,
early enough for the merge's push run to finish before the Sunday 01:23 UTC
full run (#1207). The push run compiles every package cold once and writes the
cache (#1213), so the full run reads it instead of compiling again.
`tests/test_buildroot_schedule.py` holds the ordering. The key already carries
the new root digest, so this batches work without weakening identity.

When measuring time from merge to publication, check the build plan before
counting a push as incremental. A build-root refresh selects every package
even on a push. Exclude these full rebuilds from the three-hour median target
for incremental changes outside core libraries. A slow full run alone does
not justify changing cache access or buying larger runners
([decision on #1207](https://github.com/projectbluefin/utah-packages/issues/1207#issuecomment-8284080545)).

Canary multi-pass cache verification (`canary.py verify-cache`) expects cache
hits for unchanged packages in pass 2 and pass 3. When upstream Hummingbird RPM
repositories update while the canary is in flight, resolved buildroot package
NEVRAs can advance between passes. Because cache keys strictly include the
resolved root NEVRAs, changing the buildroot invalidates the cache and forces a
compile. `verify-cache` inspects the downloaded pass lockfiles (`buildroot_lock.json`)
across passes: if an unexpected compile occurred because the resolved root NEVRAs
diverged from pass 1, the assertion accepts the compile as a legitimate cache
invalidation rather than a caching defect.
