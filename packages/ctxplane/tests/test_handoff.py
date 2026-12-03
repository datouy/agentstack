"""Handoff document generation."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane import HANDOFF_SCHEMA  # noqa: E402
from ctxplane.handoff import build_handoff, git_changed_files, handoff_summary  # noqa: E402
from ctxplane.manifest import MANIFEST_NAME, build_manifest  # noqa: E402
from tests.helpers import TempRepoMixin, write_transcript  # noqa: E402


class HandoffTest(TempRepoMixin):
    def _root(self):
        return self.repo(
            {
                "AGENTS.md": (
                    "# AGENTS\n\n- Always use tabs for indentation.\n\n"
                    "## Open questions\n\n- Do we still need the legacy parser?\n"
                    "- When can we drop Python 3.9?\n"
                ),
                "CLAUDE.md": (
                    "# CLAUDE\n\n<!-- ctx:open -->\n"
                    "- Should the review bot post a PR comment?\n"
                    "<!-- /ctx:open -->\n"
                ),
                "docs/adr/0001-tabs.md": "# ADR 0001 - Tabs\n\n- Status: accepted\n",
                "skills/review/SKILL.md": "---\nname: review\npriority: 120\n---\n\n# Review\n\n- Read the diff.\n",
                "src/app.py": "print('x')\n",
            }
        )

    def test_required_fields(self) -> None:
        root = self._root()
        payload = build_handoff(root, goal="finish the parser split")
        for key in (
            "schema",
            "generated_at",
            "goal",
            "rules",
            "adr_refs",
            "changed_files",
            "consumed",
            "open_questions",
        ):
            self.assertIn(key, payload)
        self.assertEqual(payload["schema"], HANDOFF_SCHEMA)
        self.assertEqual(payload["goal"], "finish the parser split")
        self.assertEqual(json.loads(json.dumps(payload))["goal"], "finish the parser split")

    def test_rules_sorted_by_priority(self) -> None:
        payload = build_handoff(self._root(), top_n=3)
        priorities = [item["priority"] for item in payload["rules"]]
        self.assertEqual(priorities, sorted(priorities, reverse=True))
        self.assertEqual(payload["rules"][0]["path"], "skills/review/SKILL.md")
        self.assertLessEqual(len(payload["rules"]), 3)

    def test_adr_refs(self) -> None:
        payload = build_handoff(self._root())
        self.assertEqual(len(payload["adr_refs"]), 1)
        ref = payload["adr_refs"][0]
        self.assertEqual(ref["path"], "docs/adr/0001-tabs.md")
        self.assertIn("Tabs", ref["title"])

    def test_open_questions_from_heading_and_marker(self) -> None:
        payload = build_handoff(self._root())
        texts = " ".join(item["text"] for item in payload["open_questions"])
        self.assertIn("legacy parser", texts)
        self.assertIn("Python 3.9", texts)
        self.assertIn("review bot", texts)
        self.assertTrue(all(item["path"] for item in payload["open_questions"]))

    def test_changed_files_degrades_without_git(self) -> None:
        root = self._root()
        self.assertIsInstance(git_changed_files(root), list)

    def test_consumed_from_transcript(self) -> None:
        root = self._root()
        path = write_transcript(root)
        payload = build_handoff(root, transcript_path=path)
        consumed = payload["consumed"]
        self.assertEqual(consumed["total_tokens"], 251)
        self.assertEqual(consumed["steps"], 3)
        self.assertEqual(len(consumed["agents"]), 2)

    def test_consumed_empty_without_transcript(self) -> None:
        payload = build_handoff(self._root())
        self.assertEqual(payload["consumed"], {})

    def test_summary_mentions_goal_and_counts(self) -> None:
        payload = build_handoff(self._root(), goal="ship it")
        summary = handoff_summary(payload)
        self.assertIn("ship it", summary)
        self.assertIn("open_questions", summary)

    def test_manifest_block_reports_sync(self) -> None:
        root = self._root()
        payload = build_handoff(root)
        self.assertFalse(payload["manifest"]["in_sync"])
        build_manifest(root).dump(root / MANIFEST_NAME)
        payload = build_handoff(root)
        self.assertTrue(payload["manifest"]["in_sync"])


if __name__ == "__main__":
    unittest.main()
