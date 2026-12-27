#!/usr/bin/env python3
"""Pull, verify, and extract the published factory RPM repository for Konflux.

GitHub Actions loads the signed factory image (ghcr.io/projectbluefin/utah-packages)
through .github/actions/load-factory-repo before every build. Konflux builds
read the same repository from the shared cache workspace (factory/).

This tool puts that extraction in the repository so a cluster can seed or
refresh factory/ reproducibly with the same trust gate build-stage.yml uses:

1. Require a digest-pinned image reference (repo@sha256:...), or resolve a
   mutable tag to its immutable digest first when --resolve-tag is given.
2. Verify that exact digest with keyless cosign (v2.4.1, checksum-pinned)
   against GitHub Actions OIDC and this repository's publish workflows before
   fetching any image layers.
3. Fetch the manifest and every layer blob by digest via oras, verifying each
   SHA-256 digest and safely extracting /repository into a digest-keyed release
   directory.
4. Atomically flip the output symlink (e.g. <cache>/factory ->
   factory-releases/<sha256>) so concurrent builds pinned to the previous
   digest keep running cleanly until pruned.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path, PurePosixPath

DEFAULT_REPOSITORY = "projectbluefin/utah-packages"
DEFAULT_SIGNER_REF = "refs/heads/main"
OIDC_ISSUER = "https://token.actions.githubusercontent.com"

# Same cosign release and checksum as .github/actions/load-factory-repo,
# .github/workflows/canary.yml, and .github/workflows/publish-repository.yml.
COSIGN_VERSION = "v2.4.1"
COSIGN_URL = (
    f"https://github.com/sigstore/cosign/releases/download/{COSIGN_VERSION}/"
    "cosign-linux-amd64"
)
COSIGN_SHA256 = "8b24b946dd5809c6bd93de08033bcf6bc0ed7d336b7785787c080f574b89249b"

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
DIGEST_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
MARKER_NAME = ".factory-digest"
RELEASES_DIR_NAME = "factory-releases"

ATTEMPTS = 3
RETRY_BASE_SECONDS = 5
BLOB_FETCH_MIN_TIMEOUT_SECONDS = 1800
BLOB_FETCH_MAX_TIMEOUT_SECONDS = 14400
BLOB_FETCH_FLOOR_BYTES_PER_SECOND = 1024 * 1024  # 1 MiB/s floor for large layers

# Transient Sigstore/Rekor/network errors that may clear on retry; verification
# mismatches and missing signatures fail immediately on attempt 1.
COSIGN_TRANSIENT_RE = re.compile(
    r"giving up after [0-9]+ attempt|"
    r"\[(429|500|502|503|504)\]|"
    r"(http|status|code)[\s:=]+(429|500|502|503|504)([^0-9]|$)|"
    r"internal server error|service unavailable|bad gateway|gateway timeout|"
    r"too many requests|i/o timeout|context deadline exceeded|"
    r"tls handshake timeout|connection reset|connection refused|"
    r"temporary failure|unexpected eof|:[\s]+eof($|\s)",
    re.IGNORECASE,
)


def strip_tag(ref: str) -> str:
    """Remove a trailing :tag from an image reference without disturbing :port."""
    ref = ref.strip()
    if not ref or any(ch.isspace() for ch in ref) or "@" in ref:
        raise ValueError(f"invalid image tag reference: {ref!r}")
    last_slash = ref.rfind("/")
    last_colon = ref.rfind(":")
    repo = ref[:last_colon] if last_colon > last_slash else ref
    if not repo or repo.endswith("/"):
        raise ValueError(f"invalid image repository in reference: {ref!r}")
    return repo


def parse_pinned_image(ref: str) -> tuple[str, str]:
    """Return (repo, sha256:<64 hex>) for a digest-pinned image reference.

    Rejects mutable tag-only references so cosign verification and OCI fetches
    always operate on one immutable digest.
    """
    ref = ref.strip()
    if not ref or any(ch.isspace() for ch in ref):
        raise ValueError(f"factory image must be pinned by digest, got {ref!r}")
    if ref.count("@") != 1:
        raise ValueError(
            f"factory image must be pinned by digest (@sha256:<64 hex>), got {ref!r}"
        )
    name_part, digest = ref.split("@", 1)
    if not DIGEST_RE.fullmatch(digest):
        raise ValueError(
            f"factory image digest must match sha256:<64 hex>, got {digest!r}"
        )
    repo = strip_tag(name_part)
    return repo, digest


def _escape_re2_literal(value: str) -> str:
    """Escape regex metacharacters for Go RE2 (cosign --certificate-identity-regexp)."""
    out: list[str] = []
    for ch in value:
        if ch == ".":
            out.append("[.]")
        elif ch in "+*?()|[]{}^$\\":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def signer_identity_regexp(
    repository: str = DEFAULT_REPOSITORY,
    signer_ref: str = DEFAULT_SIGNER_REF,
) -> str:
    """Certificate identity regexp matching build-stage.yml / load-factory-repo."""
    repository = repository.strip()
    signer_ref = signer_ref.strip()
    if not repository or "/" not in repository or any(ch.isspace() for ch in repository):
        raise ValueError(f"invalid GitHub repository {repository!r}")
    if not signer_ref or not signer_ref.startswith("refs/") or any(ch.isspace() for ch in signer_ref):
        raise ValueError(
            f"signer_ref must be an explicit git ref (e.g. refs/heads/main), got {signer_ref!r}"
        )
    escaped_repo = _escape_re2_literal(repository)
    escaped_ref = _escape_re2_literal(signer_ref)
    return (
        f"^https://github[.]com/{escaped_repo}/[.]github/workflows/"
        f"(rebuild-rpms|publish-repository)[.]yml@{escaped_ref}$"
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _run_with_retries(
    cmd: list[str],
    *,
    timeout: int,
    text: bool = True,
    cleanup=None,
) -> subprocess.CompletedProcess:
    for attempt in range(1, ATTEMPTS + 1):
        if cleanup is not None and attempt > 1:
            cleanup()
        try:
            return subprocess.run(
                cmd,
                check=True,
                capture_output=True,
                text=text,
                timeout=timeout,
            )
        except (subprocess.SubprocessError, OSError) as error:
            detail = getattr(error, "stderr", None) or str(error)
            if isinstance(detail, bytes):
                detail = detail.decode("utf-8", errors="replace")
            print(
                f"attempt {attempt}/{ATTEMPTS} failed ({cmd[0]}): {detail.strip()}",
                file=sys.stderr,
            )
            if attempt == ATTEMPTS:
                raise
            time.sleep(RETRY_BASE_SECONDS * attempt)
    raise AssertionError("unreachable")


def resolve_tag(tag_ref: str, *, oras: str = "oras") -> tuple[str, str]:
    """Resolve a mutable tag reference to (repo, sha256:<digest>) via oras."""
    tag_ref = tag_ref.strip()
    if "@" in tag_ref:
        return parse_pinned_image(tag_ref)
    repo = strip_tag(tag_ref)
    result = _run_with_retries([oras, "resolve", tag_ref], timeout=60, text=True)
    digest = result.stdout.strip()
    if not DIGEST_RE.fullmatch(digest):
        raise RuntimeError(f"oras resolve {tag_ref!r} returned unexpected digest {digest!r}")
    return repo, digest


def ensure_cosign(cosign_path: str | None, tmp_dir: Path) -> str:
    """Return a usable cosign binary, downloading the checksum-pinned release if needed."""
    if cosign_path:
        path = Path(cosign_path)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RuntimeError(f"cosign binary not executable: {cosign_path}")
        return str(path)
    found = shutil.which("cosign")
    if found:
        return found

    tmp_dir.mkdir(parents=True, exist_ok=True)
    dest = tmp_dir / "cosign"
    digest = hashlib.sha256()
    for attempt in range(1, ATTEMPTS + 1):
        digest = hashlib.sha256()
        try:
            with urllib.request.urlopen(COSIGN_URL, timeout=60) as response, dest.open("wb") as out:
                while chunk := response.read(256 * 1024):
                    digest.update(chunk)
                    out.write(chunk)
            break
        except OSError as error:
            dest.unlink(missing_ok=True)
            print(
                f"attempt {attempt}/{ATTEMPTS} to download cosign failed: {error}",
                file=sys.stderr,
            )
            if attempt == ATTEMPTS:
                raise
            time.sleep(RETRY_BASE_SECONDS * attempt)

    actual = digest.hexdigest()
    if actual != COSIGN_SHA256:
        dest.unlink(missing_ok=True)
        raise RuntimeError(
            f"cosign checksum mismatch: expected {COSIGN_SHA256}, got {actual}"
        )
    dest.chmod(0o755)
    return str(dest)


def verify_signature(
    cosign_bin: str,
    pinned_ref: str,
    *,
    repository: str = DEFAULT_REPOSITORY,
    signer_ref: str = DEFAULT_SIGNER_REF,
) -> None:
    """Verify the digest-pinned factory image's keyless cosign signature."""
    # Re-validate that we never verify a mutable tag.
    parse_pinned_image(pinned_ref)
    identity = signer_identity_regexp(repository, signer_ref)
    cmd = [
        cosign_bin,
        "verify",
        pinned_ref,
        "--certificate-oidc-issuer",
        OIDC_ISSUER,
        "--certificate-identity-regexp",
        identity,
    ]
    for attempt in range(1, ATTEMPTS + 1):
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            return
        combined = f"{result.stdout}\n{result.stderr}".strip()
        if attempt < ATTEMPTS and COSIGN_TRANSIENT_RE.search(combined):
            print(
                f"cosign verify attempt {attempt}/{ATTEMPTS} hit transient error; retrying",
                file=sys.stderr,
            )
            time.sleep(RETRY_BASE_SECONDS * attempt)
            continue
        raise RuntimeError(
            f"cosign verification failed for {pinned_ref} (exit {result.returncode}):\n{combined}"
        )


