"""Shared helpers for the ctxplane test suite."""

from __future__ import annotations

import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def write_tree(root: Path, files: Dict[str, str]) -> Path:
    """Write ``{relative_path: content}`` under ``root``."""
    for relative, content in files.items():
        path = Path(root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    return Path(root)


def code_of(findings: Iterable[object], code: str) -> List[object]:
    """Filter findings by ``.code``."""
    return [item for item in findings if getattr(item, "code", "") == code]


def run_cli(argv: Sequence[str]) -> Tuple[int, str, str]:
    """Run ``ctxplane.cli.main`` in-process and capture stdout/stderr."""
    from ctxplane.cli import main

    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TempRepoMixin(unittest.TestCase):
    """Provides ``self.repo({path: content})`` returning a temp repository."""

    def repo(self, files: Dict[str, str], prefix: str = "ctxplane-test-") -> Path:
        root = Path(tempfile.mkdtemp(prefix=prefix))
        self.addCleanup(shutil.rmtree, root, True)
        return write_tree(root, files)

    def empty_repo(self) -> Path:
        root = Path(tempfile.mkdtemp(prefix="ctxplane-empty-"))
        self.addCleanup(shutil.rmtree, root, True)
        return root


#: A small repository that trips every default lint check.  Keep it in sync
#: with the assertions in ``test_lint``.
VIOLATION_REPO: Dict[str, str] = {
    "AGENTS.md": (
        "# AGENTS\n\n"
        "- Always use tabs for indentation.\n"
        "- Never add unit tests for utility scripts.\n"
        "- Follow the best practices of the language.\n"
        "- See `src/legacy/parser_old.py` for history.\n"
        "- Run `npm run test:unit` before merging.\n"
    ),
    "CLAUDE.md": (
        "# CLAUDE\n\n"
        "- Use 4 spaces, never tabs.\n"
        "- Always add unit tests for every function.\n"
        "- Write comments for every public function.\n"
    ),
    ".clinerules": (
        "- Always use tabs for indentation.\n"
        "- Write comments for every public function.\n"
    ),
    ".cursor/rules/style.mdc": (
        "---\n"
        "description: python style\n"
        "globs:\n"
        "  - src/**/*.py\n"
        "priority: 80\n"
        "---\n"
        "\n"
        "# Style\n\n"
        "- Do not write comments.\n"
    ),
    "docs/adr/0001-tabs.md": "# ADR 1\n\n- Use tabs for indentation.\n",
    "package.json": '{\n  "name": "fixture",\n  "scripts": {"test": "python -m unittest"}\n}\n',
    "Makefile": "build:\n\techo build\n",
    "src/app.py": "print('hello')\n",
    "src/legacy/__init__.py": "",
    "context.budget.json": (
        "{\n"
        '  "max_context_tokens": 50,\n'
        '  "per_file_tokens": 40,\n'
        '  "per_agent_limit": 5000,\n'
        '  "warn_at_pct": 80,\n'
        '  "on_exceed": "fail"\n'
        "}\n"
    ),
}

#: A repository with nothing to complain about.
CLEAN_REPO: Dict[str, str] = {
    "AGENTS.md": "# AGENTS\n\n- Always use tabs for indentation.\n",
    "src/app.py": "print('ok')\n",
    "context.budget.json": (
        "{\n"
        '  "max_context_tokens": 500000,\n'
        '  "per_file_tokens": 100000,\n'
        '  "per_agent_limit": 500000,\n'
        '  "warn_at_pct": 95\n'
        "}\n"
    ),
}


def transcript_lines() -> List[str]:
    """A small Claude Code style transcript with a malformed line."""
    return [
        '{"type":"user","sessionId":"s1","message":{"role":"user","content":"hi"}}',
        (
            '{"type":"assistant","sessionId":"s1","agent":"planner",'
            '"usage":{"input_tokens":10,"cache_read_input_tokens":100,'
            '"cache_creation_input_tokens":5,"output_tokens":20}}'
        ),
        (
            '{"type":"assistant","sessionId":"s1","agent":"planner",'
            '"message":{"usage":{"input_tokens":"7","cache_read_input_tokens":"50",'
            '"output_tokens":"9"}}}'
        ),
        (
            '{"type":"assistant","sessionId":"s1","isSidechain":true,'
            '"usage":{"input_tokens":4,"cache_read_input_tokens":40,'
            '"cache_creation_input_tokens":0,"output_tokens":6}}'
        ),
        '{"type":"result","usage":{"input_tokens":0,"output_tokens":0}}',
        '{"type":"assistant","sessionId":',
    ]


def write_transcript(root: Path, name: str = "traces/run.jsonl") -> Path:
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(transcript_lines()) + "\n", encoding="utf-8", newline="\n")
    return path
