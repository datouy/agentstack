"""Measure: semantic-source attribution, duplicate ratio, dead weight."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.measure import SOURCE_ORDER, run_measure  # noqa: E402
from tests.helpers import CLEAN_REPO, TempRepoMixin  # noqa: E402


class MeasureAttributionTest(TempRepoMixin):
    def test_sources_are_attributed_by_kind(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "# A\n\n- Always use tabs for indentation.\n",
                "docs/adr/0001-x.md": "# ADR 1\n\nWe decided things.\n",
                "skills/review/SKILL.md": "---\nname: review\n---\n\n# Review\n\n- Read first.\n",
                "mcp.json": '{"mcpServers": {"fs": {"command": "npx"}}}\n',
                ".ctx/repomap.md": "# Repo map\n\n- src/app.py - entry\n",
                "src/app.py": "print('hello world')\n",
            }
        )
        report = run_measure(root)
        by_source = {stat.source: stat for stat in report.sources}
        self.assertEqual([stat.source for stat in report.sources], list(SOURCE_ORDER))
        for source in ("rule", "adr", "skill", "mcp", "repomap", "code"):
            self.assertEqual(by_source[source].files, 1, source)
            self.assertGreater(by_source[source].tokens, 0, source)
        self.assertAlmostEqual(
            sum(stat.share for stat in report.sources), 100.0, delta=0.6
        )
        self.assertEqual(report.total_tokens, sum(stat.tokens for stat in report.sources))

    def test_code_can_be_skipped(self) -> None:
        root = self.repo({"AGENTS.md": "- Always use tabs.\n", "src/app.py": "x = 1\n"})
        report = run_measure(root, include_code=False)
        by_source = {stat.source: stat for stat in report.sources}
        self.assertEqual(by_source["code"].tokens, 0)


class MeasureDuplicateTest(TempRepoMixin):
    def test_duplicate_paragraphs_are_counted(self) -> None:
        repeated = (
            "Always validate every untrusted input with a schema before it reaches "
            "the database layer, because silent coercion has burned us twice."
        )
        root = self.repo(
            {
                "AGENTS.md": f"# A\n\n{repeated}\n\n- Always use tabs.\n",
                "CLAUDE.md": f"# C\n\n{repeated}\n",
            }
        )
        report = run_measure(root)
        self.assertGreater(report.duplicate_ratio, 0.0)
        self.assertTrue(report.duplicate_pairs)
        pair = report.duplicate_pairs[0]
        self.assertEqual(pair["similarity"], 1.0)
        self.assertIn("path", pair["a"])
        self.assertTrue(any(item.kind == "duplicate" for item in report.dead_weight))

    def test_no_duplicate_when_texts_differ(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "# A\n\nAlways validate untrusted input before the database layer.\n",
                "CLAUDE.md": "# C\n\nPrefer small pure functions in the parser package.\n",
            }
        )
        report = run_measure(root)
        self.assertEqual(report.duplicate_ratio, 0.0)
        self.assertEqual(report.duplicate_pairs, [])


class MeasureDeadWeightTest(TempRepoMixin):
    def test_vague_and_stale_are_dead_weight(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": (
                    "- Follow the best practices.\n"
                    "- Read `src/gone.py` first.\n"
                    "- Run `npm run nope` after changes.\n"
                )
            }
        )
        report = run_measure(root)
        kinds = {item.kind for item in report.dead_weight}
        self.assertIn("vague", kinds)
        self.assertIn("stale", kinds)
        self.assertTrue(all(item.suggestion for item in report.dead_weight))

    def test_scope_that_matches_nothing_is_dead_weight(self) -> None:
        root = self.repo(
            {
                ".cursor/rules/ghost.mdc": (
                    "---\nglobs: ['packages/ghost/**']\npriority: 90\n---\n\n"
                    "- Always use tabs.\n"
                ),
                "src/app.py": "print('x')\n",
            }
        )
        report = run_measure(root)
        ghost = [item for item in report.dead_weight if item.kind == "scope_never_matches"]
        self.assertEqual(len(ghost), 1)
        self.assertEqual(ghost[0].path, ".cursor/rules/ghost.mdc")

    def test_clean_repo_has_no_dead_weight(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "# A\n\n- Always use tabs for indentation.\n",
                "src/app.py": "print('ok')\n",
            }
        )
        report = run_measure(root)
        self.assertEqual(report.dead_weight, [])


class MeasureRenderingTest(TempRepoMixin):
    def test_text_and_json(self) -> None:
        root = self.repo(CLEAN_REPO)
        report = run_measure(root)
        text = report.to_text(top_n=3)
        self.assertIn("semantic source attribution", text)
        self.assertIn("cross-file duplicate paragraphs", text)

        payload = json.loads(report.to_json())
        self.assertEqual(payload["schema"], "ctxplane/measure/v1")
        self.assertEqual(len(payload["sources"]), len(SOURCE_ORDER))
        self.assertIn("duplicates", payload)
        self.assertIn("dead_weight", payload)
        self.assertEqual(payload["total_tokens_est"], report.total_tokens)

    def test_top_n_orders_by_cost(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "# A\n\n" + "\n\n".join(f"Rule {i}: always use tabs." for i in range(5)),
                "CLAUDE.md": "# C\n\n- One small rule about comments.\n",
            }
        )
        report = run_measure(root)
        top = report.top(2)
        self.assertEqual(len(top), 2)
        self.assertGreaterEqual(top[0]["tokens_est"], top[1]["tokens_est"])


if __name__ == "__main__":
    unittest.main()
