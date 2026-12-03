#!/usr/bin/env python3
"""Standalone launcher used by every generated drygate PATH shim.

It is intentionally a *script* (not an imported module) so the generated
wrappers do not depend on ``PYTHONPATH`` being right in the child process.

Protocol (both platforms)::

    python shim_launcher.py <name> <cmdlog.jsonl> <real-executable> -- <args...>

Behaviour:

1. record a JSONL entry *before* running, so a crash or a missing binary still
   leaves evidence behind;
2. run the real executable with inherited stdio;
3. append the exit code and exit with it.

Recursion safety: the real executable path is baked in at generation time and
was resolved with the shim directory excluded from ``PATH``.  As a second line
of defence this launcher refuses to run anything that lives inside
``DRYGATE_SHIM_DIR`` and stops after ``DRYGATE_SHIM_DEPTH`` nested hops.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

MAX_DEPTH = 8


def _append(log_path: str, entry: dict) -> None:
    if not log_path:
        return
    try:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
    except OSError:
        pass


def _inside_shim_dir(path: str) -> bool:
    shim_dir = os.environ.get("DRYGATE_SHIM_DIR")
    if not shim_dir:
        return False
    try:
        real = os.path.normcase(os.path.abspath(path))
        base = os.path.normcase(os.path.abspath(shim_dir))
    except OSError:  # pragma: no cover - defensive
        return False
    return real == base or real.startswith(base + os.sep)


def main(argv: "list[str] | None" = None) -> int:
    """Entry point; returns the child exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 3:
        print(
            "drygate shim_launcher: usage: shim_launcher.py NAME CMDLOG REAL -- ARGS...",
            file=sys.stderr,
        )
        return 2
    name, log_path, real = args[0], args[1], args[2]
    rest = args[3:]
    if rest and rest[0] == "--":
        rest = rest[1:]

    try:
        depth = int(os.environ.get("DRYGATE_SHIM_DEPTH", "0"))
    except ValueError:
        depth = 0

    base_entry = {
        "name": name,
        "argv": [name] + rest,
        "cwd": os.getcwd(),
        "pid": os.getpid(),
        "ts": round(time.time(), 6),
        "real": real or None,
        "depth": depth,
    }

    if depth >= MAX_DEPTH:
        base_entry["exit"] = 127
        base_entry["error"] = "shim recursion limit reached"
        _append(log_path, base_entry)
        print(
            f"drygate shim: refusing to nest deeper than {MAX_DEPTH} shims for {name!r}",
            file=sys.stderr,
        )
        return 127

    if not real:
        base_entry["exit"] = 127
        base_entry["error"] = "real executable not found at shim generation time"
        _append(log_path, base_entry)
        print(
            f"drygate shim: {name!r} has no real executable on this platform; "
            f"the attempt was recorded, nothing was run",
            file=sys.stderr,
        )
        return 127

    if _inside_shim_dir(real):
        base_entry["exit"] = 127
        base_entry["error"] = "refusing to execute a shim inside the shim dir"
        _append(log_path, base_entry)
        print(f"drygate shim: {real!r} is inside the shim dir; recursion refused", file=sys.stderr)
        return 127

    if not os.path.isfile(real):
        base_entry["exit"] = 127
        base_entry["error"] = "real executable missing"
        _append(log_path, base_entry)
        print(f"drygate shim: real executable not found: {real}", file=sys.stderr)
        return 127

    env = dict(os.environ)
    env["DRYGATE_SHIM_DEPTH"] = str(depth + 1)
    code = 126
    try:
        completed = subprocess.run([real] + rest, env=env)
        code = int(completed.returncode)
    except OSError as exc:
        base_entry["error"] = f"OSError: {exc}"
        code = 126
        print(f"drygate shim: cannot execute {real}: {exc}", file=sys.stderr)
    base_entry["exit"] = code
    _append(log_path, base_entry)
    return code


if __name__ == "__main__":  # pragma: no cover - exercised through wrappers
    raise SystemExit(main())
