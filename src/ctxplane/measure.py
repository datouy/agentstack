"""Token attribution by *semantic source* and dead-weight analysis.

``ctx measure`` answers a question that file-granular packers cannot answer:
**who made the payload big?**  Sources are:

* ``rule`` - AGENTS.md / CLAUDE.md / GEMINI.md / .cursorrules / .mdc / copilot
* ``adr`` - architecture decision records
* ``skill`` - ``**/SKILL.md``
* ``mcp`` - ``mcp.json`` server descriptions
* ``repomap`` - ``.ctx/repomap.md``
* ``code`` - the repository source itself (what a packer would inline)

It also reports the *cross-file duplicate paragraph ratio* (5-gram shingle
Jaccard, paragraph granularity) and a dead-weight list: duplicated, vague,
stale and never-matching rules.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .budget import BUDGET_NAME
from .lint import run_lint
from .manifest import MANIFEST_NAME, Entry, build_manifest
from .util import (
    collect_repo_files,
    estimate_tokens,
    is_code_file,
    jaccard,
    percent,
    shingles,
    split_units,
    truncate,
    word_tokens,
)

SOURCE_ORDER = ("rule", "adr", "skill", "mcp", "repomap", "code")
DUPLICATE_THRESHOLD = 0.85
SHINGLE_SIZE = 5
#: Safety cap so measuring a monorepo stays fast.
CODE_FILE_CAP = 3000


@dataclass
class SourceStat:
    """One semantic source row."""

    source: str
    files: int = 0
    tokens: int = 0
    share: float = 0.0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "files": self.files,
            "tokens_est": self.tokens,
            "share_pct": self.share,
        }


@dataclass
class DeadWeight:
    """One actionable trimming suggestion."""

    kind: str
    path: str
    line: int
    tokens: int
    message: str
    suggestion: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "path": self.path,
            "line": int(self.line),
            "tokens_est": int(self.tokens),
            "message": self.message,
            "suggestion": self.suggestion,
        }


@dataclass
class ParagraphRef:
    """A paragraph inside a context source."""

    path: str
    line: int
    text: str
    tokens: int
    shingles: List[str]
    kind: str


@dataclass
class MeasureReport:
    """Result of ``ctx measure``."""

    sources: List[SourceStat] = field(default_factory=list)
    total_tokens: int = 0
    duplicate_tokens: int = 0
    duplicate_ratio: float = 0.0
    duplicate_pairs: List[Dict[str, Any]] = field(default_factory=list)
    dead_weight: List[DeadWeight] = field(default_factory=list)
    entries: List[Dict[str, Any]] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)

    def top(self, n: int) -> List[Dict[str, Any]]:
        return sorted(self.entries, key=lambda item: -item["tokens_est"])[: max(0, n)]

    def to_text(self, top_n: int = 10) -> str:
        lines: List[str] = []
        lines.append(f"ctxplane measure - semantic source attribution (estimate, not a tokenizer)")
        lines.append("")
        header = f"{'source':10s} {'files':>6s} {'tokens~':>9s} {'share':>7s}"
        lines.append(header)
        lines.append("-" * len(header))
        for stat in self.sources:
            lines.append(
                f"{stat.source:10s} {stat.files:6d} {stat.tokens:9d} {stat.share:6.1f}%"
            )
        lines.append("-" * len(header))
        lines.append(f"{'total':10s} {'':>6s} {self.total_tokens:9d} {100.0:6.1f}%")
        lines.append("")
        lines.append(
            f"cross-file duplicate paragraphs: {self.duplicate_ratio:.1%} "
            f"({self.duplicate_tokens} tokens~ of the rule plane, "
            f"{len(self.duplicate_pairs)} near-duplicate pair(s), "
            f"{SHINGLE_SIZE}-gram Jaccard >= {DUPLICATE_THRESHOLD})"
        )
        if top_n:
            lines.append("")
            lines.append(f"top {top_n} sources by cost:")
            for item in self.top(top_n):
                lines.append(
                    f"  {item['tokens_est']:7d} tokens~  {item['kind']:8s} {item['path']}"
                )
        if self.dead_weight:
            lines.append("")
            lines.append(f"dead weight ({len(self.dead_weight)} item(s)):")
            for item in self.dead_weight:
                lines.append(
                    f"  [{item.kind}] {item.path}:{item.line} (~{item.tokens} tokens~) {item.message}"
                )
                lines.append(f"      fix: {item.suggestion}")
        else:
            lines.append("")
            lines.append("dead weight: none - every rule is unique, concrete and scoped.")
        return "\n".join(lines)

    def to_json(self) -> str:
        payload = {
            "schema": "ctxplane/measure/v1",
            "total_tokens_est": self.total_tokens,
            "sources": [item.as_dict() for item in self.sources],
            "duplicates": {
                "paragraph_ratio": round(self.duplicate_ratio, 4),
                "tokens_est": self.duplicate_tokens,
                "shingle_size": SHINGLE_SIZE,
                "threshold": DUPLICATE_THRESHOLD,
                "pairs": self.duplicate_pairs,
            },
            "dead_weight": [item.as_dict() for item in self.dead_weight],
            "entries": self.entries,
            "stats": self.stats,
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)


def _units(entry: Entry) -> List[Tuple[int, str]]:
    """Paragraph units of one entry, with bullets split per line."""
    return split_units(entry.body, entry.body_line)


def _collect_paragraphs(entries: Sequence[Entry]) -> List[ParagraphRef]:
    refs: List[ParagraphRef] = []
    for entry in entries:
        for line_no, text in _units(entry):
            stripped = text.strip()
            if not stripped or stripped.startswith("---"):
                continue
            tokens = word_tokens(stripped)
            if not tokens:
                continue
            refs.append(
                ParagraphRef(
                    path=entry.path,
                    line=line_no,
                    text=stripped,
                    tokens=estimate_tokens(stripped),
                    shingles=shingles(tokens, SHINGLE_SIZE),
                    kind=entry.kind,
                )
            )
    return refs


def _duplicate_analysis(
    refs: Sequence[ParagraphRef],
) -> Tuple[int, List[Dict[str, Any]], set]:
    """Return (duplicate tokens, pair list, indices that are duplicates)."""
    duplicate_tokens = 0
    pairs: List[Dict[str, Any]] = []
    marked: set = set()
    for index, left in enumerate(refs):
        for other_index in range(index + 1, len(refs)):
            right = refs[other_index]
            if left.path == right.path and left.text == right.text:
                score = 1.0
            else:
                score = jaccard(left.shingles, right.shingles)
            if score < DUPLICATE_THRESHOLD:
                continue
            if left.path == right.path:
                continue
            if index not in marked:
                duplicate_tokens += left.tokens
                marked.add(index)
            if other_index not in marked:
                duplicate_tokens += right.tokens
                marked.add(other_index)
            pairs.append(
                {
                    "a": {"path": left.path, "line": left.line, "tokens_est": left.tokens},
                    "b": {"path": right.path, "line": right.line, "tokens_est": right.tokens},
                    "similarity": round(score, 3),
                    "preview": truncate(left.text, 90),
                }
            )
    return duplicate_tokens, pairs, marked


def _code_tokens(root: Path) -> Tuple[int, int, bool]:
    files = collect_repo_files(root)
    total = 0
    count = 0
    truncated = False
    for rel in files:
        path = Path(root) / rel
        if not is_code_file(path):
            continue
        if count >= CODE_FILE_CAP:
            truncated = True
            break
        try:
            total += estimate_tokens(
                path.read_text(encoding="utf-8-sig", errors="replace")
            )
        except OSError:
            continue
        count += 1
    return total, count, truncated


def run_measure(
    root: Path,
    budget_path: Optional[Path] = None,
    include_code: bool = True,
) -> MeasureReport:
    """Attribute tokens by semantic source and compute dead weight."""
    root = Path(root)
    manifest = build_manifest(root)
    entries = manifest.entries

    totals: Dict[str, Tuple[int, int]] = {source: (0, 0) for source in SOURCE_ORDER}
    entry_rows: List[Dict[str, Any]] = []
    for entry in entries:
        files, tokens = totals.get(entry.kind, (0, 0))
        totals[entry.kind] = (files + 1, tokens + entry.tokens_est)
        entry_rows.append(
            {
                "id": entry.id,
                "path": entry.path,
                "kind": entry.kind,
                "tokens_est": entry.tokens_est,
                "priority": entry.priority,
                "scope": list(entry.scope),
            }
        )
    rule_tokens = sum(tokens for _, tokens in totals.values())
    total = rule_tokens

    if include_code:
        code_total, code_files, truncated = _code_tokens(root)
        totals["code"] = (code_files, code_total)
        total += code_total
        if truncated:
            entry_rows.append(
                {
                    "id": "code:<capped>",
                    "path": f"<code files capped at {CODE_FILE_CAP}>",
                    "kind": "code",
                    "tokens_est": code_total,
                    "priority": 0,
                    "scope": ["**/*"],
                }
            )

    sources = [
        SourceStat(
            source=name,
            files=totals[name][0],
            tokens=totals[name][1],
            share=percent(totals[name][1], total),
        )
        for name in SOURCE_ORDER
    ]

    refs = _collect_paragraphs(entries)
    duplicate_tokens, pairs, _marked = _duplicate_analysis(refs)
    ratio = percent(duplicate_tokens, rule_tokens) / 100.0 if rule_tokens else 0.0

    # ---- dead weight ---------------------------------------------------- #
    dead: List[DeadWeight] = []
    lint_report = run_lint(root, budget_path=budget_path or root / BUDGET_NAME)
    by_line: Dict[Tuple[str, int], ParagraphRef] = {(ref.path, ref.line): ref for ref in refs}
    for pair in pairs:
        path = pair["b"]["path"]
        line = pair["b"]["line"]
        ref = by_line.get((path, line))
        dead.append(
            DeadWeight(
                kind="duplicate",
                path=path,
                line=line,
                tokens=pair["b"]["tokens_est"],
                message=f"paragraph duplicates {pair['a']['path']}:{pair['a']['line']} "
                f"(similarity {pair['similarity']:.2f})",
                suggestion="Delete the copy and reference the canonical file by path.",
            )
        )
    for finding in lint_report.findings:
        if finding.code == "VAGUE_RULE":
            ref = by_line.get((finding.path, finding.line))
            dead.append(
                DeadWeight(
                    kind="vague",
                    path=finding.path,
                    line=finding.line,
                    tokens=ref.tokens if ref else 0,
                    message=finding.message,
                    suggestion=finding.suggestion,
                )
            )
        elif finding.code in ("STALE_PATH", "STALE_COMMAND"):
            ref = by_line.get((finding.path, finding.line))
            dead.append(
                DeadWeight(
                    kind="stale",
                    path=finding.path,
                    line=finding.line,
                    tokens=ref.tokens if ref else 0,
                    message=finding.message,
                    suggestion=finding.suggestion,
                )
            )

    # ---- scope that never matches --------------------------------------- #
    repo_files = collect_repo_files(root)
    from .util import path_matches_globs

    for entry in entries:
        globs = entry.scope
        if globs == ["**/*"]:
            continue
        matched = [rel for rel in repo_files if path_matches_globs(rel, globs)]
        if not matched:
            dead.append(
                DeadWeight(
                    kind="scope_never_matches",
                    path=entry.path,
                    line=1,
                    tokens=entry.tokens_est,
                    message=f"scope {globs} matches no file in the repository",
                    suggestion="Fix the globs or delete the rule; it can never be applied.",
                )
            )

    dead.sort(key=lambda item: (-item.tokens, item.path, item.line))

    return MeasureReport(
        sources=sources,
        total_tokens=total,
        duplicate_tokens=duplicate_tokens,
        duplicate_ratio=ratio,
        duplicate_pairs=pairs,
        dead_weight=dead,
        entries=entry_rows,
        stats={
            "root": str(root),
            "entries": len(entries),
            "rule_tokens_est": rule_tokens,
            "paragraphs": len(refs),
            "manifest": MANIFEST_NAME,
            "budget_source": str(budget_path or root / BUDGET_NAME),
        },
    )
