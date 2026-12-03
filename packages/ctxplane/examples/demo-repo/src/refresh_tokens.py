"""Token refresh helper (stubbed on purpose)."""

from __future__ import annotations

from typing import Dict, Optional


def refresh(token: str, *, ttl_seconds: int = 3600) -> Dict[str, Optional[str]]:
    """Return a refreshed token payload without touching the network."""
    return {"token": token, "ttl": str(ttl_seconds), "refresh": None}
