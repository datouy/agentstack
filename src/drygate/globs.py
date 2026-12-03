"""Glob matching used by drygate policies and ignore files.

The matcher is deliberately small and dependency free.  Supported syntax:

``*``    any run of characters except ``/``
``**``   any run of characters including ``/`` (``**/`` also matches zero directories)
``?``    exactly one character except ``/``
``[abc]``/``[a-z]``/``[!abc]``  character classes
``/``    path separator; patterns are compared against forward-slash paths

Rules that keep behaviour predictable across Windows and POSIX:

* All input paths are normalised to forward slashes and made relative.
* A pattern that contains **no** ``/`` is matched against *every path segment*
  (gitignore style), so ``*.pyc`` matches ``a/b/c.pyc`` and ``node_modules``
  matches the directory ``a/node_modules``.
* A pattern that contains ``/`` is matched against the whole relative path.
* A trailing ``/`` means "directory tree", i.e. it is expanded to ``**``.
* Case folding defaults to the platform (case-insensitive on Windows, sensitive
  elsewhere) and can be forced through the ``casefold`` argument.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import Iterable, Sequence

__all__ = [
    "PLATFORM_CASEFOLD",
    "normalize_path",
    "compile_glob",
    "match_path",
    "match_any",
    "matches_segment",
]

#: Windows filesystems are case-insensitive, POSIX ones are not.
PLATFORM_CASEFOLD: bool = os.name == "nt"

_REGEX_CACHE: dict[tuple[str, bool], re.Pattern[str]] = {}


def normalize_path(path: "str | os.PathLike[str]") -> str:
    """Return *path* as a forward-slash relative-ish string.

    ``C:\\tmp\\a.py`` -> ``C:/tmp/a.py``; ``./a//b`` -> ``a/b``.
    """
    text = os.fspath(path) if not isinstance(path, str) else path
    text = str(text).replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if text.startswith("./"):
        text = text[2:]
    if len(text) > 1 and text.endswith("/") and not text.endswith(":/"):
        text = text.rstrip("/")
    return text


def _translate(pattern: str) -> str:
    """Translate a drygate glob into a regular expression body."""
    out: list[str] = []
    i = 0
    size = len(pattern)
    while i < size:
        char = pattern[i]
        if char == "*":
            if i + 1 < size and pattern[i + 1] == "*":
                j = i + 2
                if j < size and pattern[j] == "/":
                    out.append("(?:[^/]+/)*")
                    i = j + 1
                    continue
                out.append(".*")
                i = j
                continue
            out.append("[^/]*")
            i += 1
        elif char == "?":
            out.append("[^/]")
            i += 1
        elif char == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(char))
                i += 1
                continue
            body = pattern[i + 1 : end].replace("\\", "\\\\")
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body + "]")
            i = end + 1
        else:
            out.append(re.escape(char))
            i += 1
    return "".join(out)


def compile_glob(pattern: str, casefold: "bool | None" = None) -> re.Pattern[str]:
    """Compile *pattern* into a regular expression anchored at both ends."""
    fold = PLATFORM_CASEFOLD if casefold is None else bool(casefold)
    norm = normalize_path(pattern)
    if norm.endswith("/"):
        norm += "**"
    key = (norm.lower() if fold else norm, fold)
    cached = _REGEX_CACHE.get(key)
    if cached is not None:
        return cached
    body = _translate(key[0])
    compiled = re.compile(r"\A" + body + r"\Z", re.DOTALL)
    _REGEX_CACHE[key] = compiled
    return compiled


def matches_segment(segment: str, pattern: str, casefold: "bool | None" = None) -> bool:
    """True when a single path segment matches *pattern*."""
    return bool(compile_glob(pattern, casefold).match(normalize_path(segment)))


def match_path(
    path: "str | os.PathLike[str]",
    pattern: str,
    casefold: "bool | None" = None,
) -> bool:
    """True when *path* matches *pattern* using drygate glob semantics."""
    if not pattern or not str(pattern).strip():
        return False
    norm_pattern = normalize_path(pattern)
    norm_path = normalize_path(path)
    if not norm_pattern:
        return False
    fold = PLATFORM_CASEFOLD if casefold is None else bool(casefold)
    compiled = compile_glob(norm_pattern, fold)
    candidate = norm_path.lower() if fold else norm_path
    if "/" not in norm_pattern.rstrip("/"):
        if compiled.match(candidate):
            return True
        # Segment matching: `*.pem` must match `a/b/key.pem`.
        return any(compiled.match(part) for part in candidate.split("/") if part)
    return bool(compiled.match(candidate))


def match_any(
    path: "str | os.PathLike[str]",
    patterns: Sequence[str],
    casefold: "bool | None" = None,
) -> "str | None":
    """Return the first pattern from *patterns* that matches *path*."""
    for pattern in patterns or ():
        if match_path(path, pattern, casefold):
            return pattern
    return None


def iter_prefixes(path: str) -> Iterable[str]:
    """Yield ``a``, ``a/b``, ``a/b/c`` for ``a/b/c``."""
    parts = normalize_path(path).split("/")
    for index in range(1, len(parts) + 1):
        yield "/".join(parts[:index])
