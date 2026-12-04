"""语义 diff 与 CI 门禁。"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from support import make_cassette, write_mini_agent

from replaykit.cassette import build_cassette, save_cassette
from replaykit.diff import diff_events, flatten_deltas
from replaykit.gate import (
    DEFAULT_ASSERTIONS,
    evaluate,
    glob_match,
    load_assertions,
    render,
)
from replaykit.runner import load_run_result, run_agent
from replaykit.schema import E_LLM, E_TOOL


def llm_event(content: str = "ok", tool: str | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool:
        message["tool_calls"] = [{"function": {"name": tool, "arguments": '{"path": "a.py"}'}}]
    return {
        "event": E_LLM,
        "provider": "openai",
        "request": {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        "response": {"status": 200, "body": {"choices": [{"message": message,
                                                          "finish_reason": "stop"}]}},
    }


def tool_event(name: str = "write_file", path: str = "a.py") -> dict:
    return {"event": E_TOOL, "name": name, "arguments": {"path": path},
            "result": {"ok": True}}


class DiffTest(unittest.TestCase):
    def test_identical_ignores_volatile_fields(self) -> None:
        a = [llm_event("ok"), tool_event()]
        b = [json.loads(json.dumps(llm_event("ok"))), tool_event()]
        b[0]["response"]["body"]["usage"] = {"total_tokens": 99}
        b[0]["meta"] = {"latency_ms": 1234}
        result = diff_events(a, b)
        self.assertTrue(result.identical)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("语义上等价", result.render_text())

    def test_field_delta_found_at_right_index(self) -> None:
        a = [llm_event("ok"), tool_event(path="src/a.py"), llm_event("done")]
        b = [llm_event("ok"), tool_event(path="a.py"), llm_event("done")]
        result = diff_events(a, b)
        self.assertFalse(result.identical)
        self.assertEqual(result.first.index, 2)
        self.assertEqual(result.first.reason, "field_delta")
        self.assertEqual(result.first.llm_step, 1)
        self.assertEqual([d.path for d in result.first.deltas], ["$.arguments.path"])

    def test_extra_step_is_not_a_full_red_line(self) -> None:
        a = [llm_event("a"), llm_event("b")]
        b = [llm_event("a"), tool_event(), llm_event("b")]
        result = diff_events(a, b)
        self.assertEqual(result.first.index, 2)
        self.assertEqual(result.first.reason, "extra_in_b")
        # 后面的 llm 事件仍然对齐
        self.assertEqual(result.b_len, 3)

    def test_missing_step(self) -> None:
        a = [llm_event("a"), tool_event(), llm_event("b")]
        b = [llm_event("a"), llm_event("b")]
        result = diff_events(a, b)
        self.assertEqual(result.first.reason, "missing_in_b")
        self.assertEqual(result.first.index, 2)

    def test_markdown_report_mentions_first_divergence(self) -> None:
        result = diff_events([llm_event("a")], [llm_event("b")])
        md = result.render_markdown()
        self.assertIn("首个分歧", md)
        self.assertIn("state_hash", md)

    def test_flatten_deltas_paths(self) -> None:
        deltas = flatten_deltas({"a": {"b": [1, 2]}}, {"a": {"b": [1, 3]}})
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0].path, "$.a.b[1]")


class GlobTest(unittest.TestCase):
    def test_star_does_not_cross_directory(self) -> None:
        self.assertTrue(glob_match("src/*.py", "src/a.py"))
        self.assertFalse(glob_match("src/*.py", "src/deep/a.py"))

    def test_double_star_crosses(self) -> None:
        self.assertTrue(glob_match("**/*.py", "a/b/c.py"))
        self.assertTrue(glob_match("src/**", "src/a/b.py"))

    def test_basename_pattern_matches_any_depth(self) -> None:
        self.assertTrue(glob_match("*.pem", "keys/server.pem"))
        self.assertTrue(glob_match("upload.py", "src/upload.py"))

    def test_anchored_pattern_only_matches_root(self) -> None:
        self.assertTrue(glob_match("/upload.py", "upload.py"))
        self.assertFalse(glob_match("/upload.py", "src/upload.py"))

    def test_windows_separators_normalized(self) -> None:
        self.assertTrue(glob_match("src/*.py", "src\\a.py"))
        self.assertTrue(glob_match("/upload.py", ".\\upload.py"))


class AssertionsTest(unittest.TestCase):
    def test_unknown_key_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.json"
            path.write_text(json.dumps({"max_stpe": 3}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_assertions(path)

    def test_defaults_loaded_when_missing(self) -> None:
        data = load_assertions(None)
        self.assertEqual(set(data), set(DEFAULT_ASSERTIONS))


class GateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="replaykit-gate-"))
        self.cassette = make_cassette(content="gate reply")
        self.agent = write_mini_agent(self.tmp)

    def _run(self, name: str = "run", **kwargs):
        return run_agent(
            self.cassette,
            [__import__("sys").executable, str(self.agent)],
            cwd=self.tmp,
            run_dir=self.tmp / name,
            timeout=60,
            **kwargs,
        )

    def test_all_checks_pass(self) -> None:
        result = self._run()
        gate = evaluate(result, self.cassette, {"max_steps": 3, "max_unmatched": 0})
        self.assertTrue(gate.passed, [c.message for c in gate.failed])
        self.assertEqual(gate.exit_code, 0)
        self.assertIn("PASS", gate.run and render(gate, "text"))

    def test_budget_failure(self) -> None:
        result = self._run("run2")
        gate = evaluate(result, self.cassette, {"max_steps": 0, "max_tool_calls": 0})
        # max_steps=0 表示不限制，所以这里应通过
        self.assertTrue(gate.passed)
        gate2 = evaluate(result, self.cassette, {"must_call": ["nope"]})
        self.assertFalse(gate2.passed)
        self.assertEqual(gate2.exit_code, 1)

    def test_baseline_divergence(self) -> None:
        good = self._run("good")
        import shutil

        baseline = self.tmp / "baseline.jsonl"
        shutil.copy2(good.egress_path, baseline)
        bad_cassette = make_cassette(content="不同的回答")
        bad = run_agent(
            bad_cassette,
            [__import__("sys").executable, str(self.agent)],
            cwd=self.tmp,
            run_dir=self.tmp / "bad",
            env_extra={"MINI_PROMPT": "hi"},
            timeout=60,
        )
        gate = evaluate(bad, bad_cassette,
                        {"baseline": str(baseline), "max_divergence_seq": 0})
        self.assertFalse(gate.passed)
        self.assertTrue(any(c.code == "BASELINE_DIVERGENCE" and not c.ok for c in gate.checks))
        self.assertIsNotNone(gate.diff)

    def test_sarif_is_valid_json(self) -> None:
        gate = evaluate(self._run("r3"), self.cassette, {"must_call": ["x"]})
        payload = json.loads(render(gate, "sarif"))
        self.assertEqual(payload["version"], "2.1.0")
        self.assertEqual(payload["runs"][0]["tool"]["driver"]["name"], "replaykit")
        self.assertTrue(payload["runs"][0]["results"])

    def test_junit_is_valid_xml(self) -> None:
        gate = evaluate(self._run("r4"), self.cassette, {"must_call": ["x"]})
        root = ET.fromstring(render(gate, "junit"))
        self.assertEqual(root.tag, "testsuite")
        self.assertGreater(int(root.attrib["tests"]), 0)
        self.assertGreater(int(root.attrib["failures"]), 0)

    def test_unknown_format_raises(self) -> None:
        gate = evaluate(self._run("r5"), self.cassette, {})
        with self.assertRaises(ValueError):
            render(gate, "html")

    def test_run_dir_reconstructs_saved_evidence_without_rerunning(self) -> None:
        original = self._run("saved")
        loaded = load_run_result(original.run_dir)
        self.assertEqual(loaded.exit_code, original.exit_code)
        self.assertEqual(loaded.egress, original.egress)
        self.assertEqual(loaded.unmatched, original.unmatched)
        self.assertEqual(loaded.run_json, original.run_json)

        from replaykit.cli import EXIT_OK, main

        cassette_path = save_cassette(self.cassette, self.tmp / "saved.cassette.json")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main([
                "gate", "--cassette", str(cassette_path),
                "--run-dir", str(original.run_dir), "--format", "json",
            ])
        self.assertEqual(code, EXIT_OK, stderr.getvalue())
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["schema"], "replaykit/gate@1")
        self.assertTrue(payload["passed"])

    def test_run_dir_gate_detects_nonzero_agent_exit(self) -> None:
        result = run_agent(
            self.cassette,
            [__import__("sys").executable, "-c", "raise SystemExit(7)"],
            cwd=self.tmp,
            run_dir=self.tmp / "exit7",
            timeout=60,
        )
        loaded = load_run_result(result.run_dir)
        gate = evaluate(loaded, self.cassette, load_assertions(None))
        self.assertFalse(gate.passed)
        self.assertTrue(any(c.code == "EXIT_CODE" and not c.ok for c in gate.checks))

    def test_require_offline_is_enforced(self) -> None:
        result = self._run("offline-required")
        result.run_json["offline"] = False
        gate = evaluate(result, self.cassette, load_assertions(None))
        self.assertFalse(gate.passed)
        self.assertTrue(
            any(c.code == "OFFLINE_REQUIRED" and not c.ok for c in gate.checks)
        )

    def test_require_offline_can_be_disabled_explicitly(self) -> None:
        result = self._run("offline-disabled")
        result.run_json["offline"] = False
        gate = evaluate(result, self.cassette, {"require_offline": False})
        self.assertTrue(gate.passed)
        self.assertFalse(any(c.code == "OFFLINE_REQUIRED" for c in gate.checks))

    def test_run_dir_rejects_tampered_jsonl(self) -> None:
        result = self._run("tampered")
        result.egress_path.write_text("{broken\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_run_result(result.run_dir)


if __name__ == "__main__":
    unittest.main()
