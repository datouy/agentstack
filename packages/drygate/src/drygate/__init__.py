"""drygate - minimal-privilege gate for agent changes.

The package observes a single agent run (files, network, commands, tool calls),
turns it into an auditable ``plandiff.json`` and adjudicates it against a
policy-as-code file.
"""

from __future__ import annotations

__version__ = "0.1.1"

#: Identifier written into every plandiff document.
PLANDIFF_SCHEMA = "drygate/plandiff@1"

#: Identifier written into every verdict document.
VERDICT_SCHEMA = "drygate/verdict@1"

__all__ = ["__version__", "PLANDIFF_SCHEMA", "VERDICT_SCHEMA"]
