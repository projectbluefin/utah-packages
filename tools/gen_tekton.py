#!/usr/bin/env python3
"""Generate the Konflux Pipelines-as-Code PipelineRuns for the cohort.

Reads config/konflux-cohort.txt (blank lines separate shard files; max 100
PipelineRuns per shard because Pipelines-as-Code reads only roughly the first
512KB of a file) and writes .tekton/rpms-on-push*.yaml.

Konflux runs push-to-main (publishing) builds only: a privileged hermetic mock
build, internal-registry output ({{ registry }}/default-tenant/<pkg>--main),
shared cache allowed to publish (CACHE_PUBLISH=1). Task:
.tekton/tasks/build-rpm-package.yaml. Pull-request validation is GitHub
Actions' job; no pull_request PipelineRun is generated, and any leftover
.tekton/rpms-on-*.yaml file the cohort does not produce is removed (or, with
--check, reported as drift).

Every step runs on the Konflux step image pinned in config/konflux-tools-image
(the build root with git, mock, oras and the rest baked in, built by
refresh-buildroot.yml from containers/konflux-tools/Containerfile), so no step
dnf-installs its tools at run time. The generator writes that pin into the
PipelineRuns and into every `image:` line of .tekton/tasks/*.yaml. The shared
shape is covered by tests/test_konflux_tekton.py. Run with --check to fail instead of writing
when the committed files differ.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools.package_cache_key import BUILD_TOOLS  # noqa: E402

COHORT = ROOT / "config" / "konflux-cohort.txt"
TEKTON = ROOT / ".tekton"
MAX_PER_FILE = 100

# Heaviest packages need more than the task's default scheduling request
# (shell libraries and webkitgtk). Kept here so regeneration preserves them.
RESOURCE_OVERRIDES = {
    "containerd": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "ffmpeg": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "git": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "gnome-shell": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "gtk4": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "highway": {"CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi"},
    "jpegxl": {"CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi"},
    "mozjs140": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "mutter": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "protobuf": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "protobuf3": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
    "webkitgtk": {
        "CPU_REQUEST": '"4"', "MEMORY_REQUEST": "16Gi",
        "CPU_LIMIT": '"8"', "MEMORY_LIMIT": "32Gi",
    },
}

# Build and pipeline time limits: a build of three hours or more needs its own.
# webkitgtk compiles with four jobs to stay inside its memory limit. It passed
# twice in just under 3 h and was stopped at 3 h four times (2026-12-24).
TIMEOUTS = ("3h0m0s", "4h0m0s")
TIMEOUT_OVERRIDES = {"webkitgtk": ("5h0m0s", "6h0m0s")}

# The config/ files a package build reads: its source locks, the build root, the
# Hummingbird repository, signing keys and the step image. The rest of config/
# (Dakota pins, bump holds, backlog, contracts) is read by other workflows; a
# change there would rebuild the whole cohort for nothing. Add a file here when
# .tekton/tasks/build-rpm-package.yaml or a tool it runs starts to read it.
BUILD_CONFIG_PATHS = (
    "config/upstream-sources.json",
    "config/buildroot*",
    "config/hummingbird*",
    "config/keys/**",
    "config/konflux-tools-image",
)

# Packages too slow to rebuild on every change to a shared build file. They build
# when their recipe, the build root image or .tekton/ changes, not when a tool or
# another package's source entry does. webkitgtk takes about three hours.
# The cost: Konflux also skips it when a library it links moves. GitHub CI does
# rebuild direct dependents, so empty this set before Konflux publishes.
SLOW_PACKAGES = frozenset({"webkitgtk"})
SLOW_PACKAGE_PATHS = ("config/buildroot-image",)

PUSH_HEADER = """# Konflux dual-run (Phase 1, #1481): push-to-main builds, one
# PipelineRun per package, file {index} of {total} (PaC reads only the first
# ~512KB of a file, so the cohort is split {sizes}).
# on-path-change: the package, the tools/ and config/ files a build reads, or
# .tekton/** (fewer shared files for SLOW_PACKAGES in tools/gen_tekton.py).
# Output goes to the internal registry only ({{{{ registry }}}}); the shared
# cache may publish there. A run builds nothing when the package is unchanged
# since its published build (tools/konflux_changed.py). GitHub CI remains the authoritative publisher
# during dual-run.
# Generated by tools/gen_tekton.py from config/konflux-cohort.txt; do not
# hand-edit individual PipelineRuns. See .tekton/README.md.
"""

CLONE_TASK = """      - name: clone
        timeout: 2h0m0s
        workspaces:
          - name: output
            workspace: source
        params:
          - name: url
            value: $(params.git-url)
          - name: revision
            value: $(params.revision)
        taskSpec:
          params:
            - name: url
            - name: revision
          workspaces:
            - name: output
          results:
            - name: changed
          steps:
            - name: clone
              computeResources:
                requests: {cpu: "1", memory: 2Gi}
                limits: {cpu: "2", memory: 4Gi}
              image: @STEP_IMAGE@
              script: |
                #!/bin/bash
                set -euo pipefail
                for attempt in 1 2 3; do git clone "$(params.url)" /tmp/src && break; [ "$attempt" = 3 ] && exit 1; rm -rf /tmp/src; sleep 15; done
                cd /tmp/src && git checkout "$(params.revision)"
                cp -a /tmp/src/. "$(workspaces.output.path)/"
                python3 tools/konflux_changed.py '@PACKAGE@' > "$(results.changed.path)"
