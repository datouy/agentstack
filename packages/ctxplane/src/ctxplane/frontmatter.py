"""A deliberately tiny YAML *subset* parser for rule front-matter.

No third-party YAML library is used.  The supported grammar covers what real
rule files actually put in front-matter::

    ---
    description: Review pull requests
    globs: ["src/**/*.py", "tests/**"]
    paths:
      - src/
      - tests/
    priority: 80
    enabled: true
    ---

Supported constructs
--------------------
* ``key: value`` scalars (bare, single quoted, double quoted)
* ``key: [a, b, "c"]`` inline flow sequences
* ``key:`` followed by ``- item`` block sequences (one indentation level only)
* one level of nested mapping (``meta:\\n  owner: me``)
* ``#`` comments, ``true``/``false``/``null``/``~`` literals, integers/floats

Anything that cannot be parsed is reported through :class:`FrontMatterError`
and the caller decides whether to degrade or fail.  Unsupported constructs are
preserved as raw strings instead of raising, because a broken rule file should
produce a *finding*, never a crash.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

FENCES = ("---", "+++")


class FrontMatterError(ValueError):
    """Raised for structurally broken front-matter (e.g. unterminated fence)."""


@dataclass
class FrontMatter:
    """Parsed front-matter plus the body that follows it."""

    data: Dict[str, Any] = field(default_factory=dict)
    body: str = ""
    #: 1-based line number of the first body line (for finding line numbers).
    body_line: int = 1
    #: True when a front-matter fence was present and parsed.
    present: bool = False
    raw: str = ""

    def get_list(self, *keys: str) -> List[str]:
        """First non-empty list-valued key among ``keys``."""
        for key in keys:
            value = self.data.get(key)
            if isinstance(value, list):
                items = [str(item) for item in value if str(item).strip()]
                if items:
                    return items
            elif isinstance(value, str) and value.strip():
                return [part.strip() for part in value.split(",") if part.strip()]
        return []


_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?\d+\.\d+$")


def _strip_comment(value: str) -> str:
    """Remove a trailing ``#`` comment that is not inside quotes."""
    out = []
    quote = ""
    for index, char in enumerate(value):
        if quote:
            out.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            out.append(char)
            continue
        if char == "#" and (index == 0 or value[index - 1].isspace()):
            break
        out.append(char)
    return "".join(out).strip()


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if value[0] == '"':
            return inner.replace('\\"', '"').replace("\\n", "\n")
        return inner.replace("''", "'")
    return value


def _scalar(value: str) -> Any:
    text = _unquote(value.strip())
    lowered = text.lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if lowered in ("null", "none", "~", ""):
        return None
    if _INT_RE.match(text):
        try:
            return int(text)
        except ValueError:  # pragma: no cover - defensive
            return text
    if _FLOAT_RE.match(text):
        try:
            return float(text)
        except ValueError:  # pragma: no cover - defensive
            return text
    return text


def _parse_flow_sequence(value: str) -> List[Any]:
    """Parse ``[a, "b", 1]`` without a YAML library."""
    inner = value.strip()[1:-1].strip()
    if not inner:
        return []
    items: List[Any] = []
    buffer: List[str] = []
    quote = ""
    for char in inner:
        if quote:
            buffer.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            buffer.append(char)
            continue
        if char == ",":
            items.append(_scalar("".join(buffer)))
            buffer = []
            continue
        buffer.append(char)
    if buffer:
        items.append(_scalar("".join(buffer)))
    return items


def parse_yaml_subset(text: str) -> Dict[str, Any]:
    """Parse the YAML subset described in the module docstring.

    :raises FrontMatterError: only for indentation that goes deeper than one
        level, which almost always means the author expected real YAML nesting.
    """
    data: Dict[str, Any] = {}
    lines = text.splitlines()
    current_key: str | None = None
    current_indent = 0
    nested: Dict[str, Any] = {}

    for raw_line in lines:
        if not raw_line.strip():
            continue
        stripped = _strip_comment(raw_line)
        if not stripped:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        tab_indent = len(raw_line) - len(raw_line.lstrip("\t"))
        if tab_indent:
            indent = max(indent, tab_indent * 2)

        if indent > 2:
            raise FrontMatterError(
                "front-matter nesting deeper than one level is not supported: "
                f"{raw_line.strip()!r}"
            )

        if stripped.startswith("- "):
            item = _scalar(stripped[2:])
            if current_key is None:
                raise FrontMatterError("list item without a parent key")
            if indent >= 2 and current_key in data and isinstance(data[current_key], dict):
                # nested mapping inside list item -> degrade to string
                data[current_key] = [str(item)]
            else:
                value = data.get(current_key)
                if not isinstance(value, list):
                    value = []
                    data[current_key] = value
                value.append(item)
            continue

        if ":" not in stripped:
            continue

        key, _, rest = stripped.partition(":")
        key = key.strip()
        rest = rest.strip()

        if indent >= 2:
            nested[key] = _parse_value(rest)
            parent = data.get(current_key) if current_key else None
            if not isinstance(parent, dict):
                parent = {}
                if current_key:
                    data[current_key] = parent
            parent[key] = nested[key]
            continue

        current_key = key
        current_indent = indent
        if rest == "":
            data[key] = []  # may become a dict if nested keys follow
        else:
            data[key] = _parse_value(rest)

    # empty "" placeholders that never got a value become None
    for key, value in list(data.items()):
        if value == []:
            data[key] = []
    _ = current_indent
    return data


def _parse_value(rest: str) -> Any:
    if rest.startswith("[") and rest.endswith("]"):
        return _parse_flow_sequence(rest)
    if rest.startswith("{") and rest.endswith("}"):
        # inline mapping -> keep raw text; callers treat it as a string
        return rest
    return _scalar(rest)


def split_front_matter(text: str) -> Tuple[Dict[str, Any], str, int, bool, str]:
    """Split ``text`` into front-matter data, body, body start line.

    Returns ``(data, body, body_line, present, raw_front_matter)``.

    :raises FrontMatterError: when an opening fence is never closed.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() not in FENCES:
        return {}, text, 1, False, ""
    fence = lines[0].strip()
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() == fence:
            end = index
            break
    if end is None:
        raise FrontMatterError(f"front-matter fence {fence!r} is never closed")
    raw = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :])
    data = parse_yaml_subset(raw)
    return data, body, end + 2, True, raw


def read_front_matter(text: str) -> FrontMatter:
    """Convenience wrapper returning a :class:`FrontMatter` (never raises)."""
    try:
        data, body, body_line, present, raw = split_front_matter(text)
    except FrontMatterError:
        return FrontMatter(data={}, body=text, body_line=1, present=False, raw="")
    return FrontMatter(
        data=data, body=body, body_line=body_line, present=present, raw=raw
    )
