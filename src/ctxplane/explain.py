"""``ctx explain`` - what does the agent *actually* see?

Given one or more target files, this simulates the selection a context loader
performs: filter by scope, order by priority, then spend the token budget
paragraph by paragraph.  Everything that is dropped is reported together with
the reason, which is the part no existing tool shows you.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .budget import BUDGET_NAME, load_budget
from .manifest import Entry, build_manifest
from .util import (
    estimate_tokens,
    path_matches_globs,
    percent,
    split_units,
    strip_dot_slash,
    truncate,
)


@dataclass
class KeptParagraph:
    """A paragraph that survives selection."""

    line: int
    text: str
    tokens: int

    def as_dict(self) -> Dict[str, Any]:
        return {"line": self.line, "tokens_est": self.tokens, "text": self.text}


@dataclass
class EntryDecision:
    """Keep/drop decision for one context source."""

    entry_id: str
    path: str
    kind: str
    priority: int
    scope: List[str]
    reason: str = ""
    kept: List[KeptParagraph] = field(default_factory=list)
    dropped: List[KeptParagraph] = field(default_factory=list)
    tokens_kept: int = 0

    @property
    def is_kept(self) -> bool:
        return bool(self.kept)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.entry_id,
            "path": self.path,
            "kind": self.kind,
            "priority": self.priority,
            "scope": list(self.scope),
            "reason": self.reason,
            "tokens_kept": self.tokens_kept,
            "kept": [item.as_dict() for item in self.kept],
            "dropped": [item.as_dict() for item in self.dropped],
        }


@dataclass
class ExplainResult:
    """Result of an explain run."""

    targets: List[str] = field(default_factory=list)
    limit: int = 0
    kept: List[EntryDecision] = field(default_factory=list)
    cut: List[EntryDecision] = field(default_factory=list)
    total_kept: int = 0
    total_available: int = 0
    budget_source: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "schema": "ctxplane/explain/v1",
            "targets": list(self.targets),
            "limit": self.limit,
            "budget_source": self.budget_source,
            "total_kept_tokens_est": self.total_kept,
            "total_available_tokens_est": self.total_available,
            "usage_pct": percent(self.total_kept, self.limit) if self.limit else 0.0,
            "kept": [item.as_dict() for item in self.kept],
            "cut": [item.as_dict() for item in self.cut],
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), indent=2, ensure_ascii=False)

    def to_text(self, preview: int = 4) -> str:
        lines: List[str] = []
        lines.append("ctxplane explain - what the agent actually sees")
        lines.append(f"target files : {', '.join(self.targets) if self.targets else '<all files>'}")
        lines.append(
            f"budget       : {self.limit} tokens~ ({self.budget_source})"
            if self.limit
            else f"budget       : unlimited ({self.budget_source})"
        )
        lines.append(
            f"kept         : {len(self.kept)} source(s), {self.total_kept} tokens~ "
            f"({percent(self.total_kept, self.limit) if self.limit else 0.0}% of budget)"
        )
        lines.append("")
        lines.append("KEPT (in the order the loader emits them)")
        if not self.kept:
            lines.append("  <nothing selected>")
        for index, decision in enumerate(self.kept, start=1):
            lines.append(
                f"  {index}. [{decision.priority:>3d}] {decision.kind:8s} {decision.path}"
                f"  {decision.tokens_kept} tokens~  scope={decision.scope}"
            )
            for item in decision.kept[:preview]:
                lines.append(f"       L{item.line:<4d} {truncate(item.text, 100)}")
            if len(decision.kept) > preview:
                lines.append(f"       ... {len(decision.kept) - preview} more paragraph(s)")
        lines.append("")
        lines.append("CUT (and why)")
        if not self.cut:
            lines.append("  <nothing cut>")
        for decision in self.cut:
            reason = decision.reason or "unknown"
            lines.append(
                f"  - [{decision.priority:>3d}] {decision.kind:8s} {decision.path}"
                f"  reason={reason}"
            )
            if decision.kept:
                lines.append(f"       partially kept: {len(decision.kept)} paragraph(s)")
            for item in decision.dropped[:preview]:
                lines.append(
                    f"       dropped L{item.line:<4d} ({item.tokens} tokens~) "
                    f"{truncate(item.text, 90)}"
                )
        return "\n".join(lines)


def run_explain(
    root: Path,
    targets: Sequence[str] = (),
    limit: Optional[int] = None,
    budget_path: Optional[Path] = None,
) -> ExplainResult:
    """Simulate selection of context sources for ``targets``."""
    root = Path(root)
    budget_path = Path(budget_path) if budget_path else root / BUDGET_NAME
    budget = load_budget(budget_path)
    effective_limit = int(limit) if limit is not None else int(budget.max_context_tokens)
    if effective_limit < 0:
        effective_limit = 0

    manifest = build_manifest(root)
    entries: List[Entry] = manifest.entries
    normalized_targets = [strip_dot_slash(item) for item in targets if item]

    decisions: List[EntryDecision] = []
    for entry in entries:
        in_scope = True
        if normalized_targets:
            in_scope = any(
                path_matches_globs(target, entry.scope) for target in normalized_targets
            )
        decision = EntryDecision(
            entry_id=entry.id,
            path=entry.path,
            kind=entry.kind,
            priority=entry.priority,
            scope=list(entry.scope),
        )
        if not in_scope:
            decision.reason = "scope_mismatch"
            decision.dropped = [
                KeptParagraph(line=line, text=text, tokens=estimate_tokens(text))
                for line, text in split_units(entry.body, entry.body_line)
            ]
            decisions.append(decision)
            continue
        decisions.append(decision)

    ordered = sorted(
        decisions,
        key=lambda item: (-item.priority, item.path),
    )
    source_by_path = {entry.path: entry for entry in entries}
    remaining = effective_limit if effective_limit else 0
    total_available = 0
    total_kept = 0

    for decision in ordered:
        entry = source_by_path[decision.path]
        if decision.reason == "scope_mismatch":
            total_available += entry.tokens_est
            continue
        total_available += entry.tokens_est
        for line, text in split_units(entry.body, entry.body_line):
            tokens = estimate_tokens(text)
            paragraph = KeptParagraph(line=line, text=text, tokens=tokens)
            if not effective_limit:
                decision.kept.append(paragraph)
                decision.tokens_kept += tokens
                total_kept += tokens
                continue
            if tokens <= remaining:
                decision.kept.append(paragraph)
                decision.tokens_kept += tokens
                remaining -= tokens
                total_kept += tokens
            else:
                decision.dropped.append(paragraph)
        if not decision.kept:
            decision.reason = decision.reason or "over_budget"
        elif decision.dropped:
            decision.reason = "partially_trimmed"

    kept = [item for item in ordered if item.is_kept]
    cut = [item for item in ordered if not item.is_kept]
    return ExplainResult(
        targets=normalized_targets,
        limit=effective_limit,
        kept=kept,
        cut=cut,
        total_kept=total_kept,
        total_available=total_available,
        budget_source=str(budget_path),
    )
