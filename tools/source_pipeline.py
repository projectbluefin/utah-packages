#!/usr/bin/env python3
"""Fetch and verify direct-upstream sources, failing closed on any mismatch.

The configuration intentionally uses JSON so the standard Python runtime on
GitHub-hosted runners is sufficient.  A package entry has ``name``, ``url``,
and a required ``sha512``.  An optional ``sha256_url`` points at an upstream
checksum manifest; the downloaded archive must appear in that manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import time
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.generated_sources import EXIT_UPSTREAM_UNREACHABLE, is_transport_failure
from tools.package_inventory import load_source_locks

# One `SHA512 (file) = <128 hex>` manifest line; tools/validate.py gates on it too.
SHA512_SOURCES_LINE = re.compile(r"SHA512 \((\S+)\) = ([0-9a-f]{128})")


def digest(path: Path, algorithm: str) -> str:
    # usedforsecurity=False bypasses the FIPS-mode block on md5. sha512 and
    # sha256 stay FIPS-strict so a future algorithm addition cannot silently
    # opt out of policy.
    value = hashlib.new(algorithm, usedforsecurity=algorithm != "md5")
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


# An upstream that answers but sends nothing is the failure mode worth naming.
# git.zx2c4.com returned zero bytes for wireguard-tools, and because the
# pipeline hashed whatever arrived, the build reported
#
#   SHA-512 mismatch: expected ab56199..., got cf83e1357eefb8bd...
#
# cf83e135... is the SHA-512 of the empty string. That reads as a tampered or
# re-rolled tarball, which is alarming and wrong: nothing was served at all.
# An empty body is transient, so it is retried, and if it persists it is
# reported as what it is rather than as a digest mismatch.
FETCH_ATTEMPTS = 3
# urlopen's timeout only limits silence, so a server that keeps sending a few
# bytes could hold one package for 50 minutes and stop the full check before it
# reached the rest (#1704). This bounds the whole of one URL, attempts included.
FETCH_BUDGET_SECONDS = 900
# A generated source fetches pinned upstream input and then builds an archive
# (prefixdevname and gst-thumbnailers also vendor crates). The generator bounds its own network
# calls and reports an unreachable host with EXIT_UPSTREAM_UNREACHABLE; this
# outer bound only stops a wedged generator from hanging the job, and because
# nothing proves such a hang is an outage, it fails the package.
GENERATE_TIMEOUT_SECONDS = 1800


class EmptyDownload(RuntimeError):
    """The server answered but sent no bytes."""


# linuxtv.org and salsa.debian.org front downloads with an anti-bot (Anubis)
# page: a 200 with a few KB of HTML instead of the archive. Hashing that page
# reports a SHA-512 mismatch that looks like a re-rolled tarball. Like an
# empty body, it means the file was not served, so the next configured URL is
# tried; whatever arrives there is still checked against the pinned digest.
# A challenge does not clear on retry, so it is not retried against the same URL.
class ChallengePage(RuntimeError):
    """The server answered an archive URL with an HTML page instead of the file."""


class SourceFetchError(RuntimeError):
    """The primary source could not be fetched from any configured address."""


class UnavailableSource(SourceFetchError):
    """The upstream never served an answer: down, timed out, or throttled.

    Only a transport-level outage of the primary source is raised as this type
    (see ``is_transport_failure`` and the generator's EXIT_UPSTREAM_UNREACHABLE).
    A digest mismatch, a moved tag, a permanent 4xx, a certificate failure, an
    unknown generator error or a missing verification input is never
    "unavailable": those stay fatal.
    """


# First bytes of each archive type, keyed by the URL's file extension. A body
# that does not start with them is not the archive, whatever its Content-Type:
# linuxtv.org's anti-bot challenge has been seen without a text/html type, and
# hashing it reported a SHA-512 mismatch with a different "got" every time. An
# extension that is not listed here is not checked. A body that already hashes
# to its pinned SHA-512 is the pinned file whatever it starts with: vvdec's
# lookaside bitstreams.tar.xz is a bzip2 tarball under an .xz name.
ARCHIVE_MAGIC = (
    ((".tar.xz", ".txz", ".xz"), b"\xfd7zXZ\x00"),
    ((".tar.gz", ".tgz", ".gz"), b"\x1f\x8b"),
    ((".tar.bz2", ".tbz2", ".tbz", ".bz2"), b"BZh"),
    ((".tar.zst", ".tzst", ".zst"), b"\x28\xb5\x2f\xfd"),
    ((".zip",), b"PK\x03\x04"),
)


def matches_archive_magic(path: Path, url_path: str) -> bool:
    """False when the file's first bytes contradict the type its URL claims."""
    lowered = url_path.lower()
    for extensions, magic in ARCHIVE_MAGIC:
        if lowered.endswith(extensions):
            with path.open("rb") as handle:
                return handle.read(len(magic)) == magic
    return True


def describe_body(path: Path, content_type: str) -> str:
    """Content-Type and first 16 bytes (hex) of a rejected body, for the log."""
    with path.open("rb") as handle:
        head = handle.read(16)
    return f"Content-Type: {content_type or 'unknown'}, first 16 bytes: {head.hex()}"


def copy_within(response, output, url: str, deadline: float) -> None:
    """Copy a response body, giving up on the URL once ``deadline`` has passed.

    ``read1`` returns what has arrived; ``read`` would wait for a full block,
    which a slow enough server never fills in time to check the clock.
    """
    while block := response.read1(1024 * 1024):
        output.write(block)
        if time.monotonic() > deadline:
            raise UnavailableSource(f"{url} was still downloading after {FETCH_BUDGET_SECONDS} seconds")


def fetch(url: str, destination: Path, expected_sha512: str | None = None) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "utah-packages-source-pipeline/1"})
    last: Exception | None = None
    deadline = time.monotonic() + FETCH_BUDGET_SECONDS
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response, destination.open("wb") as output:
                headers = getattr(response, "headers", None)
                content_type = headers.get_content_type() if headers is not None else ""
                copy_within(response, output, url, deadline)
            if destination.stat().st_size == 0:
                raise EmptyDownload(f"{url} returned an empty body")
            # The copy stops at the end of the stream, so a reply cut off before its
            # Content-Length does not raise by itself: what arrived would pass
            # the archive-magic check and fail later as a SHA-512 mismatch,
            # which reads like a re-rolled tarball. A compressed body is
            # skipped because its Content-Length is the encoded size. The short
            # body is the outage it is: retried, then the next URL is tried.
            declared = headers.get("Content-Length") if headers is not None else None
            if declared is not None and declared.isdigit() and not headers.get("Content-Encoding"):
                missing = int(declared) - destination.stat().st_size
                if missing > 0:
                    raise http.client.IncompleteRead(b"", missing)
            path = urllib.parse.urlsplit(url).path
            if content_type == "text/html" and not path.endswith((".html", ".htm")):
                raise ChallengePage(f"{url} returned an HTML page instead of the file ({describe_body(destination, content_type)})")
            if not matches_archive_magic(destination, path) and not (
                expected_sha512 and digest(destination, "sha512") == expected_sha512
            ):
                raise ChallengePage(
                    f"{url} returned bytes that are not the expected archive type ({describe_body(destination, content_type)})"
                )
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.IncompleteRead) as error:
            if not is_transport_failure(error):
                # The server answered (404/410) or the request itself is wrong
                # (bad certificate, unknown scheme): retrying cannot help, and
                # it is not an outage.
                raise RuntimeError(f"failed to fetch {url}: {error}") from error
            last = error
        except EmptyDownload as error:
            last = error
        if attempt < FETCH_ATTEMPTS:
            time.sleep(2 ** attempt)
    raise UnavailableSource(f"failed to fetch {url} after {FETCH_ATTEMPTS} attempts: {last}") from last


