"""Transcript parsing, per-agent accounting and budget alerts."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.budget import Budget, default_budget  # noqa: E402
from ctxplane.trace import (  # noqa: E402
    TranscriptError,
    check_limits,
    parse_transcript,
    render_trace_text,
)
from tests.helpers import TempRepoMixin, write_transcript  # noqa: E402


class ParseTranscriptTest(TempRepoMixin):
    def test_loose_parsing_tolerates_missing_fields_and_bad_lines(self) -> None:
        root = self.repo({})
        path = write_transcript(root)
        transcript = parse_transcript(path)
        self.assertEqual(transcript.lines, 6)
        self.assertEqual(transcript.malformed, 1)
        self.assertEqual(transcript.session_ids, ["s1"])
        self.assertEqual(set(transcript.agents), {"planner", "subagent:s1"})
        planner = transcript.agents["planner"]
        self.assertEqual(planner.steps, 2)
        self.assertEqual(planner.input_tokens, 17)  # 10 + "7" coerced
        self.assertEqual(planner.cache_read, 150)
        self.assertEqual(planner.output_tokens, 29)
        self.assertTrue(transcript.warnings)

    def test_sidechain_becomes_a_subagent_bucket(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        side = transcript.agents["subagent:s1"]
        self.assertTrue(side.sidechain)
        self.assertEqual(side.total, 50)

    def test_zero_usage_line_is_not_a_step(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        self.assertEqual(transcript.total_steps, 3)

    def test_context_size_is_max_per_agent(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        planner = transcript.agents["planner"]
        self.assertEqual(planner.max_context, 135)

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(TranscriptError):
            parse_transcript(Path("does-not-exist.jsonl"))

    def test_empty_file_is_fine(self) -> None:
        root = self.repo({"empty.jsonl": ""})
        transcript = parse_transcript(root / "empty.jsonl")
        self.assertEqual(transcript.lines, 0)
        self.assertEqual(transcript.agents, {})

    def test_json_lines_are_serialisable(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        payload = json.loads(json.dumps(transcript.as_dict()))
        self.assertEqual(payload["schema"], "ctxplane/trace/v1")
        self.assertEqual(len(payload["agents"]), 2)


class LimitsTest(TempRepoMixin):
    def _budget(self, **overrides) -> Budget:
        data = default_budget()
        data.update({"per_agent_limit": 1000, "max_steps": 100, "warn_at_pct": 80})
        data.update(overrides)
        return Budget(data, "<test>", [])

    def test_over_limit_is_error(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        limits = check_limits(transcript, self._budget(per_agent_limit=100))
        errors = [item for item in limits if item["severity"] == "error"]
        self.assertTrue(errors)

    def test_warn_threshold(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        limits = check_limits(transcript, self._budget(per_agent_limit=60, warn_at_pct=50))
        severities = {item["agent"]: item["severity"] for item in limits}
        self.assertEqual(severities["planner"], "error")
        self.assertEqual(severities["subagent:s1"], "warning")

    def test_per_agent_override_and_explicit_limit(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        budget = self._budget(per_agent_limit=10000, per_agent={"planner": 10})
        limits = check_limits(transcript, budget)
        self.assertEqual([item["agent"] for item in limits], ["planner"])
        limits_override = check_limits(transcript, budget, per_agent_limit=5)
        self.assertEqual(len(limits_override), 2)

    def test_max_steps_alert(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        limits = check_limits(transcript, self._budget(max_steps=1, per_agent_limit=10**9))
        self.assertTrue(any(item.get("kind") == "steps" for item in limits))

    def test_render_contains_table_header(self) -> None:
        root = self.repo({})
        transcript = parse_transcript(write_transcript(root))
        limits = check_limits(transcript, self._budget(per_agent_limit=10))
        text = render_trace_text(transcript, limits)
        self.assertIn("agent", text)
        self.assertIn("cache_r", text)
        self.assertIn("budget alerts:", text)
        self.assertIn("planner", text)


if __name__ == "__main__":
    unittest.main()