"""

SOURCE_WORKSPACE = """    - name: source
      volumeClaimTemplate:
        spec:
          accessModes: [ReadWriteOnce]
          storageClassName: konflux-scratch
          resources:
            requests:
              storage: 20Gi
"""

PUSH_BLOCK = """apiVersion: tekton.dev/v1
kind: PipelineRun
metadata:
  name: @SLUG@-on-push
  annotations:
    pipelinesascode.tekton.dev/on-event: "[push]"
    pipelinesascode.tekton.dev/on-target-branch: "[main]"
    pipelinesascode.tekton.dev/on-path-change: "[packages/@PACKAGE@/**, @SHARED_PATHS@, .tekton/**]"
    pipelinesascode.tekton.dev/cancel-in-progress: "false"
    pipelinesascode.tekton.dev/task: ".tekton/tasks/build-rpm-package.yaml"
  labels:
    appstudio.openshift.io/application: utah-packages-main
    appstudio.openshift.io/component: @SLUG@-main
spec:
  timeouts:
    pipeline: @PIPELINE_TIMEOUT@
  params:
    - name: git-url
      value: "{{ repo_url }}"
    - name: revision
      value: "{{ revision }}"
    - name: output-image
      value: "{{ registry }}/default-tenant/@OUTPUT_REPO@--main"
  pipelineSpec:
    params:
      - name: git-url
      - name: revision
      - name: output-image
    workspaces:
      - name: source
      - name: cache
        optional: true
    results:
      - name: IMAGE_URL
        value: $(tasks.build-rpm.results.IMAGE_URL)
      - name: IMAGE_DIGEST
        value: $(tasks.build-rpm.results.IMAGE_DIGEST)
      - name: CHAINS-GIT_URL
        value: $(tasks.build-rpm.results.CHAINS-GIT_URL)
      - name: CHAINS-GIT_COMMIT
        value: $(tasks.build-rpm.results.CHAINS-GIT_COMMIT)
    tasks:
@CLONE@      - name: build-rpm
        timeout: @BUILD_TIMEOUT@
        runAfter: [clone]
        when:
          - input: "$(tasks.clone.results.changed)"
            operator: notin
            values: ["false"]
        workspaces:
          - name: source
            workspace: source
          - name: cache
            workspace: cache
        params:
          - name: PACKAGE
            value: @PACKAGE@
@EXTRA@          - name: OUTPUT_IMAGE
            value: $(params.output-image)
          - name: IMAGE_TAG
            value: $(params.revision)
          - name: GIT_URL
            value: $(params.git-url)
          - name: GIT_COMMIT
            value: $(params.revision)
          - name: CACHE_PUBLISH
            value: "1"
        taskRef:
          name: build-rpm-package
  workspaces:
    - name: cache
      persistentVolumeClaim:
        claimName: konflux-build-cache-scratch