def _select_platform_digest(index: dict, *, arch: str = "amd64", os_name: str = "linux") -> str:
    manifests = index.get("manifests")
    if not isinstance(manifests, list) or not manifests:
        raise RuntimeError("image index contains no manifests")
    candidates = []
    for entry in manifests:
        annotations = entry.get("annotations") or {}
        if annotations.get("vnd.docker.reference.type") == "attestation-manifest":
            continue
        platform = entry.get("platform") or {}
        if platform.get("os") == "unknown" and platform.get("architecture") == "unknown":
            continue
        if platform.get("os") == os_name and platform.get("architecture") == arch:
            digest = entry.get("digest", "")
            if DIGEST_RE.fullmatch(digest):
                return digest
        candidates.append(entry)
    if len(candidates) == 1:
        digest = candidates[0].get("digest", "")
        if DIGEST_RE.fullmatch(digest):
            return digest
    raise RuntimeError(f"no {os_name}/{arch} manifest found in image index")


def fetch_manifest(repo: str, digest: str, *, oras: str = "oras") -> dict:
    """Fetch an OCI image manifest by digest and verify its SHA-256."""
    if not DIGEST_RE.fullmatch(digest):
        raise ValueError(f"invalid manifest digest: {digest!r}")
    ref = f"{repo}@{digest}"
    result = _run_with_retries([oras, "manifest", "fetch", ref], timeout=60, text=False)
    raw = result.stdout
    actual = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    if actual != digest:
        raise RuntimeError(f"manifest digest mismatch for {ref}: got {actual}")
    doc = json.loads(raw.decode("utf-8"))
    if "manifests" in doc and "layers" not in doc:
        child = _select_platform_digest(doc)
        return fetch_manifest(repo, child, oras=oras)
    layers = doc.get("layers")
    if not isinstance(layers, list) or not layers:
        raise RuntimeError(f"manifest {ref} has no layers")
    return doc


