#!/usr/bin/env python3
"""Zero-install launcher for ctxplane.

Usage (from the repository root, no pip install needed)::

    python run.py build
    python run.py lint --strict
    python run.py measure --top 5

This simply puts ``src`` on ``sys.path`` and delegates to
:func:`ctxplane.cli.main`.  ``pip install -e .`` gives you the same thing as
the ``ctx`` console script.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ctxplane.cli import main  # noqa: E402  (import after sys.path tweak)

if __name__ == "__main__":
    sys.exit(main())
