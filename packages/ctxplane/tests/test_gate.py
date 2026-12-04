"""Gate: aggregate checks and the four output formats."""

from __future__ import annotations

import json
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane.gate import render_gate, render_junit, render_markdown, render_sarif, run_gate  # noqa: E402
from ctxplane.manifest import MANIFEST_NAME, build_manifest  # noqa: E402
from tests.helpers import CLEAN_REPO, VIOLATION_REPO, TempRepoMixin, write_transcript  # noqa: E402


class GateViolationTest(TempRepoMixin):
    def _failing_root(self) -> Path:
        root = self.repo(VIOLATION_REPO)
        build_manifest(root).dump(root / MANIFEST_NAME)
        return root

    def test_failing_gate_exits_one(self) -> None:
        root = self._failing_root()
        result = run_gate(root)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.exit_code(), 1)
        names = [check.name for check in result.checks]
        self.assertEqual(names, ["lint", "budget", "trace"])
        self.assertEqual(result.checks[0].status, "fail")
        self.assertEqual(result.checks[1].status, "fail")
        self.assertEqual(result.checks[2].status, "pass")

    def test_markdown_has_tables_and_repro(self) -> None:
        root = self._failing_root()
        result = run_gate(root)
        text = render_markdown(result, root)
        self.assertIn("ctxplane gate", text)
        self.assertIn("| check | status | detail |", text)
        self.assertIn("<details>", text)
        self.assertIn("reproduce locally", text)
        self.assertIn("ctx build && ctx lint --strict", text)
        self.assertIn("FAIL", text)

    def test_sarif_is_valid_json(self) -> None:
        root = self._failing_root()
        result = run_gate(root)
        payload = json.loads(render_gate(result, "sarif", root))
        self.assertEqual(payload["version"], "2.1.0")
        self.assertEqual(payload["runs"][0]["tool"]["driver"]["name"], "ctxplane")
        self.assertTrue(payload["runs"][0]["results"])
        rule_ids = {item["ruleId"] for item in payload["runs"][0]["results"]}
        self.assertIn("CONFLICT_DIRECTIVE", rule_ids)

    def test_junit_is_valid_xml(self) -> None:
        root = self._failing_root()
        result = run_gate(root)
        text = render_junit(result)
        self.assertTrue(text.startswith("<?xml"))
        suite = ET.fromstring(text.split("\n", 1)[1])
        self.assertEqual(suite.tag, "testsuite")
        self.assertEqual(suite.get("name"), "ctxplane.gate")
        cases = suite.findall("testcase")
        self.assertEqual(len(cases), 3)
        failures = suite.findall("testcase/failure")
        self.assertGreaterEqual(len(failures), 1)

    def test_json_payload_carries_every_section(self) -> None:
        root = self._failing_root()
        payload = json.loads(render_gate(run_gate(root), "json", root))
        self.assertEqual(payload["schema"], "ctxplane/gate/v1")
        self.assertIn("lint", payload)
        self.assertIn("budget", payload)
        self.assertIn("checks", payload)

    def test_unknown_format_raises(self) -> None:
        root = self._failing_root()
        with self.assertRaises(ValueError):
            render_gate(run_gate(root), "yaml", root)


class GatePassTest(TempRepoMixin):
    def test_clean_repo_passes(self) -> None:
        root = self.repo(CLEAN_REPO)
        build_manifest(root).dump(root / MANIFEST_NAME)
        result = run_gate(root)
        self.assertEqual(result.status, "pass")
        self.assertEqual(result.exit_code(), 0)
        self.assertEqual(result.exit_code(strict=True), 0)
        self.assertIn("ctxplane gate - **PASS**", render_markdown(result, root))

    def test_gate_can_use_a_manifest_outside_the_workspace(self) -> None:
        root = self.repo(CLEAN_REPO)
        manifest_path = root.parent / f"{root.name}.manifest.json"
        self.addCleanup(manifest_path.unlink, missing_ok=True)
        build_manifest(root).dump(manifest_path)
        result = run_gate(root, manifest_path=manifest_path)
        self.assertEqual(result.status, "pass")
        self.assertEqual(result.checks[0].status, "pass")

    def test_transcript_overrun_fails_gate(self) -> None:
        root = self.repo(CLEAN_REPO)
        build_manifest(root).dump(root / MANIFEST_NAME)
        path = write_transcript(root)
        result = run_gate(root, transcript_path=path, per_agent_limit=10)
        trace_check = [check for check in result.checks if check.name == "trace"][0]
        self.assertEqual(trace_check.status, "fail")
        self.assertEqual(result.exit_code(), 1)
        self.assertTrue(result.transcript_limits)

    def test_strict_turns_warnings_into_failure(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Follow the best practices.\n",
                "context.budget.json": CLEAN_REPO["context.budget.json"],
            }
        )
        build_manifest(root).dump(root / MANIFEST_NAME)
        lenient = run_gate(root)
        strict = run_gate(root, strict=True)
        self.assertEqual(lenient.status, "warn")
        self.assertEqual(lenient.exit_code(), 0)
        self.assertEqual(strict.status, "fail")
        self.assertEqual(strict.exit_code(strict=True), 1)

    def test_skipped_trace_check_is_reported(self) -> None:
        root = self.repo(CLEAN_REPO)
        result = run_gate(root)
        trace_check = [check for check in result.checks if check.name == "trace"][0]
        self.assertIn("skipped", trace_check.summary)


if __name__ == "__main__":
    unittest.main()
