#!/usr/bin/env python3
"""Decode the Action's command-json input into NUL-delimited argv."""

from __future__ import annotations

import json
import sys


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: action_command.py '<json array>'", file=sys.stderr)
        return 2
    try:
        value = json.loads(sys.argv[1])
    except json.JSONDecodeError as exc:
        print(f"command-json is not valid JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(value, list) or not value:
        print("command-json must be a non-empty JSON array of strings", file=sys.stderr)
        return 2
    if not all(isinstance(item, str) and "\x00" not in item for item in value):
        print("every command-json item must be a string without NUL bytes", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(b"\0".join(item.encode("utf-8") for item in value) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
