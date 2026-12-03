"""Manifest building and drift detection.

``ctx build`` walks the repository, finds every context source, parses
front-matter, extracts directives, estimates tokens and writes
``context.manifest.json``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import MANIFEST_SCHEMA, __version__
from .directives import Directive, extract_directives
from .frontmatter import FrontMatter, read_front_matter
from .util import (
    estimate_tokens,
    iter_files,
    load_json,
    normalize_globs,
    now_iso,
    read_text,
    sha12,
    to_posix_rel,
)

#: kind -> default priority.  Front-matter ``priority:`` always wins.
KIND_PRIORITY: Dict[str, int] = {
    "rule": 100,
    "skill": 70,
    "adr": 60,
    "mcp": 50,
    "repomap": 30,
}

#: kind -> (id prefix, human label)
KIND_LABELS: Dict[str, str] = {
    "rule": "rule",
    "adr": "adr",
    "skill": "skill",
    "mcp": "mcp",
    "repomap": "repomap",
}

ROOT_RULE_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursorrules",
    ".clinerules",
    ".github/copilot-instructions.md",
    ".ctx/repomap.md",
    "mcp.json",
    ".mcp.json",
)

MANIFEST_NAME = "context.manifest.json"
#: Re-exported so callers can ``from .manifest import BUDGET_NAME``.
from .budget import BUDGET_NAME  # noqa: E402,F401  (kept next to MANIFEST_NAME on purpose)

ADR_DIRS = ("docs/adr", "adr", "docs/decisions", "decisions")

_HEADING_RE = None  # set lazily to avoid importing re at module import churn


def _headings(body: str) -> List[str]:
    """Markdown headings (``#``..``######``) of a document body."""
    global _HEADING_RE
    if _HEADING_RE is None:
        import re

        _HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
    out: List[str] = []
    in_fence = False
    for raw in body.splitlines():
        if raw.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(raw)
        if match:
            out.append(match.group(2).strip())
    return out


@dataclass
class Entry:
    """One context source compiled into the manifest."""

    id: str
    path: str
    kind: str
    scope: List[str]
    priority: int
    tokens_est: int
    hash: str
    front_matter: Dict[str, Any] = field(default_factory=dict)
    headings: List[str] = field(default_factory=list)
    provenance: Dict[str, Any] = field(default_factory=dict)
    directives: List[Dict[str, Any]] = field(default_factory=list)
    #: body text kept in memory for lint/measure/explain; never serialised.
    body: str = field(default="", repr=False, compare=False)
    #: raw file text (front-matter included) for hash verification.
    raw: str = field(default="", repr=False, compare=False)
    #: 1-based line number in the raw file where ``body`` starts.
    body_line: int = field(default=1, repr=False, compare=False)

    def as_dict(self) -> Dict[str, Any]:
        """JSON-serialisable projection (deterministic key order)."""
        return {
            "id": self.id,
            "path": self.path,
            "kind": self.kind,
            "scope": list(self.scope),
            "priority": int(self.priority),
            "tokens_est": int(self.tokens_est),
            "hash": self.hash,
            "front_matter": self.front_matter,
            "headings": list(self.headings),
            "provenance": self.provenance,
            "directives": list(self.directives),
        }

    def directive_objects(self) -> List[Directive]:
        """Rehydrate :class:`Directive` objects from the manifest projection."""
        out: List[Directive] = []
        for item in self.directives:
            out.append(
                Directive(
                    text=str(item.get("text", "")),
                    target=str(item.get("target", "")),
                    polarity=1 if int(item.get("polarity", 1)) >= 0 else -1,
                    strength=str(item.get("strength", "soft")),
                    line=int(item.get("line", 1)),
                    path=self.path,
                )
            )
        return out


@dataclass
class Manifest:
    """In-memory manifest."""

    schema: str
    generated_at: str
    tool: Dict[str, str]
    root: str
    entries: List[Entry]

    def by_path(self) -> Dict[str, Entry]:
        return {entry.path: entry for entry in self.entries}

    def as_dict(self) -> Dict[str, Any]:
        by_kind: Dict[str, int] = {}
        for entry in self.entries:
            by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
        return {
            "schema": self.schema,
            "generated_at": self.generated_at,
            "tool": self.tool,
            "root": self.root,
            "entries": [entry.as_dict() for entry in self.entries],
            "stats": {
                "entries": len(self.entries),
                "by_kind": by_kind,
                "total_tokens_est": sum(entry.tokens_est for entry in self.entries),
            },
        }

    def dump(self, path: Path) -> None:
        """Write the manifest as pretty JSON."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(self.as_dict(), handle, indent=2, ensure_ascii=False)
            handle.write("\n")


# --------------------------------------------------------------------------- #
# source discovery
# --------------------------------------------------------------------------- #
def _classify(root: Path, path: Path) -> Optional[Tuple[str, str]]:
    """Return ``(kind, id_hint)`` for a candidate path, or ``None``."""
    rel = to_posix_rel(root, path)
    name = path.name
    lowered = rel.lower()

    if name == "mcp.json" or name == ".mcp.json":
        return "mcp", rel
    if lowered == ".ctx/repomap.md" or lowered.endswith("/.ctx/repomap.md"):
        return "repomap", rel
    if name == "SKILL.md":
        return "skill", rel
    if path.suffix.lower() == ".mdc" and "/.cursor/rules/" in "/" + rel:
        return "rule", rel
    for adr_dir in ADR_DIRS:
        if lowered.startswith(adr_dir + "/") and path.suffix.lower() == ".md":
            return "adr", rel
    if rel in ROOT_RULE_FILES:
        return "rule", rel
    # nested AGENTS.md / CLAUDE.md / GEMINI.md / .cursorrules / .clinerules
    if name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".cursorrules", ".clinerules"):
        return "rule", rel
    return None


def discover_sources(root: Path, max_files: int = 20000) -> List[Tuple[str, Path]]:
    """Find every context source under ``root``.

    Returns a deterministically ordered list of ``(kind, path)`` tuples.
    """
    root = Path(root)
    found: List[Tuple[str, Path]] = []
    seen: set[str] = set()
    for path in iter_files(root, max_files=max_files):
        classified = _classify(root, path)
        if classified is None:
            continue
        kind, rel = classified
        if rel in seen:
            continue
        seen.add(rel)
        found.append((kind, path))
    found.sort(key=lambda item: (item[0], to_posix_rel(root, item[1])))
    return found


# --------------------------------------------------------------------------- #
# entry construction
# --------------------------------------------------------------------------- #
def _scope_for(kind: str, front: FrontMatter) -> List[str]:
    """Scope globs: front-matter ``globs``/``paths`` else match everything."""
    globs = front.get_list("globs", "paths", "scope")
    if globs:
        return normalize_globs(globs)
    if kind == "adr":
        # ADRs are background knowledge, they apply globally but rank lower.
        return ["**/*"]
    return ["**/*"]


def _priority_for(kind: str, front: FrontMatter) -> int:
    value = front.data.get("priority")
    if isinstance(value, bool):
        return KIND_PRIORITY.get(kind, 50)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return KIND_PRIORITY.get(kind, 50)


def _front_matter_public(data: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only JSON-serialisable front-matter values."""
    out: Dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value
        elif isinstance(value, list):
            out[key] = [
                item
                for item in value
                if isinstance(item, (str, int, float, bool)) or item is None
            ]
        elif isinstance(value, dict):
            out[key] = {
                str(k): v
                for k, v in value.items()
                if isinstance(v, (str, int, float, bool)) or v is None
            }
    return out


def _mcp_servers(raw: str) -> List[str]:
    """Tolerant extraction of MCP server names from ``mcp.json``."""
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    servers = data.get("mcpServers") or data.get("servers") or {}
    if isinstance(servers, dict):
        return sorted(str(name) for name in servers.keys())
    if isinstance(servers, list):
        out = []
        for item in servers:
            if isinstance(item, dict):
                out.append(str(item.get("name") or item.get("id") or "unnamed"))
        return sorted(out)
    return []


def build_entry(root: Path, kind: str, path: Path, timestamp: str) -> Entry:
    """Compile one source file into an :class:`Entry`."""
    root = Path(root)
    rel = to_posix_rel(root, path)
    raw = read_text(path)
    front = read_front_matter(raw)
    body = front.body if front.present else raw
    scope = _scope_for(kind, front)
    priority = _priority_for(kind, front)

    front_public = _front_matter_public(front.data)
    if kind == "mcp":
        servers = _mcp_servers(raw)
        if servers:
            front_public["servers"] = servers

    directives = [
        item.as_dict() for item in extract_directives(body, path=rel, first_line=front.body_line)
    ]

    return Entry(
        id=f"{kind}:{rel}",
        path=rel,
        kind=kind,
        scope=scope,
        priority=priority,
        tokens_est=estimate_tokens(body),
        hash=sha12(raw),
        front_matter=front_public,
        headings=_headings(body),
        provenance={
            "generated_at": timestamp,
            "tool": "ctxplane",
            "version": __version__,
        },
        directives=directives,
        body=body,
        raw=raw,
        body_line=front.body_line if front.present else 1,
    )


def build_manifest(root: Path, timestamp: Optional[str] = None) -> Manifest:
    """Scan ``root`` and build a fresh :class:`Manifest`."""
    root = Path(root)
    stamp = timestamp or now_iso()
    entries: List[Entry] = []
    used_ids: set[str] = set()
    for kind, path in discover_sources(root):
        try:
            entry = build_entry(root, kind, path, stamp)
        except OSError:
            continue
        if entry.id in used_ids:
            entry.id = f"{entry.id}#2"
        used_ids.add(entry.id)
        entries.append(entry)
    return Manifest(
        schema=MANIFEST_SCHEMA,
        generated_at=stamp,
        tool={"name": "ctxplane", "version": __version__},
        root=".",
        entries=entries,
    )


# --------------------------------------------------------------------------- #
# loading & drift
# --------------------------------------------------------------------------- #
def load_manifest(path: Path) -> Optional[Manifest]:
    """Load a manifest from disk, returning ``None`` when missing/invalid."""
    data = load_json(path, default=None)
    if not isinstance(data, dict):
        return None
    entries_raw = data.get("entries")
    if not isinstance(entries_raw, list):
        entries_raw = []
    entries: List[Entry] = []
    for item in entries_raw:
        if not isinstance(item, dict):
            continue
        try:
            entries.append(
                Entry(
                    id=str(item.get("id", "")),
                    path=str(item.get("path", "")),
                    kind=str(item.get("kind", "rule")),
                    scope=[str(part) for part in item.get("scope", ["**/*"])]
                    if isinstance(item.get("scope"), list)
                    else ["**/*"],
                    priority=int(item.get("priority", 50)),
                    tokens_est=int(item.get("tokens_est", 0)),
                    hash=str(item.get("hash", "")),
                    front_matter=item.get("front_matter")
                    if isinstance(item.get("front_matter"), dict)
                    else {},
                    headings=[str(h) for h in item.get("headings", [])]
                    if isinstance(item.get("headings"), list)
                    else [],
                    provenance=item.get("provenance")
                    if isinstance(item.get("provenance"), dict)
                    else {},
                    directives=[d for d in item.get("directives", []) if isinstance(d, dict)]
                    if isinstance(item.get("directives"), list)
                    else [],
                )
            )
        except (TypeError, ValueError):
            continue
    return Manifest(
        schema=str(data.get("schema", MANIFEST_SCHEMA)),
        generated_at=str(data.get("generated_at", "")),
        tool=data.get("tool") if isinstance(data.get("tool"), dict) else {},
        root=str(data.get("root", ".")),
        entries=entries,
    )


@dataclass
class Drift:
    """Difference between the manifest on disk and the working tree."""

    modified: List[Tuple[str, str, str]] = field(default_factory=list)  # path, old, new
    deleted: List[str] = field(default_factory=list)
    added: List[str] = field(default_factory=list)
    missing_manifest: bool = False

    @property
    def empty(self) -> bool:
        return not (self.modified or self.deleted or self.added or self.missing_manifest)

    def summary(self) -> str:
        return (
            f"modified={len(self.modified)} deleted={len(self.deleted)} "
            f"added={len(self.added)} manifest_missing={self.missing_manifest}"
        )


def detect_drift(root: Path, manifest_path: Path) -> Drift:
    """Compare the manifest against the current working tree."""
    manifest = load_manifest(manifest_path)
    if manifest is None:
        return Drift(missing_manifest=True)
    recorded = {entry.path: entry.hash for entry in manifest.entries}
    current: Dict[str, str] = {}
    for kind, path in discover_sources(Path(root)):
        rel = to_posix_rel(Path(root), path)
        try:
            current[rel] = sha12(read_text(path))
        except OSError:
            continue
    drift = Drift()
    for rel, old_hash in recorded.items():
        if rel not in current:
            drift.deleted.append(rel)
        elif current[rel] != old_hash:
            drift.modified.append((rel, old_hash, current[rel]))
    for rel in current:
        if rel not in recorded:
            drift.added.append(rel)
    drift.modified.sort()
    drift.deleted.sort()
    drift.added.sort()
    return drift
