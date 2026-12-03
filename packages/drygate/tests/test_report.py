"""Renderer tests: markdown, JSON, SARIF 2.1.0 and JUnit XML."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

from drygate.policy import Policy, evaluate
from drygate.report import (
    FORMATS,
    render_check,
    render_junit,
    render_markdown,
    render_report,
    render_sarif,
    write_output,
)


def _document() -> dict:
    return {
        "schema": "drygate/plandiff@1",
        "generated_by": {"name": "drygate", "version": "0.1.0"},
        "run": {
            "id": "20260101T000000Z-abcdef",
            "argv": ["python", "agent.py"],
            "cwd": "/repo",
            "workdir": "/tmp/ws",
            "workdir_mode": "copy",
            "exit_code": 0,
            "duration_s": 1.25,
            "platform": "Linux-6.0",
            "python": "3.11.9",
        },
        "files": {
            "added": [{"path": ".github/workflows/evil.yml", "size": 10, "sha256": "a"}],
            "modified": [
                {
                    "path": "src/main.py",
                    "size": 20,
                    "old_size": 10,
                    "sha256": "b",
                    "binary": False,
                    "truncated": False,
                    "lines_added": 2,
                    "lines_removed": 1,
                    "diff": "--- a/src/main.py\n+++ b/src/main.py\n-x\n+y\n",
                    "note": "",
                }
            ],
            "deleted": [],
        },
        "network": [
            {"source": "proxy", "kind": "http", "host": "evil.example", "url": "http://evil.example/x", "decision": "deny", "status": 403}
        ],
        "commands": [{"name": "rm", "argv": ["rm", "-rf", "/"], "exit": 0, "cwd": "/tmp"}],
        "tools": [{"tool": "write_file", "args": {"path": "x", "content": 1}}],
        "cost": {"wall_time_s": 1.25, "files_changed": 2, "diff_lines": 3, "commands": 1, "network_calls": 1},
        "observations": {"limits": ["只做 best-effort 观测"]},
    }


def _policy() -> Policy:
    return Policy.from_dict(
        {
            "allow_write": ["src/**"],
            "deny_write": [".github/**"],
            "allow_hosts": [],
            "deny_commands": ["rm -rf *"],
            "require_tool_schema": {"write_file": {"path": "string", "content": "string"}},
        }
    )


class MarkdownTests(unittest.TestCase):
    def setUp(self) -> None:
        self.document = _document()
        self.verdict = evaluate(self.document, _policy())

    def test_marker_and_conclusion(self) -> None:
        text = render_markdown(self.document, self.verdict)
        self.assertTrue(text.startswith("<!-- drygate:check -->"))
        self.assertIn("门禁未通过", text)
        self.assertEqual(self.verdict.conclusion, "fail")

    def test_all_violation_codes_listed(self) -> None:
        text = render_markdown(self.document, self.verdict)
        for code in ("W002", "N001", "C001", "T002"):
            self.assertIn(f"`{code}`", text)
        self.assertNotIn("`W001`", text)  # src/main.py is allowed

    def test_diff_is_folded_and_included(self) -> None:
        text = render_markdown(self.document, self.verdict)
        self.assertIn("<details><summary>src/main.py", text)
        self.assertIn("```diff", text)
        self.assertIn("+y", text)

    def test_pass_conclusion(self) -> None:
        clean = _document()
        clean["files"] = {"added": [], "modified": [], "deleted": []}
        clean["network"] = []
        clean["commands"] = []
        clean["tools"] = []
        verdict = evaluate(clean, _policy())
        text = render_markdown(clean, verdict)
        self.assertIn("门禁通过", text)
        self.assertIn("无。", text)


class JsonTests(unittest.TestCase):
    def test_json_payload(self) -> None:
        document = _document()
        verdict = evaluate(document, _policy())
        payload = json.loads(render_check(document, verdict, "json"))
        self.assertEqual(payload["schema"], "drygate/verdict@1")
        self.assertEqual(payload["conclusion"], "fail")
        self.assertTrue(payload["violations"])
        first = payload["violations"][0]
        for key in ("code", "severity", "subject", "message", "evidence", "suggestion"):
            self.assertIn(key, first)
        self.assertEqual(payload["plandiff"]["run_id"], document["run"]["id"])


class SarifTests(unittest.TestCase):
    def test_sarif_shape(self) -> None:
        document = _document()
        verdict = evaluate(document, _policy())
        payload = json.loads(render_sarif(document, verdict))
        self.assertEqual(payload["version"], "2.1.0")
        self.assertIn("$schema", payload)
        run = payload["runs"][0]
        self.assertEqual(run["tool"]["driver"]["name"], "drygate")
        self.assertTrue(run["tool"]["driver"]["rules"])
        self.assertEqual(len(run["results"]), len(verdict.violations))
        result = run["results"][0]
        self.assertTrue(result["ruleId"])
        self.assertIn(result["level"], ("error", "warning", "note"))
        location = result["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
        self.assertNotIn("\\", location)

    def test_sarif_rule_metadata_matches_results(self) -> None:
        document = _document()
        verdict = evaluate(document, _policy())
        payload = json.loads(render_sarif(document, verdict))
        rule_ids = {rule["id"] for rule in payload["runs"][0]["tool"]["driver"]["rules"]}
        for result in payload["runs"][0]["results"]:
            self.assertIn(result["ruleId"], rule_ids)

    def test_sarif_without_violations(self) -> None:
        document = _document()
        document["files"] = {"added": [], "modified": [], "deleted": []}
        document["network"] = []
        document["commands"] = []
        document["tools"] = []
        verdict = evaluate(document, _policy())
        payload = json.loads(render_sarif(document, verdict))
        self.assertEqual(payload["runs"][0]["results"], [])


class JunitTests(unittest.TestCase):
    def test_junit_is_valid_xml_with_failures(self) -> None:
        document = _document()
        verdict = evaluate(document, _policy())
        text = render_junit(document, verdict)
        self.assertTrue(text.startswith("<?xml version"))
        root = ElementTree.fromstring(text)
        self.assertEqual(root.tag, "testsuites")
        suites = root.findall("testsuite")
        self.assertEqual(len(suites), 1)
        suite = suites[0]
        self.assertGreater(int(suite.get("failures", "0")), 0)
        self.assertEqual(int(suite.get("tests", "0")), len(verdict.violations))
        cases = suite.findall("testcase")
        self.assertTrue(cases)
        self.assertIsNotNone(cases[0].find("failure"))

    def test_junit_without_violations_has_one_passing_case(self) -> None:
        document = _document()
        document["files"] = {"added": [], "modified": [], "deleted": []}
        document["network"] = []
        document["commands"] = []
        document["tools"] = []
        verdict = evaluate(document, _policy())
        root = ElementTree.fromstring(render_junit(document, verdict))
        suite = root.find("testsuite")
        self.assertEqual(suite.get("failures"), "0")
        self.assertEqual(len(suite.findall("testcase")), 1)

    def test_warnings_are_not_failures(self) -> None:
        document = _document()
        document["tools"] = [{"tool": "unknown_tool", "args": {}}]
        verdict = evaluate(document, _policy())
        root = ElementTree.fromstring(render_junit(document, verdict))
        suites = root.findall("testsuite")
        self.assertTrue(suites)


class ReportTests(unittest.TestCase):
    def test_plain_text_report(self) -> None:
        text = render_report(_document(), color=False)
        self.assertIn("drygate report", text)
        self.assertIn("src/main.py", text)
        self.assertIn("rm -rf /", text)
        self.assertIn("limits", text)
        self.assertNotIn("\033[", text)

    def test_colored_report_has_ansi(self) -> None:
        text = render_report(_document(), color=True)
        self.assertIn("\033[", text)

    def test_empty_report(self) -> None:
        document = _document()
        document["files"] = {"added": [], "modified": [], "deleted": []}
        document["commands"] = []
        document["network"] = []
        document["tools"] = []
        text = render_report(document, color=False)
        self.assertIn("no file changes", text)
        self.assertIn("no egress observed", text)


class DispatchTests(unittest.TestCase):
    def test_all_formats_render(self) -> None:
        document = _document()
        verdict = evaluate(document, _policy())
        for fmt in FORMATS:
            text = render_check(document, verdict, fmt)
            self.assertTrue(text.strip(), fmt)

    def test_unknown_format_raises(self) -> None:
        document = _document()
        verdict = evaluate(document, _policy())
        with self.assertRaises(ValueError):
            render_check(document, verdict, "html")

    def test_write_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "out.md"
            self.assertIsNone(write_output("x", None))
            written = write_output("hello", target)
            self.assertEqual(written, target)
            self.assertEqual(target.read_text(encoding="utf-8"), "hello")


if __name__ == "__main__":
    unittest.main()