def blob_fetch_timeout(size: int | None = None) -> int:
    """Return a per-attempt timeout in seconds for fetching one OCI layer blob.

    Uses at least BLOB_FETCH_MIN_TIMEOUT_SECONDS (30m) and scales up from the
    manifest layer's byte size assuming a conservative 1 MiB/s floor (capped at
    BLOB_FETCH_MAX_TIMEOUT_SECONDS) so multi-gigabyte factory layers do not get
    killed and restarted from zero on slower links.
    """
    if isinstance(size, int) and not isinstance(size, bool) and size > 0:
        scaled = (
            size + BLOB_FETCH_FLOOR_BYTES_PER_SECOND - 1
        ) // BLOB_FETCH_FLOOR_BYTES_PER_SECOND
        return min(
            BLOB_FETCH_MAX_TIMEOUT_SECONDS,
            max(BLOB_FETCH_MIN_TIMEOUT_SECONDS, scaled),
        )
    return BLOB_FETCH_MIN_TIMEOUT_SECONDS


def fetch_blob(
    repo: str,
    digest: str,
    dest: Path,
    *,
    oras: str = "oras",
    size: int | None = None,
    timeout: int | None = None,
) -> None:
    """Fetch a layer blob by digest via oras and verify its SHA-256."""
    if not DIGEST_RE.fullmatch(digest):
        raise ValueError(f"invalid layer digest: {digest!r}")
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0
    ):
        raise ValueError(f"invalid blob fetch timeout: {timeout!r}")
    ref = f"{repo}@{digest}"
    _run_with_retries(
        [oras, "blob", "fetch", "--output", str(dest), ref],
        timeout=timeout if timeout is not None else blob_fetch_timeout(size),
        text=True,
        cleanup=lambda: dest.unlink(missing_ok=True),
    )
    actual = sha256_file(dest)
    if actual != digest:
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"layer blob digest mismatch for {ref}: got {actual}")


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _normalize_repo_parts(member_name: str) -> tuple[str, ...] | None:
    """Return path components inside /repository, or None if outside /repository."""
    cleaned = member_name.lstrip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned == ".":
        return None
    parts = PurePosixPath(cleaned).parts
    if ".." in parts:
        raise RuntimeError(f"refusing tar entry with parent traversal: {member_name!r}")
    if parts[0] != "repository":
        return None
    return parts[1:]


