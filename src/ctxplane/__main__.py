"""``python -m ctxplane`` entry point.

When the package is imported from a source checkout (``python -m ctxplane``
with ``src`` on ``sys.path``) this module only delegates to the CLI.  Build
systems that copy ``src/ctxplane`` next to a launcher keep working as well.
"""

from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":  # pragma: no cover - exercised through subprocess
    sys.exit(main())
