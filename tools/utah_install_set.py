#!/usr/bin/env python3
"""Resolve what Utah actually installs against a candidate factory repository.

The publish gate's Hummingbird-only consumer transaction resolves the runtime
contract in config/ -- about 78 packages. Utah installs far more:
packages/base.toml [fedora] and [fedora_v<major>] plus packages/utah.toml
[gnome], [parity], [hardware], [services] and [build], minus [unavailable]
(projectbluefin/utah scripts/install-packages.py). A factory repository could
satisfy the first and still break the second, and Utah found out one image
build at a time: libgphoto2 needing libexif and lockdev, libppd needing
ghostscript.

This computes Utah's set with Utah's own code, fetched from its main branch,
so it cannot drift from what Utah installs, and resolves it in the Hummingbird
base image against the candidate repository plus Hummingbird. It names every
package that does not resolve. It is advisory: incremental publication must
not let one gap freeze every other package, so it warns, reports in the job
summary, and the report job keeps one issue per unresolvable package.

    utah_install_set.py fetch --dir utah [--ref main]
        (host) fetch Utah's installer, manifests and repository files, and
        write utah/packages.txt, the package set
    utah_install_set.py resolve --dir /utah --report report.json
        (inside the base image, the candidate repository mounted where
        Utah's utah-packages.repo expects it, /etc/utah-packages) install
        Utah's repository files, enable the ones Utah installs from, resolve
        the whole set, then each package on its own when the whole set
        fails, and write the verdict
"""

from __future__ import annotations

import argparse
import sys as _sys
_sys.dont_write_bytecode = True
import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

if __package__:
    from .generated_sources_common import is_transport_failure
else:
    from generated_sources_common import is_transport_failure

UTAH = "https://raw.githubusercontent.com/projectbluefin/utah/{ref}/{path}"
FILES = {
    "installer": "scripts/install-packages.py",
    "manifest": "packages/base.toml",
    "overlay": "packages/utah.toml",
    # Utah's own repository files, so the resolution uses its excludes and
    # priorities -- utah-packages.repo excludes grub2*, for one.
    "utah_packages_repo": "packages/utah-packages.repo",
    "hummingbird_repo": "packages/hummingbird.repo",
    "gpg_key": "packages/RPM-GPG-KEY-redhat-release-2",
    # Utah's base image, pinned by digest in its Containerfile. The
    # resolution runs inside it, because Utah installs on top of its rpmdb.
    "containerfile": "Containerfile",
}
# Utah renamed packages/bluefin.toml to packages/base.toml
# (projectbluefin/utah#1253); a ref from before the rename 404s on the new
# name and is fetched by the old one.
FALLBACKS = {"manifest": "packages/bluefin.toml"}
FEDORA_MAJOR = "44"

# The same patterns Utah's --resolve and the gate's transaction treat as a
# failure; an --assumeno run otherwise exits non-zero on a valid transaction.
ERRORS = re.compile(
    r"No match for argument|nothing provides|conflicting requests|cannot install both"
    r"|Error:|Failed to",
    re.IGNORECASE,
)
SUMMARY = re.compile(r"(?m)^Transaction Summary:?\s*$|^Nothing to do\.?\s*$")


def download(ref: str, path: str) -> bytes:
    url = UTAH.format(ref=ref, path=path)
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read()
        except (OSError, http.client.IncompleteRead) as error:
            # A 404 must reach fetch immediately so it can try the old manifest name.
            if attempt == 3 or not is_transport_failure(error):
                raise
            time.sleep(attempt)
    raise AssertionError("unreachable")


def fetch(ref: str, directory: Path) -> dict[str, Path]:
    paths = {}
    for key, path in FILES.items():
        try:
            data = download(ref, path)
        except urllib.error.HTTPError as error:
            if error.code != 404 or key not in FALLBACKS:
                raise
            path = FALLBACKS[key]
            data = download(ref, path)
        target = directory / Path(path).name
        target.write_bytes(data)
        paths[key] = target
    return paths