def _open_layer_tar(blob_path: Path, media_type: str, tmp_dir: Path) -> tarfile.TarFile:
    with blob_path.open("rb") as handle:
        magic = handle.read(4)
    if media_type.endswith("+zstd") or magic == b"\x28\xb5\x2f\xfd":
        uncompressed = tmp_dir / f"{blob_path.name}.tar"
        try:
            import zstandard  # type: ignore[import-not-found]
        except ImportError:
            subprocess.run(
                ["zstd", "-dc", str(blob_path)],
                check=True,
                stdout=uncompressed.open("wb"),
                timeout=300,
            )
        else:
            dctx = zstandard.ZstdDecompressor()
            with blob_path.open("rb") as src, uncompressed.open("wb") as dst:
                dctx.copy_stream(src, dst)
        return tarfile.open(uncompressed, "r:")
    return tarfile.open(blob_path, "r:*")


def extract_repository_layer(
    blob_path: Path,
    target_dir: Path,
    *,
    media_type: str = "",
    tmp_dir: Path | None = None,
) -> None:
    """Safely extract /repository entries from one OCI image layer into target_dir."""
    root_resolved = target_dir.resolve()
    own_tmp = tempfile.TemporaryDirectory() if tmp_dir is None else None
    scratch = Path(own_tmp.name) if own_tmp is not None else tmp_dir
    assert scratch is not None
    try:
        with _open_layer_tar(blob_path, media_type, scratch) as tar:
            for member in tar.getmembers():
                rel_parts = _normalize_repo_parts(member.name)
                if not rel_parts:
                    continue
                leaf = rel_parts[-1]
                parent_dir = (target_dir / Path(*rel_parts[:-1])).resolve()
                if not parent_dir.is_relative_to(root_resolved):
                    raise RuntimeError(f"tar entry escapes target directory: {member.name!r}")

                if leaf == ".wh..wh..opq":
                    if parent_dir.is_dir():
                        for child in list(parent_dir.iterdir()):
                            _remove_path(child)
                    continue
                if leaf.startswith(".wh."):
                    victim = parent_dir / leaf[4:]
                    if victim.resolve().is_relative_to(root_resolved):
                        _remove_path(victim)
                    continue

                dest = parent_dir / leaf
                if member.isdir():
                    if dest.is_symlink() or dest.is_file():
                        dest.unlink()
                    dest.mkdir(parents=True, exist_ok=True)
                    dest.chmod(0o755)
                elif member.isfile():
                    parent_dir.mkdir(parents=True, exist_ok=True)
                    _remove_path(dest)
                    src = tar.extractfile(member)
                    if src is None:
                        raise RuntimeError(f"could not read file entry {member.name!r}")
                    with src, dest.open("wb") as out:
                        shutil.copyfileobj(src, out, length=1024 * 1024)
                    dest.chmod(0o644)
                elif member.issym():
                    if member.linkname.startswith("/"):
                        raise RuntimeError(
                            f"refusing absolute symlink in layer: {member.name!r} -> {member.linkname!r}"
                        )
                    resolved_link = (parent_dir / member.linkname).resolve()
                    if not resolved_link.is_relative_to(root_resolved):
                        raise RuntimeError(
                            f"refusing escaping symlink in layer: {member.name!r} -> {member.linkname!r}"
                        )
                    parent_dir.mkdir(parents=True, exist_ok=True)
                    _remove_path(dest)
                    dest.symlink_to(member.linkname)
                elif member.islnk():
                    link_parts = _normalize_repo_parts(member.linkname)
                    if not link_parts:
                        raise RuntimeError(
                            f"refusing hardlink outside /repository: {member.name!r} -> {member.linkname!r}"
                        )
                    link_source = (target_dir / Path(*link_parts)).resolve()
                    if not link_source.is_relative_to(root_resolved) or not link_source.is_file():
                        raise RuntimeError(
                            f"refusing invalid hardlink target: {member.name!r} -> {member.linkname!r}"
                        )
                    parent_dir.mkdir(parents=True, exist_ok=True)
                    _remove_path(dest)
                    os.link(link_source, dest)
                else:
                    raise RuntimeError(f"refusing unsupported tar entry type: {member.name!r}")
    finally:
        if own_tmp is not None:
            own_tmp.cleanup()


