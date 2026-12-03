"""ctxplane - Agent Context Control Plane.

The package compiles the scattered context sources of an agent-friendly
repository (``AGENTS.md``, ``CLAUDE.md``, ``GEMINI.md``, ``.cursor/rules``,
skills, MCP descriptions, ADRs, repo maps) into a single
``context.manifest.json``, lints cross-tool semantic conflicts and drift,
attributes tokens by *semantic source*, accounts runtime usage per
agent/subagent, and gates CI on budget.

Only the Python standard library is used.
"""

from __future__ import annotations

__version__ = "0.1.0"

#: Machine readable identifiers used across manifest / handoff / SARIF output.
MANIFEST_SCHEMA = "ctxplane/manifest/v1"
BUDGET_SCHEMA = "ctxplane/budget/v1"
HANDOFF_SCHEMA = "ctxplane/handoff/v1"

__all__ = [
    "__version__",
    "MANIFEST_SCHEMA",
    "BUDGET_SCHEMA",
    "HANDOFF_SCHEMA",
]