@SOURCE@"""


def load_cohort(path: Path = COHORT) -> list[list[str]]:
    groups: list[list[str]] = []
    current: list[str] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            if current:
                groups.append(current)
                current = []
            continue
        current.append(line)
    if current:
        groups.append(current)
    if not groups:
        raise ValueError(f"{path}: cohort is empty")
    seen: set[str] = set()
    for group in groups:
        if len(group) > MAX_PER_FILE:
            raise ValueError(
                f"{path}: shard has {len(group)} packages, max {MAX_PER_FILE}"
            )
        for name in group:
            if name in seen:
                raise ValueError(f"{path}: duplicate package {name}")
            seen.add(name)
            if not (ROOT / "packages" / name).is_dir():
                raise ValueError(f"{path}: package {name} not found under packages/")
    return groups


def step_image_pin(root: Path = ROOT) -> str:
    return (root / "config" / "konflux-tools-image").read_text().strip()


TASK_IMAGE = re.compile(r"^(\s*image: ).*$", re.M)


def render_task(text: str, pin: str) -> str:
    return TASK_IMAGE.sub(lambda m: m.group(1) + pin, text)


def repo_slug(package: str) -> str:
    """PipelineRun/label slug: lower-case, underscores become hyphens.

    lm_sensors, microcode_ctl, volume_key and wpa_supplicant are the only
    cohort members where this differs from the package directory name; the
    output repository keeps the package name lower-cased (underscores intact),
    matching the existing trial PipelineRuns.
    """
    return package.lower().replace("_", "-")


def resource_params(package: str) -> str:
    return "".join(
        f"          - name: {name}\n            value: {value}\n"
        for name, value in RESOURCE_OVERRIDES.get(package, {}).items()
    )


def shared_paths(package: str) -> tuple[str, ...]:
    """The files outside its recipe and .tekton/ whose change rebuilds a package."""
    if package in SLOW_PACKAGES:
        return SLOW_PACKAGE_PATHS
    return (*BUILD_TOOLS, *BUILD_CONFIG_PATHS)


def render_block(template: str, package: str, pin: str) -> str:
    return (
        template.replace("@SLUG@", repo_slug(package))
        .replace("@SHARED_PATHS@", ", ".join(shared_paths(package)))
        .replace("@OUTPUT_REPO@", package.lower())
        .replace("@BUILD_TIMEOUT@", TIMEOUT_OVERRIDES.get(package, TIMEOUTS)[0])
        .replace("@PIPELINE_TIMEOUT@", TIMEOUT_OVERRIDES.get(package, TIMEOUTS)[1])
        .replace("@EXTRA@", resource_params(package))
        .replace("@CLONE@", CLONE_TASK.replace("@STEP_IMAGE@", pin))
        .replace("@SOURCE@", SOURCE_WORKSPACE)
        .replace("@PACKAGE@", package)
    )


def render_all(root: Path = ROOT) -> dict[Path, str]:
    groups = load_cohort(root / "config" / "konflux-cohort.txt")
    pin = step_image_pin(root)
    total = len(groups)
    sizes = "/".join(str(len(group)) for group in groups)
    files: dict[Path, str] = {}
    for offset, packages in enumerate(groups):
        index = offset + 1
        suffix = "" if index == 1 else f"-{index}"
        path = root / ".tekton" / f"rpms-on-push{suffix}.yaml"
        body = "\n---\n".join(
            render_block(PUSH_BLOCK, package, pin).rstrip("\n")
            for package in packages
        )
        files[path] = (
            PUSH_HEADER.format(index=index, total=total, sizes=sizes)
            + "---\n"
            + body
            + "\n"
        )
    for task in sorted((root / ".tekton" / "tasks").glob("*.yaml")):
        files[task] = render_task(task.read_text(), pin)
    return files


def obsolete_files(files: dict[Path, str], root: Path = ROOT) -> list[Path]:
    """Generated-looking .tekton/rpms-on-*.yaml files the cohort no longer
    produces, such as the retired pull-request shards or a dropped shard."""
    return sorted(
        path for path in (root / ".tekton").glob("rpms-on-*.yaml")
        if path not in files
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail if the committed .tekton files differ from the cohort",
    )
    args = parser.parse_args()
    files = render_all(ROOT)
    stale = []
    for path, content in sorted(files.items()):
        existing = path.read_text() if path.is_file() else None
        if existing != content:
            stale.append(path.relative_to(ROOT))
            if not args.check:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
    for path in obsolete_files(files, ROOT):
        stale.append(path.relative_to(ROOT))
        if not args.check:
            path.unlink()
    if args.check:
        if stale:
            print("stale generated Konflux files: " + ", ".join(map(str, stale)),
                  file=sys.stderr)
            print("run: python3 tools/gen_tekton.py", file=sys.stderr)
            return 1
        print(f"checked {len(files)} generated Konflux files")
        return 0
    print(f"wrote {len(files)} generated Konflux files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