def base_image(containerfile: Path) -> str:
    """ARG BASE_IMAGE from Utah's Containerfile, which must pin a digest.

    The first version of this check resolved in the factory's own
    runtime-contract base (bootc-os@c5539f9e), an older build whose rpmdb
    still held Fedora's fuse3-libs 3.16 and a grub2-tools-minimal pinned to
    libfuse3.so.3. Hummingbird's fuse3-libs 3.18 could not replace it, so
    flatpak, gnome-shell and xdg-desktop-portal looked uninstallable while
    Utah, on bootc-os@7ea73596, installed all three. The rpmdb is part of
    the answer, so the base has to be Utah's own.
    """
    match = re.search(r"(?m)^ARG BASE_IMAGE=(\S+)$", containerfile.read_text())
    if match is None or not re.fullmatch(r"[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}", match.group(1)):
        raise ValueError(f"{containerfile} does not pin ARG BASE_IMAGE by digest")
    return match.group(1)


def installer_module(installer: Path):
    spec = importlib.util.spec_from_file_location("utah_install_packages", installer)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_set(installer: Path, manifest: Path, overlay: Path,
                major: str = FEDORA_MAJOR) -> list[str]:
    """Utah's contract plus its [build] section, computed by Utah's own code."""
    module = installer_module(installer)
    packages = module.contract(manifest, overlay, major)
    packages += module.section(overlay, "build")
    return list(dict.fromkeys(packages))


def dnf() -> str:
    found = shutil.which("dnf5") or shutil.which("dnf")
    if not found:
        raise RuntimeError("no dnf in this image")
    return found


def transaction(packages: list[str], removals: tuple[str, ...] = ()) -> list[str]:
    """The dnf subcommand and arguments, as Utah's installer builds them: with
    removals, dnf5 `do` removes them in the same transaction."""
    if not removals:
        return ["install", *packages]
    return ["do", "--action=install", *packages, "--action=remove", *removals]


def swap_removals(installer: Path) -> tuple[dict[str, str], tuple[str, ...]]:
    """Utah's [swap] table and the swapped-out packages this image has.

    Utah installs uutils-coreutils-replace and removes coreutils-single in the
    same transaction. A resolution that only installs reports the packages
    that conflict with coreutils-single (gnu-env, the replacement) as
    unresolvable.
    """
    module = installer_module(installer)
    swaps = module.swaps(installer.parent / "utah.toml")
    return swaps, tuple(module.installed(list(swaps)))