def is_valid_release(release_dir: Path, pinned_ref: str) -> bool:
    marker = release_dir / MARKER_NAME
    if not marker.is_file() or marker.read_text().strip() != pinned_ref:
        return False
    if not (release_dir / "repodata" / "repomd.xml").is_file():
        return False
    return any(release_dir.rglob("*.rpm"))


def _flip_symlink(output: Path, rel_target: Path) -> None:
    tmp_link = output.parent / f".{output.name}.next.{os.getpid()}"
    tmp_link.unlink(missing_ok=True)
    os.symlink(rel_target, tmp_link)
    try:
        if output.exists() and not output.is_symlink() and output.is_dir():
            # Migrating from a pre-existing plain directory (e.g. trial copy).
            backup = output.parent / f".{output.name}.old.{os.getpid()}"
            _remove_path(backup)
            os.rename(output, backup)
            try:
                os.replace(tmp_link, output)
            except Exception:
                os.rename(backup, output)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        else:
            os.replace(tmp_link, output)
    except Exception:
        tmp_link.unlink(missing_ok=True)
        raise


def _prune_old_releases(releases_dir: Path, active: Path, *, keep: int) -> None:
    keep = max(1, keep)
    candidates = [
        entry
        for entry in releases_dir.iterdir()
        if entry.is_dir() and not entry.is_symlink() and DIGEST_HEX_RE.fullmatch(entry.name)
    ]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    kept = {active.resolve()}
    for entry in candidates:
        resolved = entry.resolve()
        if resolved in kept:
            continue
        if len(kept) < keep:
            kept.add(resolved)
            continue
        shutil.rmtree(entry, ignore_errors=True)