def fetch_required(url: str, destination: Path, what: str, expected_sha512: str | None = None) -> None:
    """Fetch an input that verification depends on; an outage here is fatal.

    A signature, checksum manifest or bundled source that cannot be fetched
    means the package cannot be verified, so it is rejected, never reported as
    merely unavailable.
    """
    try:
        fetch(url, destination, expected_sha512=expected_sha512)
    except UnavailableSource as error:
        raise RuntimeError(f"{what} could not be fetched: {error}") from error


def fetch_with_fallbacks(
    urls: list[str], destination: Path, expected_sha512: str | None = None, mismatches: list[dict] | None = None
) -> str:
    """Fetch the upstream source first, falling back on any fetch failure.

    A fallback is an availability mirror, never a replacement for integrity:
    the caller still validates the configured SHA-512 (and, where present, the
    upstream signature/checksum manifest).

    With ``expected_sha512``, a file with another digest is never returned:
    the next URL is tried, so only the locked bytes can be accepted. Each one
    is added to ``mismatches``, because a mismatch can also mean a tampered
    upstream and a green build must not hide it (utah-packages#1604).

    Every URL is tried. The entry is only "unavailable" when every URL failed
    with an outage; if any of them failed permanently (a 404 on the primary,
    say), the failure is fatal and actionable.
    """
    errors: list[str] = []
    all_unavailable = True
    for url in urls:
        try:
            fetch(url, destination, expected_sha512=expected_sha512)
            if expected_sha512 and (actual := digest(destination, "sha512")) != expected_sha512:
                if mismatches is not None:
                    mismatches.append({"url": url, "expected": expected_sha512, "actual": actual})
                raise RuntimeError(f"SHA-512 mismatch: expected {expected_sha512}, got {actual}")
            return url
        except RuntimeError as error:
            all_unavailable = all_unavailable and isinstance(error, UnavailableSource)
            errors.append(f"{url}: {error}")
    message = "all source URLs failed: " + "; ".join(errors)
    raise UnavailableSource(message) if all_unavailable else SourceFetchError(message)


