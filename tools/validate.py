#!/usr/bin/env python3
"""Validate package-factory configuration."""

from __future__ import annotations

import json
import re
import sys
import urllib.parse
from pathlib import Path

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
# The only `sources` line form the factory accepts: the BSD-style SHA-512 pin
# that source_pipeline.source_manifest parses. Legacy Fedora dist-git lines
# pin the MD5 hash-first (`<32 hex>  file`), and the BSD form can name MD5 or
# another algorithm (`MD5 (file) = <hex>`). MD5 is collision-weak and the
# lookaside fetch path is gated only by the manifest's recorded digest.
# source_pipeline ignores every other form today, so such lines are inert;
# this check refuses them on a live tree so none can become a fetch path
# later (it pre-empts the md5 parsing proposed in open PR #351).
# SHA512_SOURCES_LINE is shared with source_pipeline so gate and parser agree.

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.buildroot_pin import parse as parse_buildroot_pin
from tools.check_suppressed_tests import main as check_suppressed_tests
from tools.bootstrap_upstream_sources import FEDORA_HOSTS
from tools.bump_gate import REVIEW_ONLY, load_review_only
from tools.package_inventory import inventory
from tools.source_lock_order import LOCK, order_error
from tools.source_pipeline import SHA512_SOURCES_LINE


def check_buildroot_drift(data: dict, pin_file: Path) -> None:
    """Fail when a locked buildroot is not the root prepare pulls.

    prepare pulls exactly what config/buildroot-image pins
    (tools/buildroot_pin.py). The lock names that root again, by digest, for
    the provenance manifest, so the two copies are compared here rather than
    trusted to stay equal. ``buildroot_pin.py set`` moves both, which keeps the
    weekly refresh pull request green; this is what catches a hand edit to
    either one.

    The comparison is the whole reference, tag and digest, and every locked
    root must be the pinned one: the factory runs one build root, so a second
    entry would attest a root nothing pulls. A missing pin is drift too -- the
    lock would then describe a root with nothing behind it.
    """
    if not pin_file.is_file():
        raise SystemExit(
            f"buildroot drift: the lock names a build root but there is no pin at {pin_file}"
        )
    try:
        pin = parse_buildroot_pin(pin_file.read_text())
    except ValueError as error:
        raise SystemExit(f"invalid build-root pin {pin_file}: {error}")
    for name, buildroot in data["buildroots"].items():
        if buildroot["image"] != pin:
            raise SystemExit(
                f"buildroot drift: {name} is locked to {buildroot['image']} but "
                f"{pin_file.name} pins {pin}; move both with tools/buildroot_pin.py set"
            )


def validate_buildroots(path: Path) -> None:
    if not path.is_file():
        raise SystemExit(f"missing buildroot lock: {path}")
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        raise SystemExit(f"invalid buildroot lock: {path}")
    if data.get("schema") != 1 or not isinstance(data.get("buildroots"), dict):
        raise SystemExit(f"invalid buildroot lock: {path}")
    if not data["buildroots"]:
        raise SystemExit(f"invalid buildroot lock: no buildroots defined in {path}")
    for name, buildroot in data["buildroots"].items():
        image = buildroot.get("image") if isinstance(buildroot, dict) else None
        if not isinstance(image, str) or "@sha256:" not in image:
            raise SystemExit(f"buildroot {name} image must be digest-pinned")
        packages = buildroot.get("packages", [])
        if not isinstance(packages, list):
            raise SystemExit(f"buildroot {name} packages must be a list")
        for package in packages:
            if not isinstance(package, dict) or not package.get("nevra"):
                raise SystemExit(f"buildroot {name} package locks must carry NEVRA entries")

    check_buildroot_drift(data, path.with_name("buildroot-image"))