def sync_factory_repo(
    *,
    output: Path,
    image: str | None = None,
    resolve_tag_ref: str | None = None,
    repository: str = DEFAULT_REPOSITORY,
    signer_ref: str = DEFAULT_SIGNER_REF,
    cosign_path: str | None = None,
    oras: str = "oras",
    keep: int = 2,
) -> tuple[str, int]:
    """Verify and extract the factory image into output; return (pinned_ref, rpm_count)."""
    if bool(image) == bool(resolve_tag_ref):
        raise ValueError("pass exactly one of image or resolve_tag_ref")
    if keep < 1:
        raise ValueError(f"keep must be >= 1, got {keep}")

    # Resolve parent without following an existing symlink at output itself.
    output_parent = output.parent.resolve()
    output_parent.mkdir(parents=True, exist_ok=True)
    output_path = output_parent / output.name

    if image:
        repo, digest = parse_pinned_image(image)
    else:
        assert resolve_tag_ref is not None
        repo, digest = resolve_tag(resolve_tag_ref, oras=oras)
    pinned_ref = f"{repo}@{digest}"
    digest_hex = digest.removeprefix("sha256:")

    with tempfile.TemporaryDirectory(prefix="konflux-factory-") as tmp_name:
        tmp_dir = Path(tmp_name)
        cosign_bin = ensure_cosign(cosign_path, tmp_dir)
        verify_signature(
            cosign_bin,
            pinned_ref,
            repository=repository,
            signer_ref=signer_ref,
        )

        releases_dir = output_parent / RELEASES_DIR_NAME
        releases_dir.mkdir(parents=True, exist_ok=True)
        release_dir = releases_dir / digest_hex
        rel_target = Path(RELEASES_DIR_NAME) / digest_hex

        if is_valid_release(release_dir, pinned_ref):
            _flip_symlink(output_path, rel_target)
            _prune_old_releases(releases_dir, release_dir, keep=keep)
            rpm_count = sum(1 for _ in release_dir.rglob("*.rpm"))
            return pinned_ref, rpm_count

        manifest = fetch_manifest(repo, digest, oras=oras)
        staging = Path(tempfile.mkdtemp(prefix=f".staging-{digest_hex[:12]}-", dir=releases_dir))
        staging.chmod(0o755)
        try:
            for index, layer in enumerate(manifest["layers"]):
                layer_digest = layer.get("digest", "")
                media_type = layer.get("mediaType", "")
                layer_size = layer.get("size")
                blob_path = tmp_dir / f"layer-{index}.blob"
                fetch_blob(repo, layer_digest, blob_path, oras=oras, size=layer_size)
                extract_repository_layer(
                    blob_path, staging, media_type=media_type, tmp_dir=tmp_dir
                )
                blob_path.unlink(missing_ok=True)

            repomd = staging / "repodata" / "repomd.xml"
            if not repomd.is_file():
                raise RuntimeError(
                    f"extracted factory image {pinned_ref} has no repodata/repomd.xml"
                )
            rpm_count = sum(1 for _ in staging.rglob("*.rpm"))
            if rpm_count == 0:
                raise RuntimeError(
                    f"extracted factory image {pinned_ref} contains no RPMs"
                )
            (staging / MARKER_NAME).write_text(f"{pinned_ref}\n")
            (staging / MARKER_NAME).chmod(0o644)

            if release_dir.exists():
                if is_valid_release(release_dir, pinned_ref):
                    shutil.rmtree(staging)
                else:
                    old = Path(
                        tempfile.mkdtemp(prefix=f".replace-{digest_hex[:12]}-", dir=releases_dir)
                    )
                    shutil.rmtree(old)
                    os.rename(release_dir, old)
                    os.rename(staging, release_dir)
                    shutil.rmtree(old, ignore_errors=True)
            else:
                os.rename(staging, release_dir)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

        _flip_symlink(output_path, rel_target)
        _prune_old_releases(releases_dir, release_dir, keep=keep)
        return pinned_ref, rpm_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Pull a digest-pinned published factory image, verify its cosign "
            "signature, and atomically extract /repository to --output."
        )
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--image",
        help="Digest-pinned factory image reference (<repo>@sha256:<64 hex>)",
    )
    source.add_argument(
        "--resolve-tag",
        help=(
            "Tag reference to resolve to a digest first (e.g. "
            "ghcr.io/projectbluefin/utah-packages:latest); verification and "
            "extraction still use the resolved digest only"
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination path for the extracted factory repository (e.g. <cache>/factory)",
    )
    parser.add_argument(
        "--repository",
        default=DEFAULT_REPOSITORY,
        help=f"GitHub repository expected in the cosign signer identity (default: {DEFAULT_REPOSITORY})",
    )
    parser.add_argument(
        "--signer-ref",
        default=DEFAULT_SIGNER_REF,
        help=f"Git ref expected in the cosign signer identity (default: {DEFAULT_SIGNER_REF})",
    )
    parser.add_argument(
        "--cosign",
        default=None,
        help="Path to cosign binary (default: PATH, else download checksum-pinned v2.4.1)",
    )
    parser.add_argument(
        "--oras",
        default="oras",
        help="Path to oras binary (default: oras)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=2,
        help="Number of extracted digest directories to retain for in-flight builds (default: 2)",
    )
    parser.add_argument(
        "--digest-file",
        type=Path,
        default=None,
        help="Write the verified repo@sha256:... reference here (no trailing newline)",
    )
    args = parser.parse_args(argv)

    try:
        pinned_ref, rpm_count = sync_factory_repo(
            output=args.output,
            image=args.image,
            resolve_tag_ref=args.resolve_tag,
            repository=args.repository,
            signer_ref=args.signer_ref,
            cosign_path=args.cosign,
            oras=args.oras,
            keep=args.keep,
        )
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if args.digest_file is not None:
        args.digest_file.parent.mkdir(parents=True, exist_ok=True)
        args.digest_file.write_text(pinned_ref)
    print(f"factory repository: {rpm_count} RPMs from {pinned_ref} -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