def verify_signature(package: dict, target: Path, directory: Path) -> None:
    key, signature_url = package.get("gpg_key"), package.get("signature_url")
    if bool(key) != bool(signature_url):
        raise ValueError("gpg_key and signature_url must be configured together")
    if not key:
        return
    signature = directory / f"{target.name}.asc"
    fetch_required(signature_url, signature, "signature")
    key_path = Path(key)
    if not key_path.is_file():
        raise ValueError(f"configured GPG key does not exist: {key_path}")
    with __import__("tempfile").TemporaryDirectory(prefix="source-pipeline-gpg-") as home:
        environment = {"GNUPGHOME": home}
        subprocess.run(["gpg", "--batch", "--import", str(key_path)], check=True, env=environment, capture_output=True)
        subprocess.run(["gpg", "--batch", "--verify", str(signature), str(target)], check=True, env=environment, capture_output=True)


LOOKASIDE = "https://src.fedoraproject.org/repo/pkgs/rpms/{pkg}/{name}/sha512/{hash}/{name}"
LOOKASIDES = {
    "fedora": LOOKASIDE,
    "rpmfusion-free": "https://pkgs.rpmfusion.org/repo/pkgs/free/{pkg}/{name}/sha512/{hash}/{name}",
}


def generate_source(package: dict, target_dir: Path) -> Path:
    """Rebuild a generated Source0 from its pinned first-party input.

    Some recipes consume an archive no upstream publishes verbatim (a VCS
    snapshot, a stripped repack, a vendored bundle). Their lock entries carry
    a ``generate`` block naming the factory script instead of a ``url``; the
    script fetches pinned upstream input and deterministically produces the
    archive, which is then hash-verified below exactly like a downloaded one.
    Fedora's lookaside never supplies the primary payload.
    """
    name = package["name"]
    script = Path(package["generate"]["script"])
    if not script.is_file():
        raise ValueError(f"generation script does not exist: {script}")
    if not package.get("filename"):
        raise ValueError(f"generated source entry for {name} requires a filename")
    package_dir = Path("packages") / package["name"]
    if not package_dir.is_dir():
        raise ValueError(f"package recipe directory does not exist: {package_dir}")
    scratch = target_dir / ".generate"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    try:
        subprocess.run(
            [sys.executable, str(script), name, str(package_dir), str(scratch)],
            check=True,
            timeout=GENERATE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"generation of {name} did not finish within {GENERATE_TIMEOUT_SECONDS}s") from None
    except subprocess.CalledProcessError as error:
        # Only the generator's dedicated exit means "upstream unreachable". Any
        # other non-zero exit -- a moved tag, an input archive mismatch, a git
        # or tool failure -- is fatal.
        if error.returncode == EXIT_UPSTREAM_UNREACHABLE:
            raise UnavailableSource(f"generation of {name} could not reach its upstream") from None
        raise RuntimeError(f"generation of {name} failed (exit {error.returncode})") from None
    produced = scratch / package["filename"]
    if not produced.is_file():
        raise ValueError(f"generation did not produce {package['filename']}")
    return produced


