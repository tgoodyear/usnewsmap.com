#!/usr/bin/env python3
"""Fail when two tracked paths would land on the same file on a case-insensitive disk (#2431).

    scripts/ci/no-case-collisions.py [--repo DIR]    (default: the repository)

macOS and Windows use case-insensitive file systems by default, but CI runs on Linux. Two
kinds of pair work on Linux and break on those systems:

- paths that differ only in case (Readme.md and README.md): one overwrites the other on checkout;
- JavaScript or TypeScript modules whose names differ only in case and extension
  (DeepZoom.tsx and deepzoom.ts). An import with no extension ("./DeepZoom") tries .ts before
  .tsx, so on a case-insensitive disk it finds deepzoom.ts. That broke the web typecheck and
  build on macOS.

Standard library only. Exits 1 listing every pair.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
# Extensions that bundlers and TypeScript try when an import names none.
MODULE = re.compile(r"\.(?:[cm]?[jt]sx?|d\.[cm]?ts)$", re.IGNORECASE)


def collisions(paths: list[str]) -> list[tuple[str, str]]:
    """Each pair of paths that one case-insensitive file, or one extensionless import, would name."""
    pairs: list[tuple[str, str]] = []
    exact: dict[str, str] = {}
    module: dict[str, str] = {}
    for path in sorted(paths):
        key = path.casefold()
        if key in exact:
            pairs.append((exact[key], path))
            continue
        exact[key] = path
        stem = MODULE.sub("", path)
        if stem == path:
            continue
        key = stem.casefold()
        # The same module with two extensions in the same case (a.ts and a.d.ts) is deliberate.
        if key in module and MODULE.sub("", module[key]) != stem:
            pairs.append((module[key], path))
        else:
            module.setdefault(key, path)
    return pairs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--repo", type=Path, default=ROOT, help="git checkout to scan")
    args = parser.parse_args()
    listed = subprocess.run(
        ["git", "-C", str(args.repo), "ls-files", "-z"], check=True, capture_output=True, text=True
    )
    pairs = collisions([p for p in listed.stdout.split("\0") if p])
    for first, second in pairs:
        print(f"{first} and {second} name the same file on a case-insensitive disk", file=sys.stderr)
    if pairs:
        print("Rename one of each pair so the names differ by more than case.", file=sys.stderr)
    return 1 if pairs else 0


if __name__ == "__main__":
    sys.exit(main())
