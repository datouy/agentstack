"""ctxplane test suite (standard library ``unittest`` only).

Run from the repository root::

    python -m unittest discover -s tests -t .

The package lives in ``src/`` (src-layout), so this file puts it on
``sys.path`` before any test module imports ``ctxplane``.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
