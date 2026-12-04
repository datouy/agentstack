#!/usr/bin/env python3
"""Reject obvious credentials before evidence artifacts are uploaded."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Iterable


PATTERNS = (
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("openai-key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})\b")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("aws-secret-key", re.compile(
        r"(?i)\b(?:aws_secret_access_key|secret_access_key)\b['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{32,}"
    )),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
    ("bearer-token", re.compile(r"(?i)\bAuthorization\s*[:=]\s*Bearer\s+([A-Za-z0-9._~+/-]{20,})")),
    ("cookie", re.compile(
        r"(?i)(?:^|[{'\"\s,])(?:Set-Cookie|Cookie)['\"]?\s*[:=]\s*"
        r"(?:['\"][^'\"\n]{20,}['\"]|[^\s,}\n]{20,})"
    )),
    ("session-id", re.compile(
        r"(?i)['\"]?(?:session[_-]?id|sessionid)['\"]?\s*[:=]\s*"
        r"['\"]?[A-Za-z0-9._~+/-]{16,}"
    )),
)

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}


def _files(root: Path) -> Iterable[Path]:
    if root.is_file():
        yield root
        return
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for name in sorted(filenames):
            yield Path(directory) / name


def scan(root: Path, max_bytes: int = 8 * 1024 * 1024) -> list[dict]:
    findings: list[dict] = []
    for path in _files(root):
        try:
            if path.stat().st_size > max_bytes:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="replace")
        for line_number, line in enumerate(text.splitlines(), 1):
            for category, pattern in PATTERNS:
                if pattern.search(line):
                    findings.append({
                        "category": category,
                        "file": path.as_posix(),
                        "line": line_number,
                    })
                    break
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--max-bytes", type=int, default=8 * 1024 * 1024)
    parser.add_argument("--json", action="store_true", help="emit a machine-readable report")
    args = parser.parse_args(argv)

    findings: list[dict] = []
    missing: list[Path] = []
    for path in args.paths:
        if path.exists():
            findings.extend(scan(path, args.max_bytes))
        else:
            missing.append(path)
    if missing:
        for path in missing:
            print(f"artifact scan: path does not exist: {path}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"ok": not findings, "findings": findings}, ensure_ascii=False, indent=2))
    elif findings:
        for item in findings:
            # Never print the matched value; logs are another leak surface.
            print(
                f"{item['category']}: {item['file']}:{item['line']} "
                "(value omitted)",
                file=sys.stderr,
            )
        print(
            f"artifact scan: {len(findings)} potential credential(s); rotate first, then redact history",
            file=sys.stderr,
        )
    else:
        print(f"artifact scan: clean ({len(args.paths)} path(s))")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
