#!/usr/bin/env python3
"""Copy only PyPI files that are not already present to a publish directory."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import urllib.error
import urllib.request
from pathlib import Path

from verify_release import _sdist_metadata, _wheel_metadata


def _release_files(name: str, version: str) -> set[str]:
    url = f"https://pypi.org/pypi/{name}/{version}/json"
    request = urllib.request.Request(url, headers={"User-Agent": "agentstack-release-check"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = __import__("json").loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return set()
        raise
    return {item["filename"] for item in payload.get("urls", [])}


def _metadata(path: Path) -> tuple[str, str]:
    if path.suffix == ".whl":
        name, version, _names, _entries = _wheel_metadata(path)
        return name, version
    if path.name.endswith(".tar.gz"):
        return _sdist_metadata(path)
    raise ValueError(f"unsupported distribution: {path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.dist.is_dir():
        print(f"missing distribution directory: {args.dist}", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    cache: dict[tuple[str, str], set[str]] = {}
    selected = 0
    for path in sorted(args.dist.iterdir()):
        if not (path.suffix == ".whl" or path.name.endswith(".tar.gz")):
            continue
        try:
            name, version = _metadata(path)
        except (OSError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        key = (name, version)
        if key not in cache:
            try:
                cache[key] = _release_files(name, version)
            except (OSError, urllib.error.URLError, ValueError) as exc:
                print(f"cannot query PyPI for {name} {version}: {exc}", file=sys.stderr)
                return 2
        if path.name in cache[key]:
            print(f"skip {name} {version}: {path.name} already exists")
            continue
        shutil.copy2(path, args.out / path.name)
        print(f"select {name} {version}: {path.name}")
        selected += 1
    print(f"selected {selected} file(s)")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"any={'true' if selected else 'false'}\n")
            handle.write(f"count={selected}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
