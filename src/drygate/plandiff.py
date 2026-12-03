"""Build and load the audit document: ``plandiff.json``.

Schema (``drygate/plandiff@1``)::

    {
      "schema": "drygate/plandiff@1",
      "generated_by": {"name": "drygate", "version": "0.1.0"},
      "run": {...},
      "files": {"added": [], "modified": [], "deleted": []},
      "network": [],
      "commands": [],
      "tools": [],
      "cost": {...},
      "observations": {"limits": []}
    }

Everything in the document is JSON-serialisable by design: the file is meant
to be committed, reviewed in a PR and diffed between two runs.
"""

from __future__ import annotations

import difflib
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from . import PLANDIFF_SCHEMA, __version__
from .snapshot import FileState, read_stashed

__all__ = [
    "PlandiffError",
    "DiffOptions",
    "build_plandiff",
    "compute_file_changes",
    "read_text_file",
    "load_plandiff",
    "summarize",
    "network_targets",
    "DEFAULT_DIFF_OPTIONS",
]

#: Honest limits copied into every plandiff so nobody over-reads the artifact.
OBSERVATION_LIMITS: tuple[str, ...] = (
    "文件：仅记录 drygate run 期间目标工作区内 regular file 的增/改/删；"
    "子进程写到工作区之外的路径不可见。",
    "网络：Python 侧 socket 钩子 + 收录代理；非 Python 进程的裸 TCP 只能看到目标 host:port。",
    "网络：HTTPS 记录的是 CONNECT 目标域名与字节数，不解析 TLS 内容（不做 MITM）。",
    "命令：PATH shim 观测；用绝对路径调用、shell 内建命令（cd/echo/set）不会被记录。",
    "工具：只包含 agent 主动写入 DRYGATE_TOOL_LOG 的结构化工具调用记录。",
    "全部观测均为 best-effort，不构成内核级隔离；需要强隔离请叠加真沙箱。",
)


class PlandiffError(Exception):
    """Raised for malformed or unsupported plandiff documents."""


@dataclass(frozen=True)
class DiffOptions:
    """Knobs for the file-diff stage."""

    max_diff_bytes: int = 512 * 1024
    max_diff_lines: int = 200
    context_lines: int = 3
    encoding: str = "utf-8"


DEFAULT_DIFF_OPTIONS = DiffOptions()


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def read_text_file(path: Path, max_bytes: int) -> "tuple[Optional[str], bool, Optional[str]]":
    """Read *path* for diffing.

    Returns ``(text, binary, reason)``.  ``reason`` explains why ``text`` is
    ``None`` (binary content, too large, unreadable).
    """
    try:
        if not path.is_file():
            return None, False, "not a file"
        size = path.stat().st_size
        if size > max_bytes:
            return None, False, f"file larger than {max_bytes} bytes"
        data = path.read_bytes()
    except OSError as exc:
        return None, False, f"unreadable: {exc}"
    if _looks_binary(data):
        return None, True, "binary content"
    try:
        return data.decode("utf-8", errors="strict"), False, None
    except UnicodeDecodeError:
        try:
            return data.decode("utf-8", errors="replace"), False, "decoded with replacement chars"
        except Exception:  # pragma: no cover - defensive
            return None, True, "undecodable content"


def _read_before_text(
    stash: "Path | str | None",
    digest: "str | None",
    options: DiffOptions,
) -> "tuple[Optional[str], bool, Optional[str]]":
    """Read the pre-run content of a modified file from the stash."""
    if stash is None:
        return None, False, "no before-content stash (snapshot taken without content)"
    data = read_stashed(stash, digest)
    if data is None:
        return None, False, "before content not stashed (binary or oversized at snapshot time)"
    if _looks_binary(data):
        return None, True, "binary content"
    return data.decode("utf-8", errors="replace"), False, None


def _unified_diff(
    before_text: str,
    after_text: str,
    rel_path: str,
    options: DiffOptions,
) -> "tuple[str, int, int, bool]":
    """Return ``(diff_text, lines_added, lines_removed, truncated)``."""
    before_lines = before_text.splitlines(keepends=True)
    after_lines = after_text.splitlines(keepends=True)
    raw = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=options.context_lines,
            lineterm="\n",
        )
    )
    added = 0
    removed = 0
    for line in raw:
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    truncated = len(raw) > options.max_diff_lines
    text = "".join(raw[: options.max_diff_lines])
    if truncated:
        text += f"\n... diff truncated at {options.max_diff_lines} lines ...\n"
    return text, added, removed, truncated


