#!/usr/bin/env python3
"""The tag that remembers which cache key a set of inputs resolved to.

tools/package_cache_key.py needs the resolved build root, so a cache hit still
pays for the whole dependency resolution (2-3 minutes a package). Resolution
is a function of the inputs hashed here: when none of them changed, neither
did its result, and the cache key it led to can be looked up instead.

The tag never names RPMs. It points at a cache key, so a build reached through
it restores exactly what the full path would have restored.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from package_cache_key import ROOT, SCHEMA, recipe_digest, tooling_digest  # noqa: E402

DIGEST = re.compile(r"[0-9a-f]{64}")


def preflight_key(**fields: str) -> str:
    """Every field decides what mock resolves, or which cache key follows."""
    for name in ("recipe", "tooling", "mock_config", "snapshot"):
        if not DIGEST.fullmatch(fields[name]):
            raise ValueError(f"{name} is not a sha256 digest")
    payload = json.dumps({"schema": f"preflight-1/{SCHEMA}", **fields}, sort_keys=True)
    return "pre-" + hashlib.sha256(payload.encode()).hexdigest()[:32]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("package")
    parser.add_argument("--buildroot-digest", required=True)
    parser.add_argument("--mock-config", required=True, help="sha256 of the rendered mock.cfg")
    parser.add_argument("--snapshot", required=True, help="tools/repo_snapshot.py output")
    parser.add_argument("--dist-bump", default="")
    parser.add_argument("--salt", default="")
    args = parser.parse_args()
    try:
        print(preflight_key(
            package=args.package,
            recipe=recipe_digest(ROOT / "packages" / args.package),
            tooling=tooling_digest(ROOT),
            buildroot=args.buildroot_digest,
            mock_config=args.mock_config,
            snapshot=args.snapshot,
            dist_bump=args.dist_bump,
            salt=args.salt,
        ))
    except ValueError as error:
        print(f"no preflight key: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