def check_provenance(path: Path, data: dict) -> None:
    required = {"package", "branch", "remote", "commit", "tree", "imported_at"}
    if set(data) != required:
        raise SystemExit(f"invalid upstream provenance: {path}")
    if data["package"] != path.parent.name:
        raise SystemExit(f"provenance package does not match its recipe directory: {path}")
    if data["branch"] not in ("rawhide", "upstream", "master"):
        raise SystemExit(f"only rawhide, upstream or codec master imports are supported: {path}")
    if data["branch"] == "master" and data["remote"] not in (
        f"https://github.com/rpmfusion/{data['package']}.git",
        f"https://github.com/negativo17/{data['package']}.git",
    ):
        raise SystemExit(f"master imports require an RPM Fusion or negativo17 recipe remote: {path}")
    if data["branch"] == "upstream":
        # Direct-upstream recipes (e.g. liblc3plus, libfreeaptx,
        # pipewire-libs-extra) are imported from the project's own release
        # repository rather than Fedora dist-git. They carry a remote and
        # imported_at but no dist-git commit/tree; the verified source lock
        # lives in config/upstream-sources.json instead.
        for key in ("commit", "tree"):
            if data[key]:
                raise SystemExit(f"upstream import must not carry {key}: {path}")
        if not data.get("remote"):
            raise SystemExit(f"upstream import must name its upstream remote: {path}")
    else:
        # Recipe repositories pin an exact snapshot, including codec recipes
        # whose packaging upstream uses master rather than Fedora's rawhide.
        for key in ("commit", "tree"):
            if not data.get(key):
                raise SystemExit(f"{data['branch']} import must carry {key}: {path}")
            if not FULL_SHA.fullmatch(data[key]):
                raise SystemExit(f"{data['branch']} import must carry a full {key} SHA: {path}")


def fedora_primary_sources(path: Path) -> list[tuple[str, str]]:
    """(name, field) pairs whose source is Fedora infrastructure.

    `tools/source_pipeline.py` fetches the payload from `url` or `url_template`
    and a checksum manifest from `sha256_url`, and the GPG signature from
    `signature_url`, so an entry pointing at Fedora in any of these takes its
    bytes off the lookaside rather than the project's own release -- the one
    thing AGENTS.md and docs/targeting-hummingbird.md say the factory does not
    do. The SHA-512 lock still holds, so this is provenance, not integrity:
    Fedora belongs in `fallback_urls`, which source_pipeline already consults
    after an upstream transport failure, not in the primary position. Every
    field the pipeline fetches from is checked, and each pair reports which
    field triggered, so a rawhide URL in `url_template`, `sha256_url` or
    `signature_url` cannot slip past the ratchet the way one in `url` cannot.
    """
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        raise SystemExit(f"invalid source lock: {path}")
    # Every field source_pipeline.py actually fetches from; matching the
    # coverage of check_plaintext_source_urls so no fetch path escapes this.
    fields = ("url", "url_template", "sha256_url", "signature_url")
    offenders = []
    for entry in data.get("packages", []):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("filename") or "<unnamed>"
        for key in fields:
            host = urllib.parse.urlparse(entry.get(key) or "").hostname or ""
            if host in FEDORA_HOSTS or host.endswith(".fedoraproject.org"):
                # Report every offending field, not just the first, so a second
                # Fedora field is left for this run to name, not the next one.
                offenders.append((name, key))
    return sorted(offenders)


def read_fedora_primary_baseline(path: Path) -> list[str]:
    if not path.is_file():
        return []
    names = []
    for line in path.read_text().splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            names.append(stripped)
    return sorted(names)


def fedora_primary_missing_reasons(path: Path) -> list[str]:
    """Baseline entries that do not carry an inline `# <reason>` comment."""
    if not path.is_file():
        return []
    missing = []
    for line in path.read_text().splitlines():
        name, sep, reason = line.partition("#")
        name = name.strip()
        if name and (not sep or not reason.strip()):
            missing.append(name)
    return sorted(missing)


def _fedora_ratchet_fix(name: str, fields: list[str]) -> str:
    """Remediation for one ratchet offender, matching the field that triggered it."""
    actions = []
    for field in fields:
        if field in ("url", "url_template"):
            actions.append(
                f"point `{field}` at the project's own release and keep the "
                f"Fedora host in `fallback_urls` (source_pipeline.py already "
                f"consults it after an upstream transport failure)"
            )
        elif field == "sha256_url":
            actions.append("point `sha256_url` at the upstream's own checksum manifest")
        else:  # signature_url
            actions.append("point `signature_url` at the upstream's own signature")
    return f"{name} ({', '.join(fields)}): " + "; ".join(actions) + "."


