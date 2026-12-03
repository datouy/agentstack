"""File snapshots: ``path -> (size, sha256, mtime)`` plus workspace copying.

A snapshot alone cannot produce a unified diff for *modified* files, because
the previous content is already gone (especially in ``--workdir in-place``).
:func:`take_snapshot` therefore takes a ``content_stash`` directory: text files
below ``content_max_bytes`` are content-addressed into it by sha256, which both
deduplicates and survives the run.  :func:`read_stashed` reads them back.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

from .ignore import IgnoreRules, load_ignore_rules

__all__ = [
    "FileState",
    "SnapshotError",
    "take_snapshot",
    "copy_workspace",
    "hash_file",
    "stash_blob",
    "read_stashed",
    "DEFAULT_MAX_HASH_BYTES",
    "DEFAULT_CONTENT_MAX_BYTES",
]

#: Files above this size get no sha256 (they are compared by size+mtime).
DEFAULT_MAX_HASH_BYTES = 8 * 1024 * 1024

#: Text files below this size are stashed so a unified diff is possible.
DEFAULT_CONTENT_MAX_BYTES = 512 * 1024

_CHUNK = 256 * 1024


class SnapshotError(Exception):
    """Raised when a snapshot cannot be produced."""


@dataclass(frozen=True)
class FileState:
    """One file as seen by the snapshot."""

    size: int
    sha256: Optional[str]
    mtime_ns: int
    mode: int = 0

    def to_json(self) -> dict:
        return {"size": self.size, "sha256": self.sha256, "mtime_ns": self.mtime_ns}

    def same_content(self, other: "FileState") -> bool:
        """Content comparison that survives missing hashes for huge files."""
        if self.sha256 is not None and other.sha256 is not None:
            return self.sha256 == other.sha256
        return self.size == other.size and self.mtime_ns == other.mtime_ns


def hash_file(path: Path, chunk_size: int = _CHUNK) -> tuple[str, int]:
    """Return ``(sha256_hex, size)`` for *path* using streamed reads."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def stash_blob(stash_dir: "Path | str", digest: str, data: bytes) -> Path:
    """Content-address *data* into *stash_dir*; return the blob path."""
    target = Path(stash_dir) / digest[:2] / f"{digest}.blob"
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)
    return target


def read_stashed(stash_dir: "Path | str", digest: "str | None") -> Optional[bytes]:
    """Read a stashed blob back; ``None`` when absent (never raises)."""
    if not digest:
        return None
    target = Path(stash_dir) / digest[:2] / f"{digest}.blob"
    try:
        return target.read_bytes()
    except OSError:
        return None


def take_snapshot(
    root: "Path | str",
    ignore: "IgnoreRules | None" = None,
    max_hash_bytes: int = DEFAULT_MAX_HASH_BYTES,
    content_stash: "Path | str | None" = None,
    content_max_bytes: int = DEFAULT_CONTENT_MAX_BYTES,
) -> Dict[str, FileState]:
    """Walk *root* and record every regular file.

    Symbolic links are skipped (neither followed nor recorded) so a snapshot can
    never escape the workspace through a link loop.
    """
    root_path = Path(root)
    if not root_path.exists():
        raise SnapshotError(f"workspace does not exist: {root_path}")
    if not root_path.is_dir():
        raise SnapshotError(f"workspace is not a directory: {root_path}")
    if ignore is None:
        ignore = load_ignore_rules(root_path)
    stash = Path(content_stash) if content_stash is not None else None

    states: Dict[str, FileState] = {}
    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        here = Path(dirpath)
        try:
            rel_dir = here.relative_to(root_path).as_posix()
        except ValueError:  # pragma: no cover - defensive
            continue
        rel_dir = "" if rel_dir == "." else rel_dir

        keep_dirs = []
        for name in sorted(dirnames):
            rel = name if not rel_dir else f"{rel_dir}/{name}"
            if ignore.is_ignored(rel, is_dir=True):
                continue
            keep_dirs.append(name)
        dirnames[:] = keep_dirs

        for name in sorted(filenames):
            rel = name if not rel_dir else f"{rel_dir}/{name}"
            if ignore.is_ignored(rel):
                continue
            full = here / name
            try:
                if full.is_symlink():
                    continue
                stat = full.stat()
            except OSError:
                continue
            if not os.path.isfile(full):
                continue
            digest: Optional[str] = None
            if stat.st_size <= min(max_hash_bytes, content_max_bytes) and stash is not None:
                try:
                    data = full.read_bytes()
                except OSError:
                    data = None
                if data is not None:
                    digest = hashlib.sha256(data).hexdigest()
                    if b"\x00" not in data[:8192] and len(data) <= content_max_bytes:
                        try:
                            stash_blob(stash, digest, data)
                        except OSError:  # pragma: no cover - disk full etc.
                            pass
            elif stat.st_size <= max_hash_bytes:
                try:
                    digest, _ = hash_file(full)
                except OSError:
                    digest = None
            states[rel] = FileState(
                size=stat.st_size,
                sha256=digest,
                mtime_ns=stat.st_mtime_ns,
                mode=stat.st_mode,
            )
    return states


def copy_workspace(
    src: "Path | str",
    dst: "Path | str",
    ignore: "IgnoreRules | None" = None,
) -> int:
    """Copy the files of *src* into *dst* honouring the ignore rules.

    Returns the number of copied files.  Directory structure is created on
    demand; empty directories are skipped.
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.is_dir():
        raise SnapshotError(f"source is not a directory: {src_path}")
    if ignore is None:
        ignore = load_ignore_rules(src_path)
    dst_path.mkdir(parents=True, exist_ok=True)

    copied = 0
    for dirpath, dirnames, filenames in os.walk(src_path, followlinks=False):
        here = Path(dirpath)
        try:
            rel_dir = here.relative_to(src_path).as_posix()
        except ValueError:  # pragma: no cover - defensive
            continue
        rel_dir = "" if rel_dir == "." else rel_dir

        keep_dirs = []
        for name in sorted(dirnames):
            rel = name if not rel_dir else f"{rel_dir}/{name}"
            if ignore.is_ignored(rel, is_dir=True):
                continue
            keep_dirs.append(name)
        dirnames[:] = keep_dirs

        for name in sorted(filenames):
            rel = name if not rel_dir else f"{rel_dir}/{name}"
            if ignore.is_ignored(rel):
                continue
            source = here / name
            if source.is_symlink() or not source.is_file():
                continue
            target = dst_path / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            except OSError as exc:
                raise SnapshotError(f"cannot copy {source} -> {target}: {exc}") from exc
            copied += 1
    return copied