def source_manifest(package: dict) -> list[tuple[str, str]]:
    """Return the Fedora lookaside filenames and SHA-512 digests."""
    manifest = Path("packages") / package["name"] / "sources"
    if not manifest.is_file():
        return []
    entries = []
    for line in manifest.read_text().splitlines():
        match = SHA512_SOURCES_LINE.fullmatch(line.strip())
        if match:
            entries.append(match.groups())
    return entries


def bundled_sources(package: dict, target_dir: Path, already: str) -> list[str]:
    """Fetch the sources a spec carries that upstream does not publish.

    Several specs bundle tarballs that only exist in Fedora's lookaside cache --
    malcontent's Source2 is a gvdb snapshot with no upstream URL at all -- and
    the dist-git checkout records them in a `sources` file rather than in the
    spec. Nothing fetched them, so `%prep` would have died on

        tar -xf /.../gvdb.tar.xz: No such file or directory

    the moment the buildroot resolved. Each entry names its own SHA-512 and the
    lookaside is addressed by that hash, so the URL is only satisfiable by the
    exact bytes recorded here.
    """
    fetched = []
    for filename, expected in source_manifest(package):
        if filename == already:  # Source0 comes from upstream, with its own checks.
            continue
        template = LOOKASIDES[package.get("lookaside", "fedora")]
        url = template.format(pkg=package.get("dist_git_name", package["name"]),
                              name=filename, hash=expected)
        candidate = target_dir / f"{filename}.candidate"
        fetch_required(url, candidate, f"bundled source {filename}", expected_sha512=expected)
        actual = digest(candidate, "sha512")
        if actual != expected:
            candidate.unlink(missing_ok=True)
            raise ValueError(f"SHA-512 mismatch for {filename}: expected {expected}, got {actual}")
        candidate.replace(target_dir / filename)
        fetched.append(filename)
    return fetched


def verify_staged_sources(package: dict, package_root: Path) -> list[str]:
    """Fail if Packit changed any source after the verification gate."""
    package_dir = package_root / package["name"]
    if package.get("no_upstream_source"):
        # Nothing was fetched, so there is nothing to re-verify. The fetch path
        # below already refuses such an entry that carries a sha512, so reading
        # one here raised KeyError instead: color-filesystem got through
        # `packit srpm` and died in this gate. A spec with no Source line puts
        # nothing but itself in the SRPM, and the placeholder archive
        # tools/packit_source0.py writes to satisfy Packit is not a source.
        return []
    expected_sources = {
        package.get("filename", ""): package["sha512"].lower(),
        **dict(source_manifest(package)),
    }
    verified = []
    for filename, expected in expected_sources.items():
        if not filename:
            continue
        source = package_dir / filename
        if not source.is_file():
            raise ValueError(f"staged source does not exist: {source}")
        actual = digest(source, "sha512")
        if actual != expected:
            raise ValueError(
                f"SHA-512 mismatch for {source}: expected {expected}, got {actual}"
            )
        verified.append(str(source))
    return verified


def stage_for_packit(package: dict, sources: list[Path], package_root: Path) -> list[str]:
    """Copy verified sources beside the package spec for `packit srpm`."""
    package_dir = package_root / package["name"]
    if not package_dir.is_dir():
        raise ValueError(f"package recipe directory does not exist: {package_dir}")
    staged = []
    for source in sources:
        destination = package_dir / source.name
        shutil.copy2(source, destination)
        staged.append(str(destination))
    return staged