def check_fedora_primary_sources(root: Path) -> None:
    """A ratchet: the Fedora-primary set may shrink, never grow.

    Re-pointing every entry at its upstream release is a long bulk edit
    (utah-packages#42, #1749); until it finishes, the gap has to stop widening,
    so the packages still on a Fedora primary URL are listed in the baseline
    with an inline `# <reason>` explaining why each stays, and anything outside
    it fails. The baseline is also checked for staleness -- a package re-pinned
    upstream but left in the file would hold a slot open for the gap to reopen
    under the same name.
    """
    offenders = fedora_primary_sources(root / "config" / "upstream-sources.json")
    baseline_path = root / "config" / "fedora-primary-sources.txt"
    baseline = read_fedora_primary_baseline(baseline_path)
    offending_names = {name for name, _ in offenders}
    added = sorted(name for name in offending_names if name not in baseline)
    removed = sorted(set(baseline) - offending_names)
    if added:
        # Report the offending field per name so the remediation matches it: a
        # primary `url`/`url_template` can keep the Fedora host in a fallback,
        # but a `sha256_url` or `signature_url` cannot -- that is not a payload
        # position, and telling a sha256_url offender to do so is wrong advice.
        fields_by_name: dict[str, list[str]] = {}
        for name, field in offenders:
            if name in added:
                fields_by_name.setdefault(name, []).append(field)
        detail = "\n".join(
            _fedora_ratchet_fix(name, fields_by_name[name]) for name in added
        )
        raise SystemExit(
            "source lock takes its payload from Fedora, not upstream: "
            f"{', '.join(added)}\n"
            + detail
            + "\nWhere no upstream artifact exists verbatim, add a generator in "
            "tools/generated_sources.py instead."
        )
    if removed:
        raise SystemExit(
            f"{baseline_path.name} lists packages that no longer use a Fedora "
            f"primary URL: {', '.join(removed)}\n"
            "Delete those lines. The list only shrinks; a stale entry holds the "
            "slot open for the same package to regress unnoticed."
        )
    missing_reasons = fedora_primary_missing_reasons(baseline_path)
    if missing_reasons:
        raise SystemExit(
            f"{baseline_path.name} lists packages without a written reason why "
            f"they stay on Fedora: {', '.join(missing_reasons)}\n"
            "Add an inline `# <reason>` comment on each remaining line."
        )


def plaintext_source_urls(path: Path) -> list[str]:
    """Lock entries that fetch over plain http://, as "name: url" strings.

    `tools/upstream_bump.py` pins the SHA-512 of whatever bytes the entry's
    `url` serves at bump time and `planned_entry()` rebuilds the next
    version's URL from the same base, so the scheme is inherited bump after
    bump. Over plain http nothing authenticates the server at the one moment
    the digest is chosen; the bump gate then self-merges that digest and
    every later build validates against it. `fallback_urls` and `sha256_url`
    are checked too: a fallback that is consulted only on transport failure
    is exactly the one an attacker who can cause that failure gets to serve.
    """
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        raise SystemExit(f"invalid source lock: {path}")
    offenders = []
    for entry in data.get("packages", []):
        if not isinstance(entry, dict):
            continue
        name = entry.get("name") or entry.get("filename") or "<unnamed>"
        candidates = [entry.get("url"), entry.get("url_template"), entry.get("sha256_url")]
        fallbacks = entry.get("fallback_urls")
        if isinstance(fallbacks, list):
            candidates.extend(fallbacks)
        for url in candidates:
            if isinstance(url, str) and url.lower().startswith("http://"):
                offenders.append(f"{name}: {url}")
    return sorted(offenders)


def check_plaintext_source_urls(root: Path) -> None:
    """Every URL the source lock fetches from must be https."""
    offenders = plaintext_source_urls(root / "config" / "upstream-sources.json")
    if offenders:
        raise SystemExit(
            "source lock fetches over plain http://, so the digest it pins is "
            "whatever the network served:\n"
            + "\n".join(offenders)
            + "\nUse https:// (every upstream the lock names serves it); where a "
            "host truly cannot, keep it out of the lock and add a generator in "
            "tools/generated_sources.py that verifies the bytes another way."
        )


def check_bump_review_only(root: Path) -> None:
    """Every name in the review-only list is a lock the bump could move.

    The list keeps upstream_bump.py and the bump gate from self-merging a
    package's new upstream bytes. A misspelled or retired name protects
    nothing and says otherwise, so it fails here, where a human is reading.
    """
    lock = root / "config" / "upstream-sources.json"
    if not lock.is_file():
        return
    try:
        data = json.loads(lock.read_text())
    except (OSError, json.JSONDecodeError):
        raise SystemExit(f"invalid source lock: {lock}")
    locked = {entry.get("name") for entry in data.get("packages", []) if isinstance(entry, dict)}
    unknown = sorted(load_review_only(root) - locked)
    if unknown:
        raise SystemExit(
            f"{REVIEW_ONLY} names packages the source lock does not carry: "
            f"{', '.join(unknown)}\n"
            "Each line must be the `name` of a config/upstream-sources.json entry; "
            "a name that matches nothing guards nothing."
        )


