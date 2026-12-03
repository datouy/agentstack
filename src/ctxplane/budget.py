"""Budget file parsing (``context.budget.json``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import BUDGET_SCHEMA

#: Default file name of the budget file in a repository root.
BUDGET_NAME = "context.budget.json"

#: Defaults used when ``context.budget.json`` omits a key.
DEFAULT_BUDGET: Dict[str, Any] = {
    "schema": BUDGET_SCHEMA,
    "max_context_tokens": 60000,
    "per_file_tokens": 8000,
    "per_agent_limit": 200000,
    "warn_at_pct": 80,
    "on_exceed": "fail",
    "max_duplicate_ratio": 0.35,
    "max_stale": 0,
    "max_steps": 400,
    "per_agent": {},
}

_INT_KEYS = (
    "max_context_tokens",
    "per_file_tokens",
    "per_agent_limit",
    "max_stale",
    "max_steps",
)
_FLOAT_KEYS = ("warn_at_pct", "max_duplicate_ratio")
ALLOWED_ON_EXCEED = ("fail", "warn", "restart-from-summary")


class BudgetError(ValueError):
    """Raised when the budget file exists but cannot be interpreted."""


@dataclass
class Budget:
    """Validated budget settings."""

    data: Dict[str, Any] = field(default_factory=dict)
    source: str = "<defaults>"
    warnings: List[str] = field(default_factory=list)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    @property
    def max_context_tokens(self) -> int:
        return int(self.data.get("max_context_tokens", 60000))

    @property
    def per_file_tokens(self) -> int:
        return int(self.data.get("per_file_tokens", 8000))

    @property
    def per_agent_limit(self) -> int:
        return int(self.data.get("per_agent_limit", 200000))

    @property
    def warn_at_pct(self) -> float:
        return float(self.data.get("warn_at_pct", 80))

    @property
    def on_exceed(self) -> str:
        return str(self.data.get("on_exceed", "fail"))

    def agent_limit(self, agent: str) -> int:
        """Per-agent override from ``per_agent`` else the global limit."""
        table = self.data.get("per_agent")
        if isinstance(table, dict):
            value = table.get(agent)
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.strip().isdigit():
                return int(value.strip())
        return self.per_agent_limit

    def as_dict(self) -> Dict[str, Any]:
        return dict(self.data)


def default_budget() -> Dict[str, Any]:
    """Fresh copy of the default budget (used by ``ctx init``)."""
    import copy

    return copy.deepcopy(DEFAULT_BUDGET)


def load_budget(path: Optional[Path] = None) -> Budget:
    """Load and validate a budget file.

    A missing file is *not* an error: defaults are returned with a warning so
    that ``ctx lint`` works on day zero.

    :raises BudgetError: when the file exists but is invalid JSON / not an
        object / contains out-of-range values.
    """
    import json

    if path is None:
        return Budget(default_budget(), "<defaults>", [])
    path = Path(path)
    if not path.exists():
        return Budget(
            default_budget(),
            "<defaults>",
            [f"budget file not found: {path} (using defaults)"],
        )
    try:
        # utf-8-sig: GitHub Actions on Windows and PowerShell 5 both like BOMs.
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise BudgetError(f"cannot read budget file {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise BudgetError(f"budget file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BudgetError("budget file must be a JSON object")

    merged = default_budget()
    warnings: List[str] = []
    for key, value in data.items():
        if key in _INT_KEYS:
            number = _coerce_int(value)
            if number is None or number < 0:
                warnings.append(f"budget.{key}={value!r} is not a non-negative int; using default")
                continue
            merged[key] = number
        elif key in _FLOAT_KEYS:
            number = _coerce_float(value)
            if number is None:
                warnings.append(f"budget.{key}={value!r} is not a number; using default")
                continue
            merged[key] = number
        elif key == "on_exceed":
            if value not in ALLOWED_ON_EXCEED:
                warnings.append(
                    f"budget.on_exceed={value!r} is not one of {ALLOWED_ON_EXCEED}; using 'fail'"
                )
                continue
            merged[key] = value
        elif key == "per_agent":
            if not isinstance(value, dict):
                warnings.append("budget.per_agent must be an object of agent -> limit")
                continue
            merged[key] = {
                str(name): _coerce_int(limit) or 0
                for name, limit in value.items()
                if _coerce_int(limit) is not None
            }
        else:
            merged[key] = value
    return Budget(merged, str(path), warnings)


def _coerce_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


def _coerce_float(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None