def selected(locks: dict[str, dict], name: str | None) -> list[dict]:
    if name is None:
        return list(locks.values())
    if name not in locks:
        raise SystemExit(f"package is not configured for direct upstream tracking: {name}")
    return [locks[name]]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("package", nargs="?")
    parser.add_argument("--config", type=Path, default=Path("config/upstream-sources.json"))
    parser.add_argument("--output", type=Path, default=Path("sources"))
    parser.add_argument("--report-dir", type=Path, default=Path("reports/source-pipeline"))
    parser.add_argument(
        "--stage-into",
        type=Path,
        help="copy accepted source files beside each package spec for Packit",
    )
    parser.add_argument(
        "--verify-staged",
        type=Path,
        help="verify that Packit did not change sources staged beside the spec",
    )
    args = parser.parse_args()
    locks = load_source_locks(args.config)
    if args.verify_staged:
        for package in selected(locks, args.package):
            verified = verify_staged_sources(package, args.verify_staged)
            print(json.dumps({"package": package["name"], "verified": verified}, sort_keys=True))
        return 0
    succeeded = True
    # Tolerating an outage only makes sense for the whole-inventory audit:
    # a named package is being fetched for a build, which cannot proceed
    # without its source.
    full_inventory = args.package is None
    unavailable: list[dict] = []
    for package in selected(locks, args.package):
        if package.get("no_upstream_source"):
            # A handful of recipes ship no archive at all: color-filesystem
            # creates four directories and an rpm macro file, so its spec has
            # no Source line and its dist-git records no sources. There is
            # nothing to download and nothing to verify, and inventing a URL
            # to satisfy the shape of an entry would be a lie in the lock
            # file. Still create the output directory, because the build
            # stages it unconditionally.
            name = package["name"]
            for key in ("url", "url_template", "sha512", "fallback_urls", "generate"):
                if key in package:
                    raise SystemExit(f"{name}: a no_upstream_source entry must not carry {key}")
            (args.output / name).mkdir(parents=True, exist_ok=True)
            report = {
                "package": name,
                "checked_at": datetime.now(UTC).isoformat(),
                "result": "accepted",
                "no_upstream_source": True,
            }
            args.report_dir.mkdir(parents=True, exist_ok=True)
            (args.report_dir / f"{name}.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
            print(json.dumps(report, sort_keys=True))
            continue
        missing = {"name", "sha512"} - package.keys()
        if missing:
            raise SystemExit(f"invalid direct-source entry: missing {', '.join(sorted(missing))}")
        generate = package.get("generate")
        if generate is not None:
            if "url" in package or "url_template" in package or package.get("fallback_urls"):
                raise SystemExit(
                    f"invalid generated-source entry for {package['name']}: "
                    "must not carry url/url_template/fallback_urls"
                )
            if not package.get("filename"):
                raise SystemExit("invalid generated-source entry: require filename")
            url = None
        elif "url" in package:
            url = package["url"]
        elif "url_template" in package and "version" in package:
            url = package["url_template"].format(version=package["version"])
        else:
            raise SystemExit("invalid direct-source entry: require url or url_template plus version")
        name, expected = package["name"], package["sha512"].lower()
        target_dir = args.output / name
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = package.get("filename") or Path(urllib.parse.urlparse(url).path).name or f"{name}.source"
        candidate = target_dir / f"{filename}.candidate"
        fallback_urls = package.get("fallback_urls", [])
        if generate is None and (
            not isinstance(fallback_urls, list) or not all(isinstance(item, str) and item for item in fallback_urls)
        ):
            raise SystemExit("invalid direct-source entry: fallback_urls must be a list of non-empty URLs")
        report: dict[str, object] = {"package": name, "checked_at": datetime.now(UTC).isoformat()}
        if url is not None:
            report["url"] = url
        mismatches: list[dict] = []
        infra_failure = False
        try:
            if generate is not None:
                produced = generate_source(package, target_dir)
                produced.replace(candidate)
                resolved_url = f"generated:{generate['script']}"
            else:
                resolved_url = fetch_with_fallbacks([url, *fallback_urls], candidate, expected, mismatches)
            actual = digest(candidate, "sha512")
            if actual != expected:
                raise ValueError(f"SHA-512 mismatch: expected {expected}, got {actual}")
            verify_signature(package, candidate, target_dir)
            if checksum_url := package.get("sha256_url"):
                checksum_file = target_dir / "upstream.sha256"
                fetch_required(checksum_url, checksum_file, "SHA-256 manifest")
                expected_sha256 = digest(candidate, "sha256")
                if expected_sha256 not in checksum_file.read_text(errors="replace"):
                    raise ValueError("download is absent from the upstream SHA-256 manifest")
            # Bundled sources are verification inputs too: fetch them before
            # Source0 is promoted, so a failure never leaves a fresh final
            # artifact behind a rejected report.
            bundled = bundled_sources(package, target_dir, filename)
            final = target_dir / filename
            candidate.replace(final)
            verification = (
                "signature"
                if package.get("signature_url")
                else "sha256-manifest"
                if package.get("sha256_url")
                else "sha512"
            )
            report.update({
                "result": "accepted",
                "sha512": actual,
                "file": str(final),
                "resolved_url": resolved_url,
                "verification": verification,
                "checksum_only": verification != "signature",
            })
            if bundled:
                report["bundled"] = bundled
            if args.stage_into:
                source_files = [final, *(target_dir / item for item in bundled)]
                report["staged"] = stage_for_packit(package, source_files, args.stage_into)
        except UnavailableSource as error:
            # The primary source's host never answered. In the full audit this
            # is recorded and the run continues, so one outage cannot block the
            # rest of the inventory; integrity failures still fail closed.
            candidate.unlink(missing_ok=True)
            unavailable.append({"package": name, "error": str(error), **({"url": url} if url else {})})
            report.update({"result": "unavailable", "error": str(error)})
            if not full_inventory:
                succeeded = False
                infra_failure = True
        except Exception as error:  # Do not replace an accepted source.
            candidate.unlink(missing_ok=True)
            succeeded = False
            report.update({"result": "rejected", "error": str(error)})
            if not full_inventory and isinstance(error, SourceFetchError):
                infra_failure = True
        if mismatches:
            report["mismatches"] = mismatches
        args.report_dir.mkdir(parents=True, exist_ok=True)
        (args.report_dir / f"{name}.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        if infra_failure:
            # The build never started, so mark the source fetch failure for
            # build-stage.yml and bump_gate.py holdable (#1661). A checksum
            # mismatch on the main source still fails the build and blocks the
            # merge; the marker only stops the version from being held.
            (args.report_dir / "infra-failure").write_text("source fetch\n")
        print(json.dumps(report, sort_keys=True))
    if full_inventory:
        report_unavailable(unavailable, args.report_dir)
    return 0 if succeeded else 1


def report_unavailable(unavailable: list[dict], report_dir: Path) -> None:
    """Make an incomplete audit visible beyond the job log.

    ``unavailable.json`` is always written for a full-inventory run, so an
    empty list positively records that every source was checked. The job
    summary names each package that was not, so a green run still shows it.
    """
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "unavailable.json").write_text(json.dumps(unavailable, indent=2, sort_keys=True) + "\n")
    if not unavailable:
        return
    names = ", ".join(item["package"] for item in unavailable)
    print(f"source-pipeline: audit incomplete, {len(unavailable)} package(s) unavailable (upstream unreachable): {names}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as handle:
            handle.write(
                f"### Source audit incomplete: {len(unavailable)} upstream(s) unreachable\n\n"
                "These sources were not verified this run. Re-run once the host is back, "
                "or add a verified `fallback_urls` mirror.\n\n"
                + "".join(f"- `{item['package']}`: {item['error']}\n" for item in unavailable)
            )


if __name__ == "__main__":
    sys.exit(main())
