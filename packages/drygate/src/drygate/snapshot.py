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
import sys
from concurrent.futures import ThreadPoolExecutor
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
            except OSError as exc:
                raise SnapshotError(f"cannot stat {full}: {exc}") from exc
            if not os.path.isfile(full):
                continue
            digest: Optional[str] = None
            if stat.st_size <= min(max_hash_bytes, content_max_bytes) and stash is not None:
                try:
                    data = full.read_bytes()
                except OSError as exc:
                    raise SnapshotError(f"cannot read {full}: {exc}") from exc
                digest = hashlib.sha256(data).hexdigest()
                if b"\x00" not in data[:8192] and len(data) <= content_max_bytes:
                    try:
                        stash_blob(stash, digest, data)
                    except OSError:  # pragma: no cover - disk full etc.
                        pass
            elif stat.st_size <= max_hash_bytes:
                try:
                    digest, _ = hash_file(full)
                except OSError as exc:
                    raise SnapshotError(f"cannot hash {full}: {exc}") from exc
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
    *,
    copy_mode: str = "auto",
    stats: Optional[Dict[str, int]] = None,
    workers: Optional[int] = None,
) -> int:
    """Copy the files of *src* into *dst* honouring the ignore rules.

    Returns the number of copied files.  Directory structure is created on
    demand; empty directories are skipped.  ``copy_mode`` can be ``auto``
    (reflink when the filesystem supports it), ``reflink`` (fail instead of
    falling back), or ``copy`` (always use the portable path).
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if not src_path.is_dir():
        raise SnapshotError(f"source is not a directory: {src_path}")
    if copy_mode not in {"auto", "reflink", "copy"}:
        raise SnapshotError(f"unknown copy mode: {copy_mode!r}")
    if ignore is None:
        ignore = load_ignore_rules(src_path)
    dst_path.mkdir(parents=True, exist_ok=True)

    pairs: list[tuple[Path, Path]] = []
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
            pairs.append((source, target))

    def copy_one(pair: tuple[Path, Path]) -> int:
        source, target = pair
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if copy_mode != "copy" and _reflink_file(source, target):
                return 1
            if copy_mode == "reflink":
                raise SnapshotError(
                    f"filesystem does not support reflink for {source} -> {target}"
                )
            shutil.copy2(source, target)
            return 0
        except OSError as exc:
            raise SnapshotError(f"cannot copy {source} -> {target}: {exc}") from exc

    worker_count = max(1, min(workers or min(8, os.cpu_count() or 1), max(1, len(pairs))))
    if len(pairs) < 128 or worker_count == 1:
        reflinked = sum(copy_one(pair) for pair in pairs)
    else:
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="drygate-copy") as pool:
            reflinked = sum(pool.map(copy_one, pairs))
    copied = len(pairs)
    if stats is not None:
        stats.update({
            "files": copied,
            "reflinked": reflinked,
            "copied": copied - reflinked,
            "workers": worker_count,
        })
    return copied


def _reflink_file(source: Path, target: Path) -> bool:
    """Clone one file when the platform supports copy-on-write.

    Linux uses FICLONE and macOS uses clonefile.  A missing ioctl, an
    unsupported filesystem, or two different filesystems returns False so the
    caller can use the portable copy path.
    """
    if sys.platform.startswith("linux"):
        src_fd = None
        dst_fd = None
        try:
            import fcntl

            src_fd = os.open(source, os.O_RDONLY)
            dst_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            fcntl.ioctl(dst_fd, 0x40049409, src_fd)  # Linux FICLONE
        except (ImportError, OSError):
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass
            return False
        else:
            shutil.copystat(source, target, follow_symlinks=False)
            return True
        finally:
            for descriptor in (dst_fd, src_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
    elif sys.platform == "darwin":
        try:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            clonefile = libc.clonefile
            clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
            clonefile.restype = ctypes.c_int
            if clonefile(os.fsencode(source), os.fsencode(target), 0) == 0:
                return True
        except (AttributeError, OSError):
            pass
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
    return False
