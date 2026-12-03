"""Semantic lint for the compiled context plane.

Seven checks, all static and offline:

===============  ============================================================
code             meaning
===============  ============================================================
CONFLICT_DIRECTIVE  two directives disagree (same target, opposite polarity,
                 overlapping scope) - no tool tells you this today
STALE_PATH       a backticked relative path no longer exists
STALE_COMMAND    ``npm run x`` / ``make y`` / ``pytest`` / ``python -m z``
                 with no matching script or target
VAGUE_RULE       "follow best practices" style non-directives
DUPLICATE_RULE   the same directive in >= 2 files (normalised equal or
                 Jaccard >= 0.85), with a de-duplication suggestion
MANIFEST_DRIFT   manifest hash != file hash, or files added/removed
BUDGET_EXCEEDED  per-file or global token budget blown
===============  ============================================================
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .budget import Budget, load_budget
from .directives import Directive, find_conflicts, normalise_text
from .manifest import (
    BUDGET_NAME,
    MANIFEST_NAME,
    Entry,
    build_manifest,
    detect_drift,
    load_manifest,
)
from .util import (
    collect_repo_files,
    jaccard,
    percent,
    read_text,
    strip_dot_slash,
    truncate,
    unique,
    word_tokens,
)

SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
SEVERITIES = ("error", "warning", "info")

#: codes that are errors unless the caller downgrades them
ERROR_CODES = {"CONFLICT_DIRECTIVE", "BUDGET_EXCEEDED"}

#: Rules link text, not machine checkable.
VAGUE_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"\bfollow (?:the )?best practices?\b", "follow best practices"),
    (r"\bbest practices\b", "best practices"),
    (r"\bwrite clean code\b", "write clean code"),
    (r"\bclean code\b", "clean code"),
    (r"\bwrite (?:good|high[- ]quality) code\b", "write good code"),
    (r"\buse common sense\b", "use common sense"),
    (r"\bbe careful\b", "be careful"),
    (r"\bpay attention to (?:code )?quality\b", "pay attention to quality"),
    (r"\bkeep (?:it|things) simple\b", "keep it simple"),
    (r"遵循最佳实践", "遵循最佳实践"),
    (r"最佳实践", "最佳实践"),
    (r"代码要优雅", "代码要优雅"),
    (r"优雅", "优雅"),
    (r"保证(?:代码)?质量", "保证质量"),
    (r"注意代码质量", "注意代码质量"),
)

#: First path segments that are actually command names, never file paths.
KNOWN_COMMANDS = frozenset(
    {
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "make",
        "python",
        "python3",
        "py",
        "git",
        "pytest",
        "unittest",
        "node",
        "deno",
        "bun",
        "pip",
        "pip3",
        "uv",
        "poetry",
        "hatch",
        "tox",
        "coverage",
        "ruff",
        "black",
        "mypy",
        "isort",
        "pre-commit",
        "eslint",
        "prettier",
        "tsc",
        "vite",
        "webpack",
        "jest",
        "vitest",
        "mocha",
        "docker",
        "docker-compose",
        "podman",
        "kubectl",
        "gh",
        "curl",
        "wget",
        "ssh",
        "scp",
        "bash",
        "sh",
        "pwsh",
        "powershell",
        "cmd",
        "cargo",
        "go",
        "rustc",
        "cmake",
        "meson",
        "bazel",
        "gradle",
        "mvn",
        "ctx",
        "ctxplane",
    }
)

#: File suffixes accepted for a bare token (no ``/``) to count as a path.
PATH_SUFFIXES = frozenset(
    {
        ".md",
        ".mdc",
        ".py",
        ".pyi",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".tsx",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".cfg",
        ".ini",
        ".txt",
        ".sh",
        ".ps1",
        ".sql",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".html",
        ".css",
        ".mdc",
        ".rules",
        ".example",
        ".lock",
        ".env",
    }
)

CODE_SPAN_RE = re.compile(r"`([^`\n]{1,200})`")
FENCE_RE = re.compile(r"^\s*```")
URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
NUMERIC_RE = re.compile(r"^[0-9]")
GLOB_CHARS = set("*?[]{}<>$|")

CMD_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bnpm run ([\w:@./-]+)"), "npm"),
    (re.compile(r"\bpnpm run ([\w:@./-]+)"), "pnpm"),
    (re.compile(r"\byarn run ([\w:@./-]+)"), "yarn"),
    (re.compile(r"\bmake ([\w.@/-]+)"), "make"),
    (re.compile(r"\bpython3? -m ([\w.]+)"), "python-m"),
)

#: Modules that are always importable from a stock CPython install.
STDLIB_MODULES = frozenset(
    {
        "unittest",
        "pip",
        "venv",
        "json",
        "json.tool",
        "http.server",
        "compileall",
        "pydoc",
        "ensurepip",
        "sysconfig",
        "tomllib",
        "build",
        "pytest",
    }
)


@dataclass
class Finding:
    """One lint finding, SARIF-friendly."""

    code: str
    severity: str
    path: str
    line: int
    message: str
    evidence: str = ""
    suggestion: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "line": int(self.line),
            "message": self.message,
            "evidence": self.evidence,
            "suggestion": self.suggestion,
        }

    def sort_key(self) -> Tuple[int, str, int, str]:
        return (
            SEVERITY_ORDER.get(self.severity, 9),
            self.path,
            int(self.line),
            self.code,
        )


@dataclass
class LintReport:
    """Aggregated lint result."""

    findings: List[Finding] = field(default_factory=list)
    root: str = "."
    budget: Optional[Budget] = None
    stats: Dict[str, Any] = field(default_factory=dict)

    def add(self, finding: Finding) -> None:
        """Append a finding, downgrading unknown severities to warning."""
        if finding.severity not in SEVERITY_ORDER:
            finding.severity = "warning"
        self.findings.append(finding)

    def sorted_findings(self) -> List[Finding]:
        return sorted(self.findings, key=lambda item: item.sort_key())

    @property
    def errors(self) -> List[Finding]:
        return [item for item in self.findings if item.severity == "error"]

    @property
    def warnings(self) -> List[Finding]:
        return [item for item in self.findings if item.severity == "warning"]

    @property
    def infos(self) -> List[Finding]:
        return [item for item in self.findings if item.severity == "info"]

    def counts(self) -> Dict[str, int]:
        return {
            "error": len(self.errors),
            "warning": len(self.warnings),
            "info": len(self.infos),
        }

    def by_code(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for finding in self.findings:
            out[finding.code] = out.get(finding.code, 0) + 1
        return dict(sorted(out.items()))

    def exit_code(self, strict: bool = False) -> int:
        if self.errors:
            return 1
        if strict and self.warnings:
            return 1
        return 0

    # -- renderers ---------------------------------------------------------- #
    def to_text(self, color: bool = False) -> str:
        """Human oriented ``path:line: SEVERITY CODE message`` output."""
        lines: List[str] = []
        if not self.findings:
            lines.append("ctxplane lint: no findings - context plane is consistent.")
            lines.append(f"scanned root: {self.root}  budget: {self.stats.get('budget_source')}")
            return "\n".join(lines)
        for finding in self.sorted_findings():
            lines.append(
                f"{finding.path}:{finding.line}: {finding.severity.upper():7s} "
                f"{finding.code}: {finding.message}"
            )
            if finding.evidence:
                lines.append(f"    evidence: {truncate(finding.evidence, 160)}")
            if finding.suggestion:
                lines.append(f"    fix: {finding.suggestion}")
        counts = self.counts()
        lines.append("")
        lines.append(
            "summary: {error} error(s), {warning} warning(s), {info} info  |  "
            "files={files}  tokens_est={tokens}".format(
                files=self.stats.get("entries", 0),
                tokens=self.stats.get("total_tokens_est", 0),
                **counts,
            )
        )
        by_code = self.by_code()
        if by_code:
            lines.append("by code: " + "  ".join(f"{k}={v}" for k, v in by_code.items()))
        return "\n".join(lines)

    def to_json(self) -> str:
        payload = {
            "schema": "ctxplane/lint/v1",
            "root": self.root,
            "counts": self.counts(),
            "by_code": self.by_code(),
            "stats": self.stats,
            "findings": [item.as_dict() for item in self.sorted_findings()],
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    def to_sarif(self) -> str:
        return json.dumps(build_sarif(self.findings), indent=2, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# SARIF
# --------------------------------------------------------------------------- #
SARIF_HELP: Dict[str, str] = {
    "CONFLICT_DIRECTIVE": "Two directives disagree for the same target and overlapping scope.",
    "STALE_PATH": "A backticked relative path in a rule does not exist any more.",
    "STALE_COMMAND": "A documented command has no matching script or build target.",
    "VAGUE_RULE": "A rule carries no actionable information.",
    "DUPLICATE_RULE": "The same directive appears in more than one context file.",
    "MANIFEST_DRIFT": "context.manifest.json is out of date with the working tree.",
    "BUDGET_EXCEEDED": "The estimated context size exceeds the configured budget.",
}


def build_sarif(findings: Sequence[Finding], tool_version: str = "0.1.0") -> Dict[str, Any]:
    """Build a SARIF 2.1.0 document from findings."""
    rules = []
    for code in sorted({item.code for item in findings} or set(SARIF_HELP)):
        rules.append(
            {
                "id": code,
                "name": code.title().replace("_", ""),
                "shortDescription": {"text": SARIF_HELP.get(code, code)},
                "defaultConfiguration": {
                    "level": "error" if code in ERROR_CODES else "warning"
                },
                "helpUri": f"https://github.com/datouy/ctxplane/blob/main/docs/manifest-format.md#{code.lower()}",
            }
        )
    results = []
    for finding in findings:
        results.append(
            {
                "ruleId": finding.code,
                "level": finding.severity,
                "message": {"text": finding.message},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": finding.path, "uriBaseId": "%SRCROOT%"},
                            "region": {"startLine": max(1, int(finding.line))},
                        }
                    }
                ],
                "properties": {
                    "evidence": finding.evidence,
                    "suggestion": finding.suggestion,
                },
            }
        )
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "ctxplane",
                        "informationUri": "https://github.com/datouy/ctxplane",
                        "version": tool_version,
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _looks_like_path(token: str) -> bool:
    """True when a backticked token is plausibly a repository-relative path."""
    text = token.strip()
    if not text or text != token.strip():
        return False
    if " " in text or "\t" in text:
        return False
    if URL_RE.match(text):
        return False
    if text.startswith(("/", "~", "\\", "-")):
        return False
    if text.startswith("@"):
        # 路径别名（`@/`、`@components/`）与 npm scope（`@scope/pkg`）都不是
        # 仓库相对路径 —— 真实仓库里这两类会被误报成 STALE_PATH。
        return False
    if DRIVE_RE.match(text):
        return False
    if NUMERIC_RE.match(text):
        return False
    if any(char in GLOB_CHARS for char in text):
        return False
    if "=" in text or "(" in text or ")" in text or text.endswith(":"):
        return False
    first = re.split(r"[\\/]", text)[0]
    if first in KNOWN_COMMANDS:
        return False
    if "/" in text or "\\" in text:
        return True
    lowered = text.lower()
    for suffix in PATH_SUFFIXES:
        if lowered.endswith(suffix):
            return True
    return False


def _iter_code_spans(entry: Entry) -> Iterable[Tuple[int, str]]:
    """Yield ``(line, span)`` for backticked spans outside fenced code."""
    in_fence = False
    for offset, raw in enumerate(entry.body.splitlines()):
        line_no = entry.body_line + offset
        if FENCE_RE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in CODE_SPAN_RE.finditer(raw):
            yield line_no, match.group(1).strip()


def _package_scripts(root: Path) -> Optional[Dict[str, str]]:
    """``scripts`` from package.json, or ``None`` when there is no package.json."""
    path = Path(root) / "package.json"
    if not path.exists():
        return None
    try:
        data = json.loads(read_text(path))
    except ValueError:
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return {}
    return {str(key): str(value) for key, value in scripts.items()}


def _make_targets(root: Path) -> Optional[set]:
    """Targets declared in a Makefile, or ``None`` when there is no Makefile."""
    for name in ("Makefile", "makefile", "GNUmakefile"):
        path = Path(root) / name
        if path.exists():
            targets = set()
            for line in read_text(path).splitlines():
                if line.startswith("\t") or line.strip().startswith("#"):
                    continue
                match = re.match(r"^([A-Za-z0-9_.$()/-]+)\s*:(?!=)", line)
                if match:
                    targets.add(match.group(1))
                    for extra in match.group(1).split():
                        targets.add(extra)
            targets.update({"all", "clean", "install", "test", "help"})
            return targets
    return None


def _module_exists(root: Path, module: str) -> bool:
    """Best-effort check that ``python -m module`` resolves inside the repo."""
    parts = module.split(".")
    candidates = [
        Path(root).joinpath(*parts).with_suffix(".py"),
        Path(root).joinpath(*parts, "__init__.py"),
        Path(root) / "src" / Path(*parts).with_suffix(".py"),
        Path(root) / "src" / Path(*parts) / "__init__.py",
    ]
    return any(candidate.exists() for candidate in candidates)


# --------------------------------------------------------------------------- #
# checks
# --------------------------------------------------------------------------- #
def check_conflicts(entries: Sequence[Entry], report: LintReport) -> None:
    """a) CONFLICT_DIRECTIVE - mutually exclusive directives.

    Raw pair enumeration explodes (three files saying "tabs" against one file
    saying "spaces" is six pairs), so findings are grouped per
    ``(target, {file_a, file_b})`` and reported once, at the file that should
    change: the lower-priority one.
    """
    scope_of = {entry.path: entry.scope for entry in entries}
    priority_of = {entry.path: entry.priority for entry in entries}
    directives: List[Directive] = []
    for entry in entries:
        directives.extend(entry.directive_objects())

    grouped: Dict[Tuple[str, Tuple[str, ...]], List[Tuple[Directive, Directive]]] = {}
    for left, right in find_conflicts(directives, scope_of):
        key = (left.target, tuple(sorted({left.path, right.path})))
        grouped.setdefault(key, []).append((left, right))

    def rank(pair: Tuple[Directive, Directive]) -> Tuple[int, str, int, str, int]:
        left, right = pair
        hard = 0 if "hard" in (left.strength, right.strength) else 1
        return (hard, left.path, left.line, right.path, right.line)

    for (target, _paths), items in sorted(grouped.items()):
        items.sort(key=rank)
        left, right = items[0]
        left_rank = (priority_of.get(left.path, 0), left.path)
        right_rank = (priority_of.get(right.path, 0), right.path)
        winner, loser = (left, right) if left_rank >= right_rank else (right, left)
        same_file = winner.path == loser.path
        message = (
            f"{target}: {winner.path}:{winner.line} requires {winner.label()} while "
            f"{loser.path}:{loser.line} requires {loser.label()}"
            + (" [same file]" if same_file else "")
            + (f" ({len(items)} conflicting pair(s))" if len(items) > 1 else "")
        )
        report.add(
            Finding(
                code="CONFLICT_DIRECTIVE",
                severity="error",
                path=loser.path,
                line=loser.line,
                message=message,
                evidence=f"{truncate(winner.text, 90)} || {truncate(loser.text, 90)}",
                suggestion=(
                    f"Make {winner.path} (priority {priority_of.get(winner.path, 0)}) the single "
                    f"source of truth and delete or re-scope the {target} rule in {loser.path} "
                    f"(priority {priority_of.get(loser.path, 0)}). "
                    "Overlapping 'globs:' is what lets both rules reach the same agent."
                ),
            )
        )


def check_stale_paths(root: Path, entries: Sequence[Entry], report: LintReport) -> None:
    """b) STALE_PATH - backticked relative paths that no longer exist."""
    root = Path(root)
    files = set(collect_repo_files(root))
    dirs = {""}
    for rel in files:
        parts = rel.split("/")
        for index in range(1, len(parts)):
            dirs.add("/".join(parts[:index]))
    lowered_files = {item.lower(): item for item in files}
    checked: set[Tuple[str, str]] = set()

    for entry in entries:
        base_dir = str(Path(entry.path).parent).replace("\\", "/")
        if base_dir == ".":
            base_dir = ""
        for line_no, span in _iter_code_spans(entry):
            if not _looks_like_path(span):
                continue
            candidate = strip_dot_slash(span)
            lookup = candidate.rstrip("/")
            if (entry.path, candidate) in checked:
                continue
            checked.add((entry.path, candidate))
            joined = f"{base_dir}/{lookup}".lstrip("/") if base_dir else lookup
            exists = (
                lookup in files
                or joined in files
                or lookup in dirs
                or joined in dirs
                or lookup.lower() in lowered_files
                or joined.lower() in lowered_files
            )
            if exists:
                continue
            # 真仓库里最常见的一类不是「路径没了」，而是「扩展名漂移」：
            # 文档写 tokenStore.js，仓库里是 tokenStore.ts。分开报，才有人愿意修。
            sibling = _sibling_with_other_extension(lookup, files, dirs, lowered_files)
            if sibling:
                report.add(
                    Finding(
                        code="STALE_EXTENSION",
                        severity="info",
                        path=entry.path,
                        line=line_no,
                        message=(
                            f"referenced path `{span}` does not exist, "
                            f"but `{sibling}` does (extension drift)"
                        ),
                        evidence=span,
                        suggestion=(
                            f"把文档里的扩展名改成 `{Path(sibling).suffix}`, "
                            "否则 agent 会去找一个不存在的文件。"
                        ),
                    )
                )
                continue
            report.add(
                Finding(
                    code="STALE_PATH",
                    severity="warning",
                    path=entry.path,
                    line=line_no,
                    message=f"referenced path `{span}` does not exist in the repository",
                    evidence=span,
                    suggestion=(
                        "Update the reference, delete the stale sentence, or move the file back. "
                        "Stale paths make agents invent APIs that are gone."
                    ),
                )
            )


SOURCE_EXTENSIONS = (
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".py",
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs",
)


def _sibling_with_other_extension(
    lookup: str,
    files: Sequence[str],
    dirs: Sequence[str],
    lowered_files: Sequence[str],
) -> str:
    """同一个 stem、不同扩展名的真实文件（扩展名漂移检测）。

    只在「明显是扩展名写错」时命中：stem 完全一致、扩展名属于常见源码后缀。
    """
    candidate = Path(lookup)
    stem, suffix = candidate.stem, candidate.suffix.lower()
    if not suffix or suffix not in SOURCE_EXTENSIONS:
        return ""
    parent = str(candidate.parent).replace("\\", "/")
    for other in SOURCE_EXTENSIONS:
        if other == suffix:
            continue
        guess = f"{parent}/{stem}{other}" if parent not in {"", "."} else f"{stem}{other}"
        if guess in files or guess.lower() in lowered_files:
            return guess
    return ""


def check_stale_commands(root: Path, entries: Sequence[Entry], report: LintReport) -> None:
    """c) STALE_COMMAND - documented commands with no backing script/target."""
    root = Path(root)
    scripts = _package_scripts(root)
    targets = _make_targets(root)
    has_tests_dir = (root / "tests").exists() or (root / "test").exists()
    pytest_config = any(
        (root / name).exists() for name in ("pytest.ini", "tox.ini", "conftest.py")
    )
    checked: set[Tuple[str, str]] = set()

    for entry in entries:
        text_lines = list(enumerate(entry.body.splitlines(), start=entry.body_line))
        for line_no, raw in text_lines:
            for pattern, kind in CMD_PATTERNS:
                for match in pattern.finditer(raw):
                    name = match.group(1)
                    marker = (entry.path, f"{kind}:{name}")
                    if marker in checked:
                        continue
                    checked.add(marker)
                    reason = ""
                    if kind in ("npm", "pnpm", "yarn"):
                        if scripts is None:
                            reason = f"no package.json in {root.name or '.'}"
                        elif name not in scripts:
                            reason = (
                                f"package.json has no script named {name!r} "
                                f"(has: {', '.join(sorted(scripts)) or 'none'})"
                            )
                    elif kind == "make":
                        if targets is None:
                            reason = "no Makefile in the repository root"
                        elif name not in targets:
                            reason = f"Makefile has no target {name!r}"
                    elif kind == "python-m":
                        if name not in STDLIB_MODULES and not _module_exists(root, name):
                            reason = f"module {name!r} is neither importable from the repo nor a stdlib module"
                    if reason:
                        report.add(
                            Finding(
                                code="STALE_COMMAND",
                                severity="warning",
                                path=entry.path,
                                line=line_no,
                                message=f"command `{match.group(0).strip()}` cannot run: {reason}",
                                evidence=match.group(0).strip(),
                                suggestion="Add the script/target, or fix the documented command.",
                            )
                        )
            # bare pytest mention
            if re.search(r"(?<![\w.-])pytest(?![\w-])", raw):
                marker = (entry.path, "pytest")
                if marker not in checked:
                    checked.add(marker)
                    if not (has_tests_dir or pytest_config or scripts is not None):
                        report.add(
                            Finding(
                                code="STALE_COMMAND",
                                severity="warning",
                                path=entry.path,
                                line=line_no,
                                message="command `pytest` cannot run: no tests/ directory and no pytest config",
                                evidence="pytest",
                                suggestion="Document the real test command, or add the test layout.",
                            )
                        )


def check_vague(entries: Sequence[Entry], report: LintReport) -> None:
    """d) VAGUE_RULE - directives that carry no information."""
    for entry in entries:
        in_fence = False
        for offset, raw in enumerate(entry.body.splitlines()):
            line_no = entry.body_line + offset
            if FENCE_RE.match(raw):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for pattern, label in VAGUE_PATTERNS:
                if re.search(pattern, raw, re.IGNORECASE):
                    report.add(
                        Finding(
                            code="VAGUE_RULE",
                            severity="warning",
                            path=entry.path,
                            line=line_no,
                            message=f"rule is not actionable: matches {label!r}",
                            evidence=raw.strip(),
                            suggestion=(
                                "Replace with a checkable statement "
                                "(e.g. 'public functions need a docstring with Args/Returns')."
                            ),
                        )
                    )
                    break


def _canonical_key(entry: Entry) -> Tuple[int, int, int, str]:
    """Rank a source as "more canonical": high priority, shallow, not a dotfile.

    Used when suggesting which copy of a duplicated rule to keep.
    """
    return (
        -entry.priority,
        entry.path.count("/"),
        1 if entry.path.startswith(".") else 0,
        entry.path,
    )


def check_duplicates(entries: Sequence[Entry], report: LintReport) -> None:
    """e) DUPLICATE_RULE - the same instruction in >= 2 files."""
    items: List[Tuple[Entry, Directive, List[str], str]] = []
    for entry in entries:
        for directive in entry.directive_objects():
            normalised = normalise_text(directive.text)
            if not normalised:
                continue
            items.append((entry, directive, word_tokens(directive.text), normalised))

    grouped: Dict[str, List[Tuple[Entry, Directive, List[str], str]]] = {}
    for item in items:
        grouped.setdefault(item[3], []).append(item)

    pairs: List[Tuple[Any, Any, float]] = []
    keys = list(grouped.keys())
    for index, key in enumerate(keys):
        cluster = grouped[key]
        paths = {entry.path for entry, _, _, _ in cluster}
        if len(paths) >= 2:
            ordered = sorted(cluster, key=lambda item: _canonical_key(item[0]))
            for other in ordered[1:]:
                pairs.append((ordered[0], other, 1.0))
            continue
        # near-duplicates across groups
        for other_key in keys[index + 1 :]:
            other_cluster = grouped[other_key]
            a_entry, a_dir, a_tokens, _ = cluster[0]
            b_entry, b_dir, b_tokens, _ = other_cluster[0]
            if a_entry.path == b_entry.path:
                continue
            score = jaccard(a_tokens, b_tokens)
            if score >= 0.85:
                pairs.append((cluster[0], other_cluster[0], score))

    reported: set[Tuple[str, int, str, int]] = set()
    for left, right, score in pairs:
        a_entry, a_dir, _, _ = left
        b_entry, b_dir, _, _ = right
        marker = (a_entry.path, a_dir.line, b_entry.path, b_dir.line)
        if marker in reported:
            continue
        reported.add(marker)
        keep, drop = (
            (left, right)
            if _canonical_key(a_entry) <= _canonical_key(b_entry)
            else (right, left)
        )
        keep_entry, keep_dir = keep[0], keep[1]
        drop_entry, drop_dir = drop[0], drop[1]
        report.add(
            Finding(
                code="DUPLICATE_RULE",
                severity="warning",
                path=drop_entry.path,
                line=drop_dir.line,
                message=(
                    f"duplicate directive (similarity {score:.2f}) also in "
                    f"{keep_entry.path}:{keep_dir.line}"
                ),
                evidence=f"{truncate(drop_dir.text, 100)} || {truncate(keep_dir.text, 100)}",
                suggestion=(
                    f"Keep {keep_entry.path} (priority {keep_entry.priority}) and delete the copy in "
                    f"{drop_entry.path} (priority {drop_entry.priority}); "
                    "one source of truth per instruction, reference it by path instead."
                ),
            )
        )


def check_drift(root: Path, manifest_path: Path, report: LintReport) -> None:
    """f) MANIFEST_DRIFT - manifest out of sync with the working tree."""
    drift = detect_drift(Path(root), Path(manifest_path))
    if drift.missing_manifest:
        report.add(
            Finding(
                code="MANIFEST_DRIFT",
                severity="warning",
                path=str(Path(manifest_path).name),
                line=1,
                message=f"{Path(manifest_path).name} is missing; the context plane was never compiled",
                evidence="",
                suggestion="Run `ctx build` (or `ctx init` first) to compile the manifest.",
            )
        )
        return
    for rel, old_hash, new_hash in drift.modified:
        report.add(
            Finding(
                code="MANIFEST_DRIFT",
                severity="warning",
                path=rel,
                line=1,
                message=f"hash drift: manifest has {old_hash}, file is {new_hash}",
                evidence=f"{old_hash} -> {new_hash}",
                suggestion="Re-run `ctx build` and commit the refreshed manifest.",
            )
        )
    for rel in drift.deleted:
        report.add(
            Finding(
                code="MANIFEST_DRIFT",
                severity="warning",
                path=rel,
                line=1,
                message="file is in the manifest but no longer on disk",
                evidence="deleted",
                suggestion="Re-run `ctx build`; check nothing silently lost its rules.",
            )
        )
    for rel in drift.added:
        report.add(
            Finding(
                code="MANIFEST_DRIFT",
                severity="warning",
                path=rel,
                line=1,
                message="context source exists on disk but is not in the manifest",
                evidence="new",
                suggestion="Re-run `ctx build`; new rules are invisible to every tool until compiled.",
            )
        )


def check_budget(entries: Sequence[Entry], budget: Budget, report: LintReport) -> None:
    """g) BUDGET_EXCEEDED - per-file and global token budget."""
    per_file = budget.per_file_tokens
    total = sum(entry.tokens_est for entry in entries)
    limit = budget.max_context_tokens
    warn_pct = budget.warn_at_pct

    for entry in entries:
        if entry.tokens_est > per_file:
            report.add(
                Finding(
                    code="BUDGET_EXCEEDED",
                    severity="warning",
                    path=entry.path,
                    line=1,
                    message=(
                        f"file costs ~{entry.tokens_est} tokens, over per_file_tokens={per_file}"
                    ),
                    evidence=f"{entry.tokens_est} tokens_est",
                    suggestion="Split the file by scope, or move reference material into an ADR/repo-map.",
                )
            )
    pct = percent(total, limit) if limit else 0.0
    report.stats["total_tokens_est"] = total
    report.stats["max_context_tokens"] = limit
    report.stats["usage_pct"] = pct
    if limit and total > limit:
        report.add(
            Finding(
                code="BUDGET_EXCEEDED",
                severity="error",
                path=MANIFEST_NAME,
                line=1,
                message=(
                    f"context plane costs ~{total} tokens, over max_context_tokens={limit} "
                    f"({pct}%, on_exceed={budget.on_exceed})"
                ),
                evidence=f"{total} > {limit}",
                suggestion="Trim the biggest sources (see `ctx measure --top 10`) or raise the budget.",
            )
        )
    elif limit and pct >= warn_pct:
        report.add(
            Finding(
                code="BUDGET_EXCEEDED",
                severity="warning",
                path=MANIFEST_NAME,
                line=1,
                message=f"context plane at {pct}% of max_context_tokens={limit} (warn_at_pct={warn_pct})",
                evidence=f"{total} / {limit}",
                suggestion="Act before the next rule lands; see `ctx measure`.",
            )
        )


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
def run_lint(
    root: Path,
    budget_path: Optional[Path] = None,
    manifest_path: Optional[Path] = None,
    only: Optional[Sequence[str]] = None,
) -> LintReport:
    """Run every check against ``root`` and return a :class:`LintReport`."""
    root = Path(root)
    budget_path = Path(budget_path) if budget_path else root / BUDGET_NAME
    manifest_path = Path(manifest_path) if manifest_path else root / MANIFEST_NAME
    budget = load_budget(budget_path)
    manifest = build_manifest(root)
    entries = manifest.entries

    report = LintReport(root=str(root), budget=budget)
    report.stats.update(
        {
            "entries": len(entries),
            "by_kind": manifest.as_dict()["stats"]["by_kind"],
            "budget_source": budget.source,
            "budget_warnings": list(budget.warnings),
            "checks": [],
        }
    )

    checks = [
        ("conflict", lambda: check_conflicts(entries, report)),
        ("stale_path", lambda: check_stale_paths(root, entries, report)),
        ("stale_command", lambda: check_stale_commands(root, entries, report)),
        ("vague", lambda: check_vague(entries, report)),
        ("duplicate", lambda: check_duplicates(entries, report)),
        ("drift", lambda: check_drift(root, manifest_path, report)),
        ("budget", lambda: check_budget(entries, budget, report)),
    ]
    selected = set(only) if only else None
    for name, runner in checks:
        if selected is not None and name not in selected:
            continue
        report.stats["checks"].append(name)
        runner()
    return report


def directives_by_target(entries: Sequence[Entry]) -> Dict[str, List[Tuple[str, Directive]]]:
    """Helper for debugging: every directive grouped by target."""
    out: Dict[str, List[Tuple[str, Directive]]] = {}
    for entry in entries:
        for directive in entry.directive_objects():
            out.setdefault(directive.target, []).append((entry.path, directive))
    return out


def unique_paths(findings: Sequence[Finding]) -> List[str]:
    """Sorted unique paths touched by findings."""
    return unique(sorted({item.path for item in findings}))
