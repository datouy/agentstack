"""Directive extraction and normalisation.

A *directive* is one actionable sentence of a rule file.  We normalise it to::

    (target, polarity, strength)

``target``
    A small controlled vocabulary of things rules talk about
    (``indentation``, ``tests``, ``types``, ``comments``, ``formatting``,
    ``dependencies``, ``commits``, ``error_handling``, ``logging``,
    ``language``, ``scope_of_change``).  Each target declares two phrase sets:
    a *canonical positive* direction and the *opposite* direction.  For
    ``indentation`` the positive direction is "tabs" and the opposite is
    "spaces", for ``language`` it is Chinese vs English, for ``tests`` it is
    "write tests" vs "skip tests", and so on.

``polarity``
    ``+1`` means "do the canonical positive thing", ``-1`` means "do the
    opposite".  Negation words (``never``, ``do not``, ``不要``, ``禁止``...)
    flip the orientation that was matched, *after* removing the matched phrase
    so that phrases which already contain a negation (``no tests``) are not
    flipped twice.

``strength``
    ``hard`` for ``must``/``always``/``never``/``严禁``/``必须``; ``soft`` for
    ``prefer``/``should``/``尽量``/``建议``.  Two directives conflict when the
    target matches, the polarity is opposite and the scopes overlap.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# target vocabulary
# --------------------------------------------------------------------------- #
#: ``target -> (positive phrases, opposite phrases)``.  Regex fragments are
#: matched case-insensitively; keep them free of negation words.
TARGET_PATTERNS: Dict[str, Tuple[str, str]] = {
    "indentation": (
        r"\btabs?\b|\btabbed\b",
        r"\bspaces?\b|\b[24][- ]?(?:space|spaces)\b|\bspace indent",
    ),
    "tests": (
        r"\bwrite (?:unit |integration )?tests?\b|\badd (?:unit |integration )?tests?\b"
        r"|\bunit tests?\b|\btest coverage\b|\btest suite\b|\brun (?:the )?tests?\b"
        r"|测试|单测|单元测试",
        r"\bskip (?:the )?tests?\b|\btests? (?:are|is) optional\b|\bno test coverage\b"
        r"|不用测试|跳过测试",
    ),
    "types": (
        r"\btype (?:hints?|annotations?)\b|\btyped\b|\btyping\b|类型注解|类型提示",
        r"\buntyped\b|\bno type hints?\b|不写类型",
    ),
    "comments": (
        r"\bcomments?\b|\bdocstrings?\b|注释|文档字符串",
        r"\bcomment[- ]free\b|不要注释",
    ),
    "formatting": (
        r"\bformat(?:ting)?\b|\bformatter\b|\bprettier\b|\bblack\b|\bruff\b|\bgofmt\b"
        r"|\bclang-format\b|格式化",
        r"\bhand[- ]format\b|手动排版",
    ),
    "dependencies": (
        r"\bdependenc(?:y|ies)\b|\bthird[- ]party (?:packages?|libraries|libs)\b"
        r"|\bnew (?:package|library)\b|依赖|第三方库|外部库",
        r"\bvendored?\b|\bcopy the (?:code|source)\b|复制源码",
    ),
    "commits": (
        r"\bcommit(?:s|ted|ting)?\b|\bgit commit\b|\bpush\b|自动提交|提交",
        r"\ballow dirty (?:tree|worktree)\b|不提交",
    ),
    "error_handling": (
        r"\berror handling\b|\bhandle errors?\b|\btry/except\b|\btry-except\b"
        r"|\bexceptions?\b|\braise\b|错误处理|异常处理|抛出异常",
        r"\bignore (?:all )?errors?\b|\bbare except\b|忽略错误",
    ),
    "logging": (
        r"\blogging\b|\blogger\b|\badd logs?\b|\blog (?:every|each|all)\b|日志",
        r"\bprint debugging\b|\bsilently\b|静默",
    ),
    "language": (
        r"\bchinese\b|中文|普通话|汉语",
        r"\benglish\b|英文|英语",
    ),
    "scope_of_change": (
        r"\bonly (?:change|touch|modify) (?:the )?necessary\b"
        r"|\bminimal (?:diff|change|patch)\b|\bsmallest (?:possible )?change\b"
        r"|\bonly necessary files?\b|\bkeep the diff (?:small|minimal)\b"
        r"|只改必要|最小(?:改动|变更)|不要动无关文件",
        r"\brefactor\b|\bbroad(?:ly)?\b|\blarge refactor\b|\bfeel free to (?:rewrite|restructure)\b"
        r"|大改|大规模重构|重构",
    ),
}

_TARGET_REGEX: Dict[str, Tuple[re.Pattern[str], re.Pattern[str]]] = {
    target: (re.compile(pos, re.IGNORECASE), re.compile(neg, re.IGNORECASE))
    for target, (pos, neg) in TARGET_PATTERNS.items()
}

#: Human readable "what does polarity +1 mean for this target".
TARGET_POSITIVE_LABEL: Dict[str, str] = {
    "indentation": "tabs",
    "tests": "write tests",
    "types": "use type annotations",
    "comments": "write comments",
    "formatting": "run a formatter",
    "dependencies": "allow new dependencies",
    "commits": "commit automatically",
    "error_handling": "handle errors explicitly",
    "logging": "add logging",
    "language": "reply in Chinese",
    "scope_of_change": "keep the change minimal",
}

#: What polarity ``-1`` means for each target (used in human messages).
TARGET_OPPOSITE_LABEL: Dict[str, str] = {
    "indentation": "spaces",
    "tests": "skip tests",
    "types": "no type annotations",
    "comments": "no comments",
    "formatting": "no formatter",
    "dependencies": "no new dependencies",
    "commits": "do not commit",
    "error_handling": "ignore errors",
    "logging": "no logging",
    "language": "reply in English",
    "scope_of_change": "broad refactor",
}

NEGATIONS = (
    r"\bnever\b",
    r"\bnot\b",
    r"\bdon'?t\b",
    r"\bdoesn'?t\b",
    r"\bmustn'?t\b",
    r"\bshouldn'?t\b",
    r"\bwon'?t\b",
    r"\bavoid\b",
    r"\bwithout\b",
    r"\bomit\b",
    r"\bdisable\b",
    r"\bforbid(?:den)?\b",
    r"\bprohibit(?:ed)?\b",
    r"\bno longer\b",
    r"不要",
    r"禁止",
    r"严禁",
    r"不得",
    r"不必",
    r"无需",
    r"避免",
    r"不准",
    r"切勿",
    r"别用",
)
_NEGATION_RE = re.compile("|".join(NEGATIONS), re.IGNORECASE)

HARD_MODALS = (
    r"\bmust\b",
    r"\balways\b",
    r"\bnever\b",
    r"\brequired\b",
    r"\bmandatory\b",
    r"\bonly\b",
    r"必须",
    r"一律",
    r"严禁",
    r"禁止",
    r"不得",
    r"只能",
    r"务必",
)
_SOFT_MODALS = (
    r"\bprefer\b",
    r"\bshould\b",
    r"\btry to\b",
    r"\bconsider\b",
    r"\bif possible\b",
    r"建议",
    r"尽量",
    r"最好",
    r"优先",
)
_HARD_RE = re.compile("|".join(HARD_MODALS), re.IGNORECASE)
_SOFT_RE = re.compile("|".join(_SOFT_MODALS), re.IGNORECASE)

#: Matches at least one target phrase, used for a cheap pre-filter.
_ANY_TARGET_RE = re.compile(
    "|".join(f"(?:{pos})|(?:{neg})" for pos, neg in TARGET_PATTERNS.values()),
    re.IGNORECASE,
)

#: Clause separators used to split a markdown line into directive candidates.
#: Commas are separators only for ASCII commas followed by a space so that
#: ``do not ask, just do`` still splits but ``1,000`` does not.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.;。；!?！？])\s+|,\s+|\s+but\s+|\s+however\s+")

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_BULLET_RE = re.compile(r"^\s{0,4}(?:[-*+]|\d+[.)])\s+")
_FENCE_RE = re.compile(r"^\s*```")


@dataclass(frozen=True)
class Directive:
    """One normalised directive extracted from a rule file."""

    text: str
    target: str
    polarity: int
    strength: str
    line: int
    path: str = ""

    @property
    def key(self) -> Tuple[str, int]:
        """Grouping key for conflict detection."""
        return (self.target, self.polarity)

    def label(self) -> str:
        """Readable rendering, e.g. ``tests=-1 (skip tests)``."""
        label = (
            TARGET_POSITIVE_LABEL.get(self.target, self.target)
            if self.polarity > 0
            else TARGET_OPPOSITE_LABEL.get(self.target, f"not {self.target}")
        )
        return f"{self.target}={self.polarity:+d} ({label})"

    def as_dict(self) -> Dict[str, object]:
        """Manifest-friendly representation."""
        return {
            "text": self.text,
            "target": self.target,
            "polarity": self.polarity,
            "strength": self.strength,
            "line": self.line,
        }


def normalise_text(text: str) -> str:
    """Normalise directive text for duplicate detection."""
    lowered = text.lower()
    lowered = re.sub(r"[`*_>#|]", " ", lowered)
    lowered = re.sub(r"[^\w\u4e00-\u9fff]+", " ", lowered)
    return " ".join(lowered.split())


def _strength_of(sentence: str) -> str:
    if _HARD_RE.search(sentence):
        return "hard"
    if _SOFT_RE.search(sentence):
        return "soft"
    return "soft"


def _clean(sentence: str) -> str:
    text = _BULLET_RE.sub("", sentence)
    text = text.replace("**", "").replace("__", "")
    return text.strip(" -\t")


def analyse_sentence(sentence: str) -> Optional[Tuple[str, int, str]]:
    """Return ``(target, polarity, strength)`` for one sentence, else ``None``.

    When a sentence mentions several targets (``use tabs, never spaces``) the
    first matching target in :data:`TARGET_PATTERNS` order wins.  Callers that
    need every target should split the sentence first.
    """
    cleaned = _clean(sentence)
    if len(cleaned) < 4:
        return None
    for target, (pos_re, neg_re) in _TARGET_REGEX.items():
        match = neg_re.search(cleaned)
        orientation = -1
        if match is None:
            match = pos_re.search(cleaned)
            orientation = 1
        if match is None:
            continue
        residual = cleaned[: match.start()] + " " + cleaned[match.end() :]
        negated = bool(_NEGATION_RE.search(residual))
        polarity = orientation * (-1 if negated else 1)
        return target, polarity, _strength_of(cleaned)
    return None


def iter_sentences(
    body: str, first_line: int = 1
) -> Iterable[Tuple[int, str, bool]]:
    """Yield ``(line_number, sentence, is_directive_line)`` candidates.

    Headings and fenced code blocks are skipped: headings are structure, code
    blocks are examples, and neither should be linted as a directive.

    A line only counts as a directive line when it is a bullet **or** it
    carries a modal verb.  Narrative prose ("the editor configuration follows
    it") therefore never becomes a "directive", which removes most of the
    false positives in ADRs and long README paragraphs.
    """
    in_fence = False
    for offset, raw in enumerate(body.splitlines()):
        line_no = first_line + offset
        if _FENCE_RE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = raw.strip()
        if not line or _HEADING_RE.match(line):
            continue
        if not _ANY_TARGET_RE.search(line):
            continue
        directive_line = bool(_BULLET_RE.match(raw)) or bool(
            _HARD_RE.search(line) or _SOFT_RE.search(line)
        )
        for part in _SENTENCE_SPLIT_RE.split(line):
            part = part.strip()
            if part:
                yield line_no, part, directive_line


def _strip_code_spans(text: str) -> str:
    """Remove inline code spans before semantic analysis.

    Rule files mention paths and file names in backticks, e.g.
    ```docs/adr/0001-use-tabs.md```.  Without this, the file name itself would
    read as "use tabs" and invent a conflict.
    """
    without_spans = re.sub(r"`[^`\n]*`", " ", text)
    return re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", without_spans)


def extract_directives(
    body: str, path: str = "", first_line: int = 1
) -> List[Directive]:
    """Extract every directive from a rule document body."""
    out: List[Directive] = []
    seen: set[Tuple[str, str, int]] = set()
    for line_no, sentence, is_directive_line in iter_sentences(body, first_line=first_line):
        if not is_directive_line:
            continue
        analysed = analyse_sentence(_strip_code_spans(sentence))
        if analysed is None:
            continue
        target, polarity, strength = analysed
        text = _clean(sentence)
        marker = (target, normalise_text(text), polarity)
        if marker in seen:
            continue
        seen.add(marker)
        out.append(
            Directive(
                text=text,
                target=target,
                polarity=polarity,
                strength=strength,
                line=line_no,
                path=path,
            )
        )
    return out


def find_conflicts(
    directives: Sequence[Directive], scope_of: Dict[str, Sequence[str]]
) -> List[Tuple[Directive, Directive]]:
    """Return directive pairs that are mutually exclusive.

    ``scope_of`` maps ``path -> glob list`` so the caller keeps scope handling
    in one place.  Two directives conflict when they share a target, have
    opposite polarity and their scopes overlap **and** they come from
    different source files or different lines of the same file.
    """
    from .util import scopes_overlap  # local import keeps module import cheap

    pairs: List[Tuple[Directive, Directive]] = []
    by_target: Dict[str, List[Directive]] = {}
    for directive in directives:
        by_target.setdefault(directive.target, []).append(directive)

    for group in by_target.values():
        for index, left in enumerate(group):
            for right in group[index + 1 :]:
                if left.polarity == right.polarity:
                    continue
                if left.path == right.path and left.line == right.line:
                    continue
                left_scope = scope_of.get(left.path, ["**/*"])
                right_scope = scope_of.get(right.path, ["**/*"])
                if not scopes_overlap(left_scope, right_scope):
                    continue
                pairs.append((left, right))
    return pairs


def all_targets() -> List[str]:
    """Sorted list of the target vocabulary (used by docs and tests)."""
    return sorted(TARGET_PATTERNS)