def attempt(packages: list[str], repos: tuple[str, ...],
            removals: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Resolve without installing, the way Utah's --resolve does."""
    result = subprocess.run(
        [dnf(), "--assumeno", "--disablerepo=*",
         *(f"--enablerepo={repo}" for repo in repos),
         "-x", "PackageKit*", *transaction(packages, removals)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "LC_ALL": "C"}, check=False,
    )
    ok = (result.returncode in (0, 1)
          and not ERRORS.search(result.stdout)
          and bool(SUMMARY.search(result.stdout)))
    return ok, result.stdout


# dnf's own problem lines, most specific first: "conflicting requests" is
# the heading dnf puts over the line that actually says what is missing.
PROBLEMS = (
    re.compile(r"nothing provides|No match for argument"),
    re.compile(r"requires .*, but none|cannot install both|conflicts with"),
    re.compile(r"conflicting requests"),
)


def first_problem(output: str) -> str:
    """The line that says why, for the report: dnf's own problem line."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for pattern in PROBLEMS:
        for line in lines:
            if pattern.search(line):
                return line.lstrip("- ")[:300]
    for index, line in enumerate(lines):
        if ERRORS.search(line) and index + 1 < len(lines):
            return lines[index + 1].lstrip("- ")[:300]
    return lines[-1][:300] if lines else "no output"


def resolve(packages: list[str], repos: tuple[str, ...],
            swaps: dict[str, str] | None = None,
            removals: tuple[str, ...] = ()) -> dict:
    """`removals` are the installed packages Utah's [swap] table replaces, and
    `swaps` maps each to its replacement. They are removed in the whole-set
    transaction; a package that fails alone is retried with its swap, since
    what conflicts with a swapped-out package needs the replacement, which
    Provides what the removal takes away."""
    def run(group: list[str]) -> tuple[bool, str]:
        return attempt(group, repos, removals) if removals else attempt(group, repos)

    ok, output = run(packages)
    report = {"requested": len(packages), "resolved": ok, "unresolved": {}}
    if ok:
        return report
    # One transaction reports the first problems it meets; asking per
    # package names every one, which is what an issue per package needs.
    for package in packages:
        single_ok, single = attempt([package], repos)
        if not single_ok and removals:
            with_swap = list(dict.fromkeys([package, *(swaps or {}).values()]))
            single_ok, single = attempt(with_swap, repos, removals)
        if not single_ok:
            report["unresolved"][package] = first_problem(single)
    if not report["unresolved"]:
        # Every package resolves alone but not together: a conflict between
        # them. Name it rather than reporting success.
        report["unresolved"]["(the set together)"] = first_problem(output)
    return report


def summary(report: dict) -> str:
    lines = ["### Utah install set", ""]
    if report.get("error"):
        lines.append(f"**Not checked:** {report['error']}")
    elif report["resolved"]:
        lines.append(f"All {report['requested']} packages Utah installs resolve against this "
                     "repository plus Hummingbird.")
    else:
        unresolved = report["unresolved"]
        lines += [f"**{len(unresolved)} of {report['requested']} packages Utah installs do not "
                  "resolve** against this repository plus Hummingbird. Publication is not "
                  "blocked by this; each gets a tracking issue on main.", "",
                  "| package | why |", "| --- | --- |"]
        for package, why in sorted(unresolved.items()):
            lines.append(f"| `{package}` | `{why.replace('|', '/')}` |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    fetching = commands.add_parser("fetch")
    fetching.add_argument("--ref", default="main")
    fetching.add_argument("--dir", type=Path, required=True)
    resolving = commands.add_parser("resolve")
    resolving.add_argument("--dir", type=Path, required=True)
    resolving.add_argument("--report", type=Path, required=True)
    rendering = commands.add_parser("summary")
    rendering.add_argument("report", type=Path)
    args = parser.parse_args(argv)

    if args.command == "fetch":
        args.dir.mkdir(parents=True, exist_ok=True)
        files = fetch(args.ref, args.dir)
        packages = install_set(files["installer"], files["manifest"], files["overlay"])
        (args.dir / "packages.txt").write_text("".join(f"{name}\n" for name in packages))
        (args.dir / "base-image").write_text(base_image(files["containerfile"]) + "\n")
        print(f"Utah installs {len(packages)} packages (projectbluefin/utah@{args.ref}) "
              f"on {base_image(files['containerfile'])}")
        return 0
    if args.command == "resolve":
        packages = [line.strip() for line in (args.dir / "packages.txt").read_text().splitlines()
                    if line.strip()]
        repos_dir = Path("/etc/yum.repos.d")
        for repo in args.dir.glob("*.repo"):
            shutil.copy(repo, repos_dir / repo.name)
        key = args.dir / "RPM-GPG-KEY-redhat-release-2"
        if key.exists():
            Path("/etc/pki/rpm-gpg").mkdir(parents=True, exist_ok=True)
            shutil.copy(key, "/etc/pki/rpm-gpg/RPM-GPG-KEY-redhat-release-2")
        repos = tuple(installer_module(args.dir / "install-packages.py").install_repos(repos_dir))
        print(f"resolving {len(packages)} packages from {', '.join(repos)}")
        swaps, removals = swap_removals(args.dir / "install-packages.py")
        report = resolve(packages, repos, swaps, removals)
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        print(summary(report))
        return 0
    if args.command == "summary":
        print(summary(json.loads(args.report.read_text())))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