def compute_file_changes(
    before: Dict[str, FileState],
    after: Dict[str, FileState],
    root: "Path | str",
    options: DiffOptions = DEFAULT_DIFF_OPTIONS,
    before_stash: "Path | str | None" = None,
) -> Dict[str, List[dict]]:
    """Compare two snapshots of the same workspace *root*.

    ``root`` must hold the *post-run* files.  ``before_stash`` is the
    content-addressed stash written by :func:`drygate.snapshot.take_snapshot`
    for the pre-run snapshot; it supplies the "before" text of modified files.
    """
    root_path = Path(root)
    added: List[dict] = []
    modified: List[dict] = []
    deleted: List[dict] = []

    for rel in sorted(set(after) - set(before)):
        state = after[rel]
        added.append({"path": rel, "size": state.size, "sha256": state.sha256})

    for rel in sorted(set(before) - set(after)):
        state = before[rel]
        deleted.append({"path": rel, "size": state.size, "sha256": state.sha256})

    for rel in sorted(set(before) & set(after)):
        old = before[rel]
        new = after[rel]
        if old.same_content(new):
            continue
        entry: Dict[str, Any] = {
            "path": rel,
            "size": new.size,
            "old_size": old.size,
            "sha256": new.sha256,
            "binary": False,
            "truncated": False,
            "lines_added": 0,
            "lines_removed": 0,
            "diff": "",
            "note": "",
        }
        before_text, before_binary, before_reason = _read_before_text(
            before_stash, old.sha256, options
        )
        new_text, new_binary, new_reason = read_text_file(root_path / rel, options.max_diff_bytes)
        if new_binary or before_binary:
            entry["binary"] = True
            entry["note"] = "binary file; content diff skipped"
            modified.append(entry)
            continue
        if new_text is None or before_text is None:
            entry["note"] = new_reason or before_reason or "content unavailable"
            entry["truncated"] = True
            modified.append(entry)
            continue
        diff_text, added_lines, removed_lines, truncated = _unified_diff(
            before_text, new_text, rel, options
        )
        entry["diff"] = diff_text
        entry["lines_added"] = added_lines
        entry["lines_removed"] = removed_lines
        entry["truncated"] = truncated
        modified.append(entry)

    return {"added": added, "modified": modified, "deleted": deleted}


def network_targets(document: Dict[str, Any]) -> List["tuple[dict, str]"]:
    """``[(event, host), ...]`` for egress attempts that matter to the gate.

    ``dns`` events only count when denied: an allowed lookup is followed by a
    ``connect``/``http``/``tunnel`` event anyway, and counting both would
    inflate budgets.
    """
    targets: List["tuple[dict, str]"] = []
    for event in document.get("network", []) or []:
        if not isinstance(event, dict):
            continue
        kind = str(event.get("kind", ""))
        host = str(event.get("host", "") or "")
        if not host:
            continue
        if kind == "dns" and str(event.get("decision", "")) != "deny":
            continue
        targets.append((event, host))
    return targets


def summarize(files: Dict[str, List[dict]]) -> Dict[str, int]:
    """Aggregate counters used by the gate and by ``drygate report``."""
    modified = files.get("modified", [])
    return {
        "files_added": len(files.get("added", [])),
        "files_modified": len(modified),
        "files_deleted": len(files.get("deleted", [])),
        "files_changed": len(files.get("added", []))
        + len(modified)
        + len(files.get("deleted", [])),
        "diff_lines": sum(int(m.get("lines_added", 0)) + int(m.get("lines_removed", 0)) for m in modified),
        "binary_files": sum(1 for m in modified if m.get("binary")),
    }


def build_plandiff(
    *,
    run_meta: Dict[str, Any],
    files: Dict[str, List[dict]],
    network: Sequence[dict],
    commands: Sequence[dict],
    tools: Sequence[dict],
    limits: Sequence[str] = OBSERVATION_LIMITS,
) -> Dict[str, Any]:
    """Assemble the final plandiff document."""
    counts = summarize(files)
    duration = float(run_meta.get("duration_s") or 0.0)
    cost = {
        "wall_time_s": round(duration, 3),
        "files_changed": counts["files_changed"],
        "new_files": counts["files_added"],
        "diff_lines": counts["diff_lines"],
        "commands": len(commands),
        "network_calls": len(network_targets({"network": list(network)})),
        "tool_calls": len(tools),
        "tokens": run_meta.get("tokens"),
    }
    return {
        "schema": PLANDIFF_SCHEMA,
        "generated_by": {"name": "drygate", "version": __version__},
        "run": dict(run_meta),
        "files": files,
        "network": list(network),
        "commands": list(commands),
        "tools": list(tools),
        "cost": cost,
        "observations": {"limits": list(limits)},
    }


def new_run_id() -> str:
    """Short, sortable run identifier."""
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:6]


def load_plandiff(path: "Path | str") -> Dict[str, Any]:
    """Load and lightly validate a plandiff document."""
    path_obj = Path(path)
    try:
        raw = path_obj.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlandiffError(f"cannot read plandiff {path_obj}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlandiffError(f"{path_obj} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PlandiffError(f"{path_obj}: top level must be an object")
    schema = data.get("schema")
    if schema != PLANDIFF_SCHEMA:
        raise PlandiffError(
            f"{path_obj}: unsupported schema {schema!r}, expected {PLANDIFF_SCHEMA!r}"
        )
    for key, kind in (("files", dict), ("network", list), ("commands", list), ("tools", list)):
        if not isinstance(data.get(key), kind):
            raise PlandiffError(f"{path_obj}: field {key!r} must be a {kind.__name__}")
    files = data["files"]
    for bucket in ("added", "modified", "deleted"):
        if not isinstance(files.get(bucket), list):
            raise PlandiffError(f"{path_obj}: files.{bucket} must be a list")
    return data


def dump_plandiff(document: Dict[str, Any], path: "Path | str") -> Path:
    """Write *document* as pretty JSON and return the resolved path."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target
