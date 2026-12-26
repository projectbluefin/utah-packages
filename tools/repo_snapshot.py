#!/usr/bin/env python3
"""One digest over the package repositories a mock configuration resolves from.

The same recipe, tools and mock configuration resolve to the same build root
as long as no repository changed. This names the state of all of them, so work
that depends only on that state can be reused (tools/hermetic_build.sh: the
minimal build root, and the preflight cache check).

Each enabled repository counts through its repomd.xml, which carries the
checksum of every other metadata file: for a metalink, the checksum Fedora
publishes for the current one; for a baseurl, the file itself. Any repository
that cannot be read fails the command: no digest means no reuse.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

METALINK = "{http://www.metalinker.org/}"
TIMEOUT = 30


def repositories(mock_cfg: str) -> dict[str, tuple[str, str]]:
    """Repository name -> (kind, URL) from the dnf.conf inside a mock.cfg."""
    found: dict[str, tuple[str, str]] = {}
    section = ""
    for line in mock_cfg.splitlines():
        if match := re.fullmatch(r"\[([^\]]+)\]", line.strip()):
            section = match.group(1)
        elif section and (match := re.match(r"(metalink|baseurl)=(\S+)", line)):
            found[section] = (match.group(1), match.group(2))
    return found


def fetch(url: str) -> bytes:
    if url.startswith("file://"):
        return Path(url.removeprefix("file://")).read_bytes()
    request = urllib.request.Request(url, headers={
        "User-Agent": "utah-packages-snapshot/1",
        "Cache-Control": "no-cache",
    })
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310
        return response.read()


def metalink_digest(document: bytes) -> str:
    """The sha256 of the current repomd.xml, not of an alternate older one."""
    for entry in ET.fromstring(document).iter(f"{METALINK}file"):  # noqa: S314
        if entry.get("name") == "repomd.xml":
            for item in entry.findall(f"{METALINK}verification/{METALINK}hash"):
                if item.get("type") == "sha256" and item.text:
                    return item.text.strip()
    raise ValueError("metalink names no sha256 for repomd.xml")


def snapshot(mock_cfg: str, read=fetch) -> str:
    repos = repositories(mock_cfg)
    if not repos:
        raise ValueError("no repository in the mock configuration")
    lines = []
    for name, (kind, url) in sorted(repos.items()):
        if kind == "metalink":
            value = metalink_digest(read(url))
        else:
            value = hashlib.sha256(read(url.rstrip("/") + "/repodata/repomd.xml")).hexdigest()
        lines.append(f"{name} {url} {value}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mock_cfg", type=Path)
    args = parser.parse_args()
    try:
        print(snapshot(args.mock_cfg.read_text()))
    except (OSError, ValueError, ET.ParseError) as error:
        print(f"no repository snapshot: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
