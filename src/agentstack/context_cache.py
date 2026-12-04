"""Incremental cache key and storage for the ctxplane stage.

The cache stores only files ctxplane can classify as context sources, plus the
root budget file.  A hit therefore avoids rescanning and parsing unchanged rules
without turning arbitrary workspace files into cache dependencies.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Mapping, Optional


CACHE_SCHEMA = "agentstack/context-cache@1"
# Bump when the set of inputs or invalidation semantics changes.
CACHE_RULE_VERSION = "ctxplane-context-inputs@1"

# Keep this aligned with ctxplane.util.SKIP_DIRS.  A broader scan only causes
# extra invalidations; it must never leave a context source outside the key.
SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".idea",
    ".next",
    ".cache",
})

ROOT_RULE_FILES = frozenset({
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursorrules",
    ".clinerules",
    ".github/copilot-instructions.md",
    ".ctx/repomap.md",
    "mcp.json",
    ".mcp.json",
})
NESTED_RULE_FILES = frozenset({
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursorrules",
    ".clinerules",
    "mcp.json",
    ".mcp.json",
    "SKILL.md",
})
ADR_DIRS = ("docs/adr", "adr", "docs/decisions", "decisions")
BUDGET_NAME = "context.budget.json"


def cache_path(out_root: Path) -> Path:
    """Return the shared cache location for one ``.agentstack`` root."""
    return Path(out_root).expanduser().resolve() / "cache" / "context.json"


def _relative(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return path.as_posix()


def _is_context_source(relative: str, name: str) -> bool:
    normalized = relative.lower()
    if relative in ROOT_RULE_FILES:
        return True
    if normalized == ".ctx/repomap.md" or normalized.endswith("/.ctx/repomap.md"):
        return True
    if name in NESTED_RULE_FILES:
        return True
    if path_suffix(name) == ".mdc" and "/.cursor/rules/" in "/" + normalized:
        return True
    if path_suffix(name) == ".md" and any(
        normalized.startswith(directory + "/") for directory in ADR_DIRS
    ):
        return True
    return False


def path_suffix(name: str) -> str:
    """Small helper kept separate so matching remains easy to audit."""
    return Path(name).suffix.lower()


def _source_files(root: Path) -> list[tuple[Path, str]]:
    root = Path(root)
    found: list[tuple[Path, str]] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        base = Path(directory)
        for name in sorted(filenames):
            path = base / name
            # ctxplane follows file symlinks.  Hash their target content so a
            # retargeted or changed context file cannot reuse stale lint data.
            if not path.is_file():
                continue
            relative = _relative(root, path)
            if _is_context_source(relative, name):
                found.append((path, relative))
    found.sort(key=lambda item: item[1])
    return found


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_key(workspace: Path, tool_version: Optional[str]) -> Dict[str, Any]:
    """Build a deterministic key for every input that can affect build/lint."""
    workspace = Path(workspace).resolve()
    files: list[Dict[str, str]] = []
    for path, relative in _source_files(workspace):
        try:
            files.append({"path": relative, "sha256": _file_hash(path)})
        except OSError:
            continue
    budget_path = workspace / BUDGET_NAME
    budget: Optional[Dict[str, str]] = None
    if budget_path.is_file():
        try:
            budget = {"path": BUDGET_NAME, "sha256": _file_hash(budget_path)}
        except OSError:
            budget = None
    return {
        "rule_version": CACHE_RULE_VERSION,
        "tool_version": tool_version or "unknown",
        "files": files,
        "budget": budget,
    }


def fingerprint(key: Mapping[str, Any]) -> str:
    encoded = json.dumps(key, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load(path: Path, key_fingerprint: str) -> Optional[Dict[str, Any]]:
    """Load a matching cache entry, treating every invalid form as a miss."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != CACHE_SCHEMA:
        return None
    if payload.get("fingerprint") != key_fingerprint:
        return None
    manifest = payload.get("manifest")
    lint = payload.get("lint")
    if not isinstance(manifest, dict) or not isinstance(lint, dict):
        return None
    return {
        "manifest": manifest,
        "lint": lint,
        "created_at": payload.get("created_at"),
    }


def save(
    path: Path,
    *,
    key_fingerprint: str,
    created_at: str,
    manifest: Mapping[str, Any],
    lint: Mapping[str, Any],
) -> None:
    """Atomically write a cache entry; failures are non-fatal for the caller."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": CACHE_SCHEMA,
        "fingerprint": key_fingerprint,
        "created_at": created_at,
        "manifest": dict(manifest),
        "lint": dict(lint),
    }
    descriptor, temporary = tempfile.mkstemp(prefix=".context-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def refreshed_manifest(manifest: Mapping[str, Any], generated_at: str) -> Dict[str, Any]:
    """Reuse parsed entries while making the artifact timestamp belong to this run."""
    result = copy.deepcopy(dict(manifest))
    result["generated_at"] = generated_at
    entries = result.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            provenance = entry.get("provenance")
            if isinstance(provenance, dict):
                provenance["generated_at"] = generated_at
    return result


def write_manifest(manifest: Mapping[str, Any], path: Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
