"""Structured handoff between agents (``handoff.json``).

A2A / OpenAI Handoffs style consumers should not have to read a 40 MB
transcript to learn four facts: what is the goal, which constraints are still
binding, which files already changed, and what is still open.  ``ctx handoff``
writes exactly that.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import HANDOFF_SCHEMA, __version__
from .manifest import MANIFEST_NAME, build_manifest, detect_drift, load_manifest
from .trace import parse_transcript
from .util import now_iso, truncate

OPEN_MARKER_RE = re.compile(r"<!--\s*ctx:open\s*-->")
OPEN_MARKER_END_RE = re.compile(r"<!--\s*/ctx:open\s*-->")
OPEN_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*(open questions?|未决问题|待定问题|open issues?)\s*$", re.IGNORECASE)
HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
BULLET_RE = re.compile(r"^\s{0,6}(?:[-*+]|\d+[.)])\s+(.*)$")


class HandoffError(RuntimeError):
    """Raised when the handoff cannot be produced (e.g. unreadable root)."""


def git_changed_files(root: Path, timeout: float = 10.0) -> List[Dict[str, str]]:
    """``git status --porcelain`` as ``[{status, path}]``; empty when git is absent."""
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []
    out: List[Dict[str, str]] = []
    for line in completed.stdout.splitlines():
        if len(line) < 4:
            continue
        status = line[:2].strip() or "?"
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        out.append({"status": status, "path": path.strip('"')})
    return out


def _open_questions_from(entries: List[Entry]) -> List[Dict[str, Any]]:
    """Collect open questions from ``<!-- ctx:open -->`` blocks or headings."""
    found: List[Dict[str, Any]] = []
    for entry in entries:
        lines = entry.body.splitlines()
        index = 0
        while index < len(lines):
            raw = lines[index]
            line_no = entry.body_line + index
            if OPEN_MARKER_RE.search(raw):
                index += 1
                while index < len(lines) and not OPEN_MARKER_END_RE.search(lines[index]):
                    text = lines[index].strip()
                    if text:
                        found.append(
                            {
                                "path": entry.path,
                                "line": entry.body_line + index,
                                "text": BULLET_RE.sub(r"\1", text).strip(),
                            }
                        )
                    index += 1
            elif OPEN_HEADING_RE.match(raw):
                level = len(HEADING_RE.match(raw).group(1))  # type: ignore[union-attr]
                index += 1
                while index < len(lines):
                    candidate = lines[index]
                    match = HEADING_RE.match(candidate)
                    if match and len(match.group(1)) <= level:
                        break
                    text = candidate.strip()
                    if text:
                        found.append(
                            {
                                "path": entry.path,
                                "line": entry.body_line + index,
                                "text": BULLET_RE.sub(r"\1", text).strip(),
                            }
                        )
                    index += 1
                continue
            index += 1
    return found


def _adr_refs(entries: List[Entry]) -> List[Dict[str, Any]]:
    refs: List[Dict[str, Any]] = []
    for entry in entries:
        if entry.kind != "adr":
            continue
        title = entry.headings[0] if entry.headings else Path(entry.path).stem
        refs.append(
            {
                "path": entry.path,
                "title": title,
                "status": str(entry.front_matter.get("status", "")) or None,
                "deciders": entry.front_matter.get("deciders"),
                "hash": entry.hash,
            }
        )
    return refs


def build_handoff(
    root: Path,
    goal: str = "",
    transcript_path: Optional[Path] = None,
    top_n: int = 10,
    budget_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build the handoff document as a plain dict."""
    root = Path(root)
    manifest_path = root / MANIFEST_NAME
    # Always rescan: the on-disk manifest has hashes but no bodies, and the
    # handoff needs bodies for open questions and ADR titles.
    stored = load_manifest(manifest_path)
    manifest = build_manifest(root)
    entries = manifest.entries
    drift = detect_drift(root, manifest_path)

    ordered = sorted(entries, key=lambda item: (-item.priority, item.path))
    rules = [
        {
            "id": entry.id,
            "path": entry.path,
            "kind": entry.kind,
            "priority": entry.priority,
            "hash": entry.hash,
            "tokens_est": entry.tokens_est,
            "scope": list(entry.scope),
        }
        for entry in ordered[: max(1, top_n)]
    ]

    payload: Dict[str, Any] = {
        "schema": HANDOFF_SCHEMA,
        "generated_at": now_iso(),
        "tool": {"name": "ctxplane", "version": __version__},
        "goal": goal,
        "manifest": {
            "path": MANIFEST_NAME,
            "built_at": stored.generated_at if stored else None,
            "in_sync": drift.empty and stored is not None,
            "entries": len(entries),
            "total_tokens_est": sum(entry.tokens_est for entry in entries),
        },
        "rules": rules,
        "adr_refs": _adr_refs(entries),
        "changed_files": git_changed_files(root),
        "consumed": {},
        "open_questions": _open_questions_from(entries),
        "next_steps": [
            "Read rules in priority order; the top item wins on conflict.",
            "Do not re-read files listed in changed_files before checking their diff.",
            "Re-run `ctx lint --strict` and `ctx gate --transcript ...` before finishing.",
        ],
    }

    if transcript_path:
        transcript = parse_transcript(Path(transcript_path))
        payload["consumed"] = {
            "transcript": str(transcript_path),
            "total_tokens": transcript.total_tokens,
            "steps": transcript.total_steps,
            "agents": [
                {
                    "agent": agent.agent,
                    "total_tokens": agent.total,
                    "steps": agent.steps,
                    "context_size": agent.max_context,
                }
                for agent in transcript.ordered()
            ],
        }
    if budget_path:
        payload["budget"] = str(budget_path)
    return payload


def handoff_summary(payload: Dict[str, Any]) -> str:
    """One-screen summary for the CLI."""
    rules = payload.get("rules", [])
    changed = payload.get("changed_files", [])
    open_q = payload.get("open_questions", [])
    consumed = payload.get("consumed") or {}
    lines = [
        "ctxplane handoff",
        f"  schema        {payload.get('schema')}",
        f"  generated_at  {payload.get('generated_at')}",
        f"  goal          {payload.get('goal') or '<unset - pass --goal>'}",
        f"  rules         {len(rules)} (top priority: "
        + ", ".join(f"{item['path']}@{item['priority']}" for item in rules[:3] or [])
        + ")",
        f"  adr_refs      {len(payload.get('adr_refs', []))}",
        f"  changed_files {len(changed)}"
        + (" (" + truncate(", ".join(item['path'] for item in changed[:5]), 90) + ")" if changed else ""),
        f"  open_questions {len(open_q)}",
    ]
    if consumed:
        lines.append(
            f"  consumed      {consumed.get('total_tokens', 0)} tokens, "
            f"{consumed.get('steps', 0)} steps, {len(consumed.get('agents', []))} agent(s)"
        )
    else:
        lines.append("  consumed      (no --transcript; token accounting omitted)")
    return "\n".join(lines)
