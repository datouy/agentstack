"""Encoding / BOM robustness and small util contracts."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.budget import BUDGET_NAME, load_budget  # noqa: E402
from ctxplane.lint import run_lint  # noqa: E402
from ctxplane.manifest import MANIFEST_NAME, build_manifest, load_manifest  # noqa: E402
from ctxplane.trace import parse_transcript  # noqa: E402
from ctxplane.util import (  # noqa: E402
    estimate_tokens,
    jaccard,
    load_json,
    paragraphs,
    read_text,
    shingles,
    split_units,
    strip_dot_slash,
    truncate,
    word_tokens,
)
from tests.helpers import TempRepoMixin  # noqa: E402


class BomTest(TempRepoMixin):
    """Windows editors and PowerShell still emit BOMs; nothing may explode."""

    def _write_bom(self, path: Path, text: str) -> None:
        path.write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))

    def test_read_text_strips_bom(self) -> None:
        root = self.repo({})
        path = root / "bom.md"
        self._write_bom(path, "# hello\n")
        self.assertEqual(read_text(path), "# hello\n")

    def test_budget_with_bom(self) -> None:
        root = self.repo({})
        path = root / BUDGET_NAME
        self._write_bom(path, '{"max_context_tokens": 4321}')
        budget = load_budget(path)
        self.assertEqual(budget.max_context_tokens, 4321)
        self.assertEqual(budget.warnings, [])

    def test_manifest_with_bom(self) -> None:
        root = self.repo({"AGENTS.md": "- Always use tabs.\n"})
        build_manifest(root).dump(root / MANIFEST_NAME)
        path = root / MANIFEST_NAME
        self._write_bom(path, path.read_text(encoding="utf-8"))
        loaded = load_manifest(path)
        self.assertIsNotNone(loaded)
        self.assertEqual(len(loaded.entries), 1)
        self.assertEqual(load_json(path)["schema"], "ctxplane/manifest/v1")

    def test_transcript_with_bom(self) -> None:
        root = self.repo({})
        path = root / "t.JSONL"
        self._write_bom(
            path,
            '{"usage": {"input_tokens": 5, "output_tokens": 7}, "sessionId": "s"}\n',
        )
        transcript = parse_transcript(path)
        self.assertEqual(transcript.malformed, 0)
        self.assertEqual(transcript.total_tokens, 12)

    def test_lint_survives_bom_budget(self) -> None:
        root = self.repo({"AGENTS.md": "- Always use tabs.\n"})
        self._write_bom(root / BUDGET_NAME, '{"max_context_tokens": 100000}')
        report = run_lint(root)
        self.assertIsNotNone(report.budget)
        self.assertEqual(report.budget.max_context_tokens, 100000)


class UtilTest(unittest.TestCase):
    def test_estimate_tokens_is_deterministic_and_ordered(self) -> None:
        self.assertEqual(estimate_tokens("hello world"), estimate_tokens("hello world"))
        self.assertEqual(estimate_tokens(""), 0)
        self.assertLess(estimate_tokens("one two"), estimate_tokens("one two three four"))
        # CJK is ~1 token per char
        self.assertGreaterEqual(estimate_tokens("中文测试"), 4)

    def test_strip_dot_slash_keeps_dot_directories(self) -> None:
        self.assertEqual(strip_dot_slash("./src/app.py"), "src/app.py")
        self.assertEqual(strip_dot_slash(".cursor/rules/x.mdc"), ".cursor/rules/x.mdc")
        self.assertEqual(strip_dot_slash("src\\app.py"), "src/app.py")

    def test_truncate(self) -> None:
        self.assertEqual(truncate("short", 10), "short")
        self.assertEqual(len(truncate("x" * 50, 10)), 10)
        self.assertTrue(truncate("a\n  b", 20) == "a b")

    def test_jaccard_and_shingles(self) -> None:
        self.assertEqual(jaccard(["a", "b"], ["a", "b"]), 1.0)
        self.assertEqual(jaccard(["a"], ["b"]), 0.0)
        self.assertEqual(jaccard([], []), 1.0)
        self.assertEqual(len(shingles(["1", "2", "3", "4", "5", "6"], 5)), 2)
        self.assertEqual(shingles(["1", "2"], 5), ["1 2"])

    def test_paragraphs_respect_fences(self) -> None:
        text = "# H\n\npara\n\n```\ncode\n\nmore\n```\n\ntail\n"
        blocks = paragraphs(text)
        self.assertEqual(len(blocks), 4)
        self.assertEqual(blocks[2][0], 5)
        self.assertIn("code", blocks[2][1])

    def test_split_units_splits_bullets(self) -> None:
        text = "# H\n\n- one\n- two\n\npara\n"
        units = split_units(text)
        self.assertEqual([unit[1] for unit in units], ["# H", "- one", "- two", "para"])
        self.assertEqual([unit[0] for unit in units], [1, 3, 4, 6])

    def test_word_tokens(self) -> None:
        self.assertEqual(word_tokens("Hello, world!"), ["hello", "world"])


if __name__ == "__main__":
    unittest.main()
