#!/usr/bin/env python3
"""Check or push the three subtree mirrors from the canonical monorepo HEAD."""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Mirror:
    """One split-out repository mirror."""

    prefix: str
    url: str


MIRRORS = (
    Mirror("packages/replaykit", "https://github.com/datouy/replaykit.git"),
    Mirror("packages/ctxplane", "https://github.com/datouy/ctxplane.git"),
    Mirror("packages/drygate", "https://github.com/datouy/drygate.git"),
)


def _git(*args: str, capture: bool = False) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.DEVNULL if capture else None,
    )
    if result.returncode != 0:
        joined = " ".join(args)
        raise RuntimeError(f"git {joined} failed with exit code {result.returncode}")
    return (result.stdout or "").strip() if capture else ""


def _remote_head(url: str) -> str | None:
    output = _git("ls-remote", "--heads", url, "main", capture=True)
    if not output:
        return None
    return output.split()[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--push", action="store_true", help="push changed mirrors to their main branches")
    args = parser.parse_args(argv)
    dirty = _git("status", "--porcelain", capture=True)
    if dirty:
        print("refusing to sync from a dirty worktree; commit the canonical changes first", file=sys.stderr)
        return 2
    head = _git("rev-parse", "HEAD", capture=True)
    print(f"canonical HEAD: {head}")
    changed = 0
    failed = 0
    for mirror in MIRRORS:
        split = _git("subtree", "split", f"--prefix={mirror.prefix}", head, capture=True)
        remote = _remote_head(mirror.url)
        state = "synced" if remote == split else "out-of-date"
        print(f"{mirror.prefix:22s} local={split[:12]} remote={(remote or '-')[:12]} {state}")
        if remote == split:
            continue
        changed += 1
        if args.push:
            try:
                _git("push", mirror.url, f"{split}:refs/heads/main")
                print(f"  pushed {split} -> {mirror.url} main")
            except RuntimeError as exc:
                failed += 1
                print(f"  {exc}", file=sys.stderr)
    if changed and not args.push:
        print("mirrors differ; rerun with --push after review")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