def check_source_lock_order(root: Path) -> None:
    """Lock entries stay sorted by name, so concurrent imports insert apart.

    Appending every import at the tail made each open import pull request
    conflict with every merge to main; tools/source_lock_order.py explains
    the order and rewrites the file into it.
    """
    lock = root / LOCK
    if not lock.is_file():
        return
    try:
        error = order_error(lock)
    except (OSError, json.JSONDecodeError):
        raise SystemExit(f"invalid source lock: {lock}")
    except ValueError as invalid:
        raise SystemExit(f"invalid source lock: {lock}: {invalid}")
    if error:
        raise SystemExit(error)


def validated_summary(records) -> str:
    """Return the success line validate prints, e.g. ``validated N source RPMs (A rawhide, B upstream)``.

    The split is the point of the count: a direct-upstream recipe carries a
    different provenance form from a dist-git import, and both are mandatory.
    """
    forms: dict[str, int] = {}
    for record in records:
        forms[record.provenance_branch] = forms.get(record.provenance_branch, 0) + 1
    summary = ", ".join(f"{count} {form}" for form, count in sorted(forms.items()))
    return f"validated {len(records)} source RPMs ({summary})"


def check_sources_digests(root: Path) -> None:
    """Fail when any `sources` file pins a bundled tarball by anything but SHA-512.

    The legacy md5 form (`<32 hex>  file`) is what older dist-git recipes
    shipped; the BSD form can also name MD5 or another algorithm
    (`MD5 (file) = <hex>`, `SHA256 (file) = <hex>`). `source_pipeline` currently ignores it (only the SHA-512 form is
    parsed), so such a line is inert rather than a live fetch path; refusing
    it here pre-empts any future md5 parsing (e.g. open PR #351) from
    becoming reachable. Every carried recipe must use the SHA-512 form
    instead -- MD5 is collision-weak, the lookaside fetch path is gated only
    by the manifest's recorded digest, and the same digest is the only thing
    standing between a published RPM and a substituted archive
    (utah-packages#385). Only a SHA-512 line (`SHA512 (file) = <128 hex>`)
    or a blank line passes; any other line is named as the offender so the
    repin is mechanical.
    """
    packages_dir = root / "packages"
    if not packages_dir.is_dir():
        return
    offenders: list[str] = []
    for directory in sorted(packages_dir.iterdir()):
        if not directory.is_dir():
            continue
        manifest = directory / "sources"
        if not manifest.is_file():
            continue
        for line in manifest.read_text().splitlines():
            stripped = line.strip()
            if stripped and not SHA512_SOURCES_LINE.fullmatch(stripped):
                offenders.append(f"{manifest}: {stripped}")
                break
    if offenders:
        raise SystemExit(
            "sources manifest pins a bundled tarball by MD5 or another non-SHA-512 "
            "form; repin to SHA-512:\n"
            + "\n".join(offenders)
        )


def main(root: Path = Path(".")) -> int:
    packages_dir = root / "packages"
    if not packages_dir.is_dir():
        return 0
    for directory in sorted(packages_dir.iterdir()):
        if not directory.is_dir():
            continue
        path = directory / ".hummingbird-upstream.json"
        if not path.is_file():
            raise SystemExit(f"missing upstream provenance: {path}")
        data = json.loads(path.read_text())
        check_provenance(path, data)
    # Report every problem in one run rather than stopping at the first, so a
    # contributor is not sent round the loop twice.
    status = check_suppressed_tests(root)
    # Before the recipe tally, so a package that is merely missing a Packit
    # entry cannot hide a buildroot that drifted from its lock.
    validate_buildroots(root / "config" / "buildroot-lock.json")
    # Before the tally too: a lock that builds from the lookaside is a
    # provenance failure whether or not every recipe is otherwise accounted for.
    check_fedora_primary_sources(root)
    # Same footing: a lock that fetches over plain http pins a digest nobody
    # authenticated, whatever host it names.
    check_plaintext_source_urls(root)
    check_sources_digests(root)
    check_bump_review_only(root)
    check_source_lock_order(root)
    records = inventory(root)
    missing_locks = sorted(record.name for record in records if not record.source_locked)
    missing_packit = sorted(record.name for record in records if not record.packit_configured)
    missing_provenance = sorted(record.name for record in records if record.provenance is None)
    if missing_locks or missing_packit or missing_provenance:
        if missing_locks:
            print(f"packages missing source locks: {', '.join(missing_locks)}")
        if missing_packit:
            print(f"packages missing Packit config: {', '.join(missing_packit)}")
        if missing_provenance:
            print(f"packages missing recipe provenance: {', '.join(missing_provenance)}")
        return 1
    # The suppressed-test gate reports its own detail on stderr; say nothing
    # more here. Printing "validated N source RPMs" and then exiting 1 leaves
    # a CI log whose last stdout line reads as success.
    if status:
        return status
    print(validated_summary(records))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
