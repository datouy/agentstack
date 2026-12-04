#!/usr/bin/env python3
"""Measure drygate workspace-copy cost without third-party dependencies."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "drygate" / "src"))

from drygate.ignore import IgnoreRules  # noqa: E402
from drygate.snapshot import copy_workspace  # noqa: E402


def _make_tree(root: Path, count: int, size: int) -> None:
    payload = (b"agentstack-benchmark\n" * ((size // 20) + 1))[:size]
    for index in range(count):
        directory = root / f"d{index % 100:02d}" / f"s{index % 10:02d}"
        if index < 1000:
            directory.mkdir(parents=True, exist_ok=True)
        (directory / f"f{index:06d}.txt").write_bytes(payload)


def _measure(
    source: Path,
    destination: Path,
    mode: str,
    ignore: IgnoreRules,
    workers: int | None = None,
) -> dict:
    stats: dict[str, int] = {}
    started = time.perf_counter()
    copied = copy_workspace(
        source,
        destination,
        ignore,
        copy_mode=mode,
        stats=stats,
        workers=workers,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    probe = destination / "d00" / "s00" / "f000000.txt"
    original = source / "d00" / "s00" / "f000000.txt"
    before = original.read_bytes()
    if probe.is_file():
        probe.write_bytes(b"changed-copy")
    isolated = original.read_bytes() == before
    return {
        "mode": mode,
        "files": copied,
        "elapsed_ms": round(elapsed_ms, 2),
        "logical_bytes": copied * original.stat().st_size,
        "reflinked": stats.get("reflinked", 0),
        "fallback_copies": stats.get("copied", 0),
        "workers": stats.get("workers", 1),
        "write_isolated": isolated,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--counts", default="1000,10000,100000")
    parser.add_argument("--file-size", type=int, default=64)
    parser.add_argument("--modes", default="auto,copy")
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="override copy concurrency (default: up to 8 I/O workers)",
    )
    parser.add_argument("--out", type=Path, help="also write JSON lines here")
    args = parser.parse_args()

    counts = [int(item) for item in args.counts.split(",") if item.strip()]
    modes = [item.strip() for item in args.modes.split(",") if item.strip()]
    unknown = set(modes) - {"auto", "reflink", "copy"}
    if unknown:
        parser.error(f"unknown copy mode(s): {', '.join(sorted(unknown))}")

    rows: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="agentstack-bench-") as raw:
        root = Path(raw)
        for count in counts:
            source = root / f"source-{count}"
            source.mkdir()
            _make_tree(source, count, args.file_size)
            ignore = IgnoreRules([])
            for mode in modes:
                destination = root / f"copy-{count}-{mode}"
                try:
                    row = _measure(source, destination, mode, ignore, args.workers)
                except Exception as exc:  # noqa: BLE001 - benchmark reports, then continues
                    row = {"files": count, "mode": mode, "error": f"{type(exc).__name__}: {exc}"}
                rows.append(row)
                print(json.dumps(row, ensure_ascii=False, sort_keys=True))
                shutil.rmtree(destination, ignore_errors=True)
            shutil.rmtree(source, ignore_errors=True)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
            encoding="utf-8",
            newline="\n",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
