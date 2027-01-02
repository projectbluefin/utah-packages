# utah-packages — Agent Skill Router

Agent entry point. Read [`AGENTS.md`](../AGENTS.md) first — it is authoritative
for this repository — then load only the skill that matches your task.

## Where skills live

Two directories, on purpose:

| Directory | Holds | Loaded by |
| --- | --- | --- |
| `.agents/skills/` | Executable agent skills with front-matter and tool grants. `.claude/skills/` symlinks to it. | Agent runtimes, automatically |
| `docs/skills/` | Factory process contracts that are prose, not tool-driven. | Humans and agents, by reading |

Both are indexed below. A skill that exists but is not listed here fails
`just factory-check`.

## Task → skill

| I need to… | Load |
| --- | --- |
| Work out why a rebuild job failed, and whose bug it is | [`.agents/skills/build-failure-triage/SKILL.md`](../.agents/skills/build-failure-triage/SKILL.md) |
| Query Hummingbird's image catalog, tags, CVEs, or SBOMs | [`.agents/skills/hummingbird/SKILL.md`](../.agents/skills/hummingbird/SKILL.md) |
| Verify buildroot lock or recipe provenance contracts, pinned package signature keys, or the name order of `config/upstream-sources.json` | [`skills/supply-chain-provenance.md`](skills/supply-chain-provenance.md) |
| Change unit-test coverage instrumentation or its CI floor | [`skills/test-coverage.md`](skills/test-coverage.md) |
| Update dependencies for the artifact download helper | [`skills/artifact-dependencies.md`](skills/artifact-dependencies.md) |
| Finish a task and decide what learning to write back | [`skills/skill-improvement.md`](skills/skill-improvement.md) |
| Measure CI queue wait, keep armed auto-merge PRs current, or understand runner-saturation policy boundaries (issue #304) | [`skills/queue-observability.md`](skills/queue-observability.md) |
| Change a stage, a container pin, a bcond, the rebuild workflow, or drop a recipe, without repeating a fix the history already reverted | [`skills/repeated-mistakes.md`](skills/repeated-mistakes.md) |
| Change package-cache keys, eligibility, restore/publish ordering, or cache storage | [`skills/package-build-cache.md`](skills/package-build-cache.md) |
| Change the Konflux `.tekton/` Pipelines-as-Code config, dual-run scope, or cohort | [`skills/konflux-dual-run.md`](skills/konflux-dual-run.md) |
| Add a codec recipe, sync Bluefin's package manifest, or answer whether the factory covers Bluefin's multimedia | [`skills/multimedia-closure.md`](skills/multimedia-closure.md) |
| Change upstream version bumps, how GNOME locks follow GNOME's newest stable release (gnome-build-meta), their RPM release and rebuild counters, or the gate that merges the daily bump | [`skills/upstream-version-bumps.md`](skills/upstream-version-bumps.md) |
| Change which Rawhide recipe moves the daily `bump/rawhide-imports` PR takes unattended | [`skills/rawhide-recipe-reimports.md`](skills/rawhide-recipe-reimports.md) |
| Import, configure, or verify font package recipes | [`skills/font-package-recipes.md`](skills/font-package-recipes.md) |
| Import a terminal emulator (ptyxis, gnome-console, kgx, ghostty), its vte291 stack, or Ghostty's zig toolchain | [`skills/terminal-emulator-recipes.md`](skills/terminal-emulator-recipes.md) |
| Carry or verify GNOME Shell theme fixes | [`skills/gnome-shell-theme-patches.md`](skills/gnome-shell-theme-patches.md) |
| Add, bump or review a GNOME Shell extension recipe written from a Dakota shell-extension element | [`skills/gnome-shell-extension-recipes.md`](skills/gnome-shell-extension-recipes.md) |
| Interpret or regenerate the GNOME-vs-gnome-build-meta audit | [`skills/gnome-build-meta-audit.md`](skills/gnome-build-meta-audit.md) |
| Diff a GNOME source version, patch line, feature flag, or dependency edge against BuildStream intent | [`skills/gnome-build-meta-audit.md`](skills/gnome-build-meta-audit.md) |
| Package a Dakota or gnome-build-meta configuration element as a `dakota-config` or `gnome-os-config` subpackage, or move their pinned commits | [`skills/config-packages.md`](skills/config-packages.md) |
| Map Dakota's BuildStream elements to RPMs, work the Dakota import queue (Fedora-importable and new-spec elements), decide an element's disposition, or re-pin the Dakota revision | [`skills/dakota-parity.md`](skills/dakota-parity.md) |
| Change the GitHub Pages package catalog, its data source, or its styling | [`skills/package-catalog.md`](skills/package-catalog.md) |
| Track the factory build backlog from issue #308 (live totals from `just factory-build-backlog`; never committed), or close a backlog gap | [`skills/factory-build-backlog.md`](skills/factory-build-backlog.md) |
| Answer what the factory or Hummingbird currently publishes, with snapshot evidence, or judge installability | [`skills/repo-inspection.md`](skills/repo-inspection.md) |
| Validate a recipe wave with a dispatched Canary lane run, read a lane result, or read Canary's merge queue verdict | [`skills/lane-validation.md`](skills/lane-validation.md) |
| File, dedupe, reopen, escalate, or auto-close Hive-ready Konflux build failure issues from a CronJob status snapshot | [`skills/konflux-issue-filer.md`](skills/konflux-issue-filer.md) |

## Reference docs (load on demand)

| Topic | File |
| --- | --- |
| What "targeting Hummingbird" means: fork scope, build root, ABI, disttag ordering | [`targeting-hummingbird.md`](targeting-hummingbird.md) |
| Pipeline shape: imports, source verification, rebuild, publish | [`architecture.md`](architecture.md) |
| How a Dakota BuildStream element becomes a published RPM, end to end | [`bst-to-rpm.md`](bst-to-rpm.md) |
| How to add a package | [`contributing.md`](contributing.md) |
| Auditing GNOME recipes against gnome-build-meta | [`audit-gnome-build-meta.md`](audit-gnome-build-meta.md) |
| Why and how successful package builds survive failed factory runs | [`skills/package-build-cache.md`](skills/package-build-cache.md) |

## Scope rules

- **Package work** — touch `packages/<name>/` and its entry in
  `config/upstream-sources.json`. Do not edit unrelated packages to make a
  build green.
- **Source policy** — Fedora dist-git supplies the recipe only. Sources come
  from upstream, SHA-512 locked. Never point a lock at a Fedora tarball to
  unblock yourself.
- **Workflow work** — touch `.github/workflows/` and `tools/`. Action
  references are SHA-pinned; floating tags fail pre-commit.
- **Doc work** — touch `docs/`, `README.md`, and `AGENTS.md` only.
- **The tools and their tests are the source of truth.** When memory and code
  disagree, code wins.

## Mandatory skill contribution

Discovered a workaround, a non-obvious constraint, or a convention? Write it
into the matching skill file in the **same** pull request. See
[`skills/skill-improvement.md`](skills/skill-improvement.md).
