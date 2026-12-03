#!/usr/bin/env python3
"""Run drygate from a source checkout without installing it.

    python run.py --version
    python run.py init --dir examples/demo-agent
    python run.py run --policy examples/demo-agent/drygate.policy.json --dir examples/demo-agent -- python agent.py
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from drygate.cli import main  # noqa: E402  (path set up above)

if __name__ == "__main__":
    sys.exit(main())
