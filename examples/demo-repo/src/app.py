"""demo-repo application entry point.

Deliberately tiny: this repository exists to demonstrate ctxplane, not to be a
real product.
"""

from __future__ import annotations

import sys
from typing import Optional, Sequence


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Print a greeting and return a process exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    who = args[0] if args else "world"
    print(f"hello {who}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
