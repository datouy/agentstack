"""Explain: scope filtering, priority ordering and budget trimming."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.explain import run_explain  # noqa: E402
from tests.helpers import TempRepoMixin  # noqa: E402

FIXTURE = {
    "AGENTS.md": "# AGENTS\n\n- Always use tabs for indentation.\n- Write comments.\n",
    ".cursor/rules/py.mdc": (
        "---\nglobs: ['src/**/*.py']\npriority: 90\n---\n\n"
        "# Python style\n\n- Use type annotations on every public function.\n"
    ),
    "skills/review/SKILL.md": (
        "---\nname: review\nglobs: ['docs/**']\npriority: 120\n---\n\n"
        "# Review\n\n- Read the diff before running anything.\n"
    ),
    "docs/adr/0001-tabs.md": "# ADR 0001\n\nWe discussed indentation for a while.\n",
    "src/app.py": "print('x')\n",
    "docs/index.md": "# docs\n",
    "context.budget.json": '{"max_context_tokens": 100000}',
}


class ExplainTest(TempRepoMixin):
    def test_scope_filter_cuts_docs_only_skill_for_python_file(self) -> None:
        root = self.repo(FIXTURE)
        result = run_explain(root, targets=["src/app.py"], limit=100000)
        kept = {item.path for item in result.kept}
        cut = {item.path: item.reason for item in result.cut}
        self.assertIn(".cursor/rules/py.mdc", kept)
        self.assertIn("skills/review/SKILL.md", cut)
        self.assertEqual(cut["skills/review/SKILL.md"], "scope_mismatch")

    def test_scope_keeps_docs_skill_for_markdown_file(self) -> None:
        root = self.repo(FIXTURE)
        result = run_explain(root, targets=["docs/index.md"], limit=100000)
        kept = {item.path for item in result.kept}
        self.assertIn("skills/review/SKILL.md", kept)

    def test_priority_order(self) -> None:
        root = self.repo(FIXTURE)
        result = run_explain(root, targets=["docs/index.md"], limit=100000)
        priorities = [item.priority for item in result.kept]
        self.assertEqual(priorities, sorted(priorities, reverse=True))
        self.assertEqual(result.kept[0].path, "skills/review/SKILL.md")

    def test_budget_trimming_marks_reason(self) -> None:
        root = self.repo(FIXTURE)
        result = run_explain(root, targets=["src/app.py"], limit=20)
        self.assertLess(result.total_kept, result.total_available)
        self.assertTrue(any(item.dropped for item in result.kept + result.cut))
        self.assertTrue(
            any(item.reason == "partially_trimmed" for item in result.kept + result.cut)
        )
        # a budget too small for even one paragraph cuts whole sources
        tiny = run_explain(root, targets=["src/app.py"], limit=1)
        self.assertTrue(tiny.cut)
        self.assertTrue(any(item.reason == "over_budget" for item in tiny.cut))

    def test_no_target_means_everything_is_in_scope(self) -> None:
        root = self.repo(FIXTURE)
        result = run_explain(root, targets=[], limit=100000)
        self.assertEqual(result.cut, [])
        self.assertGreaterEqual(len(result.kept), 4)

    def test_json_and_text_rendering(self) -> None:
        root = self.repo(FIXTURE)
        result = run_explain(root, targets=["src/app.py"], limit=100000)
        payload = json.loads(result.to_json())
        self.assertEqual(payload["schema"], "ctxplane/explain/v1")
        self.assertEqual(payload["targets"], ["src/app.py"])
        self.assertIn("kept", payload)
        self.assertIn("cut", payload)
        text = result.to_text(preview=2)
        self.assertIn("what the agent actually sees", text)
        self.assertIn("KEPT", text)
        self.assertIn("CUT", text)

    def test_kept_and_cut_partition_every_source(self) -> None:
        root = self.repo(FIXTURE)
        result = run_explain(root, targets=["src/app.py"], limit=40)
        total = len(result.kept) + len(result.cut)
        self.assertEqual(total, 4)  # AGENTS.md + py.mdc + SKILL.md + ADR


if __name__ == "__main__":
    unittest.main()
