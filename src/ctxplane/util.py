"""Shared primitives: file walking, deterministic token estimation, hashing,
glob matching and tolerant JSON/IO helpers.

Everything here is standard library only and platform agnostic (Windows paths
are normalised to POSIX style so manifest IDs and globs stay portable).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Sequence, Tuple

#: Directories never scanned.  Note that *hidden* directories such as
#: ``.cursor``, ``.github`` and ``.ctx`` are intentionally kept.
SKIP_DIRS = frozenset(
    {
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
    }
)

#: File extensions treated as "code" by :mod:`ctxplane.measure`.
CODE_EXTS = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".sh",
        ".bash",
        ".ps1",
        ".sql",
        ".lua",
        ".scala",
        ".ex",
        ".exs",
    }
)

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
#: Punctuation / symbol characters (CJK punctuation included).
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)


# --------------------------------------------------------------------------- #
# token estimation
# --------------------------------------------------------------------------- #
def estimate_tokens(text: str) -> int:
    """Return a deterministic *estimate* of the BPE token count of ``text``.

    The model is deliberately boring so that results are reproducible across
    machines and across CI runs::

        tokens = ceil(ascii_words * 1.3 + cjk_chars * 1.0 + punct * 0.3)

    * ``ascii_words`` counts ``[A-Za-z0-9_]+`` runs.  English prose averages
      ~1.3 tokens per word for cl100k/o200k style vocabularies.
    * ``cjk_chars`` counts Han characters, which are roughly 1 token each for
      modern tokenizers (sometimes 1.5 for rare ones).
    * ``punct`` adds 0.3 per punctuation/symbol character because markdown
      structure (``-``, ``#``, ``|``, ``*``) costs real tokens.

    This is an **estimate, not a tokenizer**.  See ``README.md`` for the
    calibration note and for how to compare against a provider tokenizer.
    """
    if not text:
        return 0
    words = len(_ASCII_WORD_RE.findall(text))
    cjk = len(_CJK_RE.findall(text))
    punct = len(_PUNCT_RE.findall(text))
    return int(math.ceil(words * 1.3 + cjk * 1.0 + punct * 0.3))


def clamp_int(value: Any, default: int) -> int:
    """Best-effort int conversion used by transcript parsing."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            return default
    return default


# --------------------------------------------------------------------------- #
# files & paths
# --------------------------------------------------------------------------- #
def iter_files(root: Path, max_files: int = 20000) -> Iterator[Path]:
    """Yield every file under ``root`` skipping :data:`SKIP_DIRS`.

    Ordering is deterministic (sorted per directory) so manifests are stable on
    different machines and filesystems.
    """
    root = Path(root)
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            yield Path(dirpath) / name
            seen += 1
            if seen >= max_files:
                return


def to_posix_rel(root: Path, path: Path) -> str:
    """Return ``path`` relative to ``root`` using forward slashes."""
    try:
        rel = Path(path).resolve().relative_to(Path(root).resolve())
    except (ValueError, OSError):
        rel = Path(path)
    return rel.as_posix()


def is_code_file(path: Path) -> bool:
    """True when the suffix looks like source code."""
    return path.suffix.lower() in CODE_EXTS


def read_text(path: Path) -> str:
    """Read a text file tolerantly (UTF-8 with/without BOM, then cp1252).

    ``utf-8-sig`` comes first on purpose: it decodes plain UTF-8 as well as
    UTF-8 with a BOM, and Windows editors still write BOMs by default.
    """
    data = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def sha12(text: str) -> str:
    """First 12 hex chars of the sha256 of ``text`` (UTF-8 encoded)."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def now_iso() -> str:
    """UTC timestamp with second precision, e.g. ``2026-05-01T09:12:31Z``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# JSON helpers
# --------------------------------------------------------------------------- #
def load_json(path: Path, default: Any = None) -> Any:
    """Load JSON, returning ``default`` when the file is missing or invalid."""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def dump_json(path: Path, data: Any, indent: int = 2) -> None:
    """Write pretty, newline-terminated, UTF-8 JSON (stable key order)."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, indent=indent, ensure_ascii=False, sort_keys=False)
        handle.write("\n")


# --------------------------------------------------------------------------- #
# globs
# --------------------------------------------------------------------------- #
_GLOB_CACHE: Dict[str, "re.Pattern[str]"] = {}


def glob_to_regex(pattern: str) -> "re.Pattern[str]":
    """Translate a POSIX-style glob to a compiled regex.

    Supported: ``*`` (no path separator), ``**`` (any path), ``**/`` (any
    directory prefix, including none), ``?`` (one non-separator char).
    """
    cached = _GLOB_CACHE.get(pattern)
    if cached is not None:
        return cached
    out: List[str] = []
    i = 0
    size = len(pattern)
    while i < size:
        char = pattern[i]
        if char == "*":
            if pattern[i : i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i : i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if char == "?":
            out.append("[^/]")
            i += 1
            continue
        out.append(re.escape(char))
        i += 1
    compiled = re.compile("^" + "".join(out) + "$")
    _GLOB_CACHE[pattern] = compiled
    return compiled


def normalize_globs(value: Any) -> List[str]:
    """Normalise a front-matter ``globs`` value into a list of glob strings.

    Accepts a list, a comma-separated string, a single string, or ``None``.
    Returns ``["**/*"]`` (match everything) when nothing useful is present.
    """
    items: List[str] = []
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        for element in value:
            if isinstance(element, str):
                items.extend(part.strip() for part in element.split(","))
    cleaned = [
        strip_dot_slash(item) or "**/*"
        for item in items
        if item and item.strip()
    ]
    # "**" alone means everything, but strip a leading "./"
    cleaned = ["**/*" if item in ("**", ".", "./") else item for item in cleaned]
    return cleaned or ["**/*"]


def path_matches_globs(path: str, globs: Sequence[str]) -> bool:
    """True when the POSIX relative ``path`` matches any glob in ``globs``."""
    normalized = strip_dot_slash(path)
    for pattern in globs:
        if glob_to_regex(pattern).match(normalized):
            return True
    return False


def _glob_root(pattern: str) -> str:
    """Literal directory prefix of a glob (``src/**`` -> ``src``)."""
    cut = len(pattern)
    for token in ("*", "?", "[", "{"):
        index = pattern.find(token)
        if index != -1:
            cut = min(cut, index)
    prefix = pattern[:cut]
    if "/" in prefix:
        prefix = prefix.rsplit("/", 1)[0]
    else:
        prefix = ""
    return prefix.strip("/")


def globs_overlap(left: str, right: str) -> bool:
    """Heuristic scope-overlap test between two globs.

    Two globs overlap when one is a prefix of the other's literal directory
    part, when they are literally equal, or when either is ``**/*``.  The test
    is intentionally conservative in the *reporting* direction only: it never
    invents an overlap for unrelated directories (``src/**`` vs ``docs/**``).
    """
    if left == right:
        return True
    if left in ("**/*", "**") or right in ("**/*", "**"):
        return True
    left_root = _glob_root(left)
    right_root = _glob_root(right)
    if not left_root or not right_root:
        return True
    if left_root == right_root:
        return True
    return left_root.startswith(right_root + "/") or right_root.startswith(left_root + "/")


def scopes_overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    """True when any glob of ``left`` overlaps any glob of ``right``."""
    return any(globs_overlap(a, b) for a in left for b in right)


def collect_repo_files(root: Path, max_files: int = 20000) -> List[str]:
    """Relative POSIX paths of every scannable file under ``root``."""
    return [to_posix_rel(root, path) for path in iter_files(root, max_files=max_files)]


def unique(seq: Iterable[str]) -> List[str]:
    """Order preserving de-duplication."""
    seen = set()
    out: List[str] = []
    for item in seq:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def truncate(text: str, width: int = 120) -> str:
    """Single-line, length-bounded rendering helper for tables."""
    flat = " ".join(text.split())
    if len(flat) <= width:
        return flat
    return flat[: max(0, width - 3)].rstrip() + "..."


def strip_dot_slash(text: str) -> str:
    """Normalise separators and drop leading ``./`` segments.

    Unlike ``str.lstrip("./")`` this never eats a leading dot directory, so
    ``.cursor/rules/style.mdc`` survives intact.
    """
    out = text.replace("\\", "/")
    while out.startswith("./"):
        out = out[2:]
    return out


def percent(part: float, whole: float) -> float:
    """Percentage with safe division, rounded to one decimal."""
    if not whole:
        return 0.0
    return round(100.0 * part / whole, 1)


def word_tokens(text: str) -> List[str]:
    """Lowercase alphanumeric words, used for shingles and Jaccard."""
    return [token.lower() for token in _ASCII_WORD_RE.findall(text)] + _CJK_RE.findall(text)


def jaccard(left: Iterable[str], right: Iterable[str]) -> float:
    """Jaccard similarity of two token collections."""
    set_left = set(left)
    set_right = set(right)
    if not set_left and not set_right:
        return 1.0
    if not set_left or not set_right:
        return 0.0
    return len(set_left & set_right) / len(set_left | set_right)


def shingles(tokens: Sequence[str], size: int = 5) -> List[str]:
    """Contiguous ``size``-gram shingles joined by a space."""
    if len(tokens) < size:
        return [" ".join(tokens)] if tokens else []
    return [" ".join(tokens[i : i + size]) for i in range(len(tokens) - size + 1)]


def paragraphs(text: str) -> List[Tuple[int, str]]:
    """Split markdown text into ``(start_line, paragraph_text)`` tuples.

    Fenced code blocks are kept as their own paragraph so that token
    attribution does not silently drop them.
    """
    lines = text.splitlines()
    out: List[Tuple[int, str]] = []
    buffer: List[str] = []
    start = 0
    in_fence = False
    for index, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            if not buffer:
                start = index
            buffer.append(line)
            if not in_fence:
                out.append((start, "\n".join(buffer)))
                buffer = []
                start = 0
            continue
        if in_fence:
            buffer.append(line)
            continue
        if not stripped:
            if buffer:
                out.append((start, "\n".join(buffer)))
                buffer = []
                start = 0
            continue
        if not buffer:
            start = index
        buffer.append(line)
    if buffer:
        out.append((start or 1, "\n".join(buffer)))
    return out


def ensure_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and return it."""
    Path(path).mkdir(parents=True, exist_ok=True)
    return Path(path)


BULLET_LINE_RE = re.compile(r"^\s{0,6}(?:[-*+]|\d+[.)])\s+")


def split_units(text: str, first_line: int = 1) -> List[Tuple[int, str]]:
    """Split markdown into *units*: paragraphs, with bullets split per line.

    A bullet list is a list of independent instructions, so each bullet is its
    own unit.  That makes duplicate detection ("same instruction in two files")
    and the ``explain`` preview line up with how a human reads a rule file.
    """
    out: List[Tuple[int, str]] = []
    for start, block in paragraphs(text):
        buffer: List[str] = []
        buffer_start = 0
        base = start + first_line - 1
        for offset, line in enumerate(block.splitlines()):
            absolute = base + offset
            if BULLET_LINE_RE.match(line):
                if buffer:
                    out.append((buffer_start, "\n".join(buffer)))
                buffer = [line]
                buffer_start = absolute
                continue
            if not buffer:
                buffer_start = absolute
            buffer.append(line)
        if buffer:
            out.append((buffer_start, "\n".join(buffer)))
    return out
