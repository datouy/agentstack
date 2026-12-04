"""端到端：四次外部调用（假工具）+ 一个 run 目录 + 一个退出码。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import support

from agentstack.runner import StageError, _run_stage_tool
from agentstack.tools import LocatedTool, TOOLS


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.packages = support.make_fake_packages(self.root)
        self.workspace = support.write_workspace(self.root)
        self.env = support.fake_env(self.packages)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *extra: str, **env: str):
        args = ["run", "--dir", str(self.workspace), "--cassette",
                str(self.workspace / "fail.cassette.json"), *extra, "--", "python", "agent.py"]
        return support.run_cli(args, env=support.fake_env(self.packages, **env))

    def _session(self) -> dict:
        runs = list((self.workspace / ".agentstack" / "runs").iterdir())
        latest = max(runs, key=lambda path: path.stat().st_mtime_ns)
        return support.read_session(latest)

    def test_four_stages_are_recorded(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        session = self._session()
        self.assertEqual(set(session["stages"]), {"context", "replay", "observe", "gate"})
        self.assertEqual(session["stages"]["context"]["entries"], 3)
        self.assertEqual(session["stages"]["context"]["budget_tokens"], 48000)
        self.assertEqual(session["stages"]["replay"]["matched"], 2)
        self.assertEqual(session["stages"]["observe"]["files_added"], 1)
        self.assertEqual(session["verdict"]["status"], "pass")
        self.assertEqual(session["execution"]["mode"], "single-run")
        self.assertEqual(session["execution"]["agent_invocations"], 1)
        self.assertTrue(session["stages"]["replay"]["single_run"])
        self.assertTrue(session["stages"]["observe"]["single_run"])
        self.assertFalse(
            any("两次 agent" in item for item in session["consistency"]["warnings"])
        )

    def test_helper_timeout_is_attributed_to_its_stage(self) -> None:
        import sys

        tool = LocatedTool(
            spec=TOOLS["replaykit"],
            argv=[sys.executable, "-c", "import time; time.sleep(1)"],
            source="module",
        )
        with self.assertRaises(StageError) as raised:
            _run_stage_tool("replay", tool, [], timeout=0.05)
        self.assertEqual(raised.exception.stage, "replay")
        self.assertIn("超时", str(raised.exception))

    def test_single_run_forwards_copy_mode(self) -> None:
        result = self._run("--copy-mode", "copy")
        self.assertEqual(result.returncode, 0, result.stderr)
        copy = self._session()["stages"]["observe"]["workspace_copy"]
        self.assertEqual(copy["mode"], "copy")

    def test_context_cache_hits_and_invalidates_on_rule_change(self) -> None:
        first = self._run()
        self.assertEqual(first.returncode, 0, first.stderr)
        first_context = self._session()["stages"]["context"]
        self.assertFalse(first_context["cache"]["hit"])
        self.assertEqual(first_context["cache"]["rule_version"], "ctxplane-context-inputs@1")

        second = self._run()
        self.assertEqual(second.returncode, 0, second.stderr)
        second_context = self._session()["stages"]["context"]
        self.assertTrue(second_context["cache"]["hit"])
        self.assertEqual(second_context["entries"], 3)

        (self.workspace / "AGENTS.md").write_text(
            "- 用 2 个空格缩进。\n", encoding="utf-8"
        )
        third = self._run()
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertFalse(self._session()["stages"]["context"]["cache"]["hit"])

    def test_no_context_cache_forces_a_rescan(self) -> None:
        self._run()
        result = self._run("--no-context-cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        cache = self._session()["stages"]["context"]["cache"]
        self.assertFalse(cache["hit"])
        self.assertEqual(cache["reason"], "disabled")

    def test_failing_gate_gives_exit_code_1(self) -> None:
        result = self._run(FAKE_FAIL="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        session = self._session()
        self.assertEqual(session["verdict"]["status"], "fail")
        self.assertEqual(session["stages"]["gate"]["errors"], 1)

    def test_gate_markdown_may_start_with_an_html_marker(self) -> None:
        result = self._run(FAKE_FAIL="1", FAKE_GATE_MODE="commented-markdown")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self._session()["verdict"]["status"], "fail")

    def test_replay_drift_gives_exit_code_1(self) -> None:
        result = self._run("--no-observe", FAKE_UNMATCHED="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self._session()["stages"]["replay"]["status"], "drift")
        self.assertIn("未命中", " ".join(self._session()["consistency"]["warnings"]))

    def test_artifacts_are_registered(self) -> None:
        self._run()
        session = self._session()
        artifacts = session["artifacts"]
        for key in ("context_manifest", "conflicts", "replay_run", "plandiff", "gate_md", "gate_sarif"):
            self.assertIn(key, artifacts)
            self.assertTrue((Path(session["workspace"]) / ".agentstack" / "runs" / session["id"] / artifacts[key]).is_file(),
                            f"{key} 文件不存在: {artifacts[key]}")

    def test_session_json_has_schema_and_versions(self) -> None:
        self._run()
        session = self._session()
        self.assertEqual(session["schema"], "agentstack/session@1")
        self.assertEqual(session["versions"]["ctx"], "9.9.9")
        self.assertEqual(session["versions"]["replaykit"], "9.9.9")
        self.assertEqual(session["versions"]["drygate"], "9.9.9")
        self.assertIn("agentstack", session["versions"])

    def test_summary_markdown_is_written(self) -> None:
        self._run()
        session = self._session()
        summary = Path(session["workspace"]) / ".agentstack" / "runs" / session["id"] / "summary.md"
        text = summary.read_text(encoding="utf-8")
        self.assertIn("一次任务，三份证据", text)
        self.assertIn("## 这次不能信什么", text)

    def test_context_conflicts_are_written_even_though_lint_exits_1(self) -> None:
        self._run()
        session = self._session()
        conflicts = Path(session["workspace"]) / ".agentstack" / "runs" / session["id"] / "conflicts.txt"
        text = conflicts.read_text(encoding="utf-8")
        self.assertIn("CONFLICT_DIRECTIVE", text)
        self.assertEqual(session["stages"]["context"]["status"], "ok")

    def test_strict_context_turns_conflicts_into_exit_code_2(self) -> None:
        result = self._run("--strict-context")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self._session()["verdict"]["status"], "conflicts")

    def test_strict_coverage_fails_incomplete_network_observation(self) -> None:
        result = self._run("--strict-coverage")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self._session()["verdict"]["status"], "coverage")

    def test_skipping_replay_is_recorded_as_skipped(self) -> None:
        result = support.run_cli(
            ["run", "--dir", str(self.workspace), "--no-observe", "--no-replay", "--", "python", "agent.py"],
            env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._session()["stages"]["replay"]["status"], "skipped")

    def test_replay_only_keeps_single_invocation(self) -> None:
        result = self._run("--no-observe")
        self.assertEqual(result.returncode, 0, result.stderr)
        session = self._session()
        self.assertEqual(session["execution"]["mode"], "separate-runs")
        self.assertEqual(session["execution"]["agent_invocations"], 1)

    def test_missing_policy_is_a_usage_error(self) -> None:
        (self.workspace / "drygate.policy.json").unlink()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("策略文件不存在", result.stderr)
        self.assertIn("agentstack init", result.stderr)

    def test_missing_cassette_is_a_usage_error(self) -> None:
        (self.workspace / "fail.cassette.json").unlink()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("cassette 不存在", result.stderr)
        self.assertIn("agentstack capture", result.stderr)

    def test_missing_command_is_a_usage_error(self) -> None:
        result = support.run_cli(["run", "--dir", str(self.workspace)], env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("缺少 agent 命令", result.stderr)

    def test_failed_attempt_still_writes_session(self) -> None:
        """开跑前就失败也要留台账：一个空目录比一条失败记录更难排查。"""
        (self.workspace / "drygate.policy.json").unlink()
        self._run()
        session = self._session()
        self.assertEqual(session["stages"]["error"]["failed_stage"], "run")
        self.assertEqual(session["verdict"]["status"], "error")
        self.assertEqual(session["verdict"]["exit_code"], 2)

    def test_nothing_runs_when_validation_fails(self) -> None:
        """坏消息要在跑任何东西之前给：context 不该先跑一半。"""
        (self.workspace / "drygate.policy.json").unlink()
        self._run()
        self.assertNotIn("context", self._session()["stages"])

    def test_json_flag_prints_session(self) -> None:
        result = support.run_cli(
            ["run", "--dir", str(self.workspace), "--cassette",
             str(self.workspace / "fail.cassette.json"), "--json", "--", "python", "agent.py"],
            env=support.fake_env(self.packages, FAKE_FAIL="1"),
        )
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout[result.stdout.index("{"):])
        self.assertEqual(payload["schema"], "agentstack/session@1")

    def test_malformed_drygate_verdict_is_infrastructure_error(self) -> None:
        result = self._run(FAKE_GATE_MODE="bad-json")
        self.assertEqual(result.returncode, 2, result.stderr)
        session = self._session()
        self.assertEqual(session["verdict"]["status"], "error")
        self.assertEqual(session["stages"]["error"]["failed_stage"], "gate")

    def test_agent_nonzero_exit_is_not_reported_as_pass(self) -> None:
        result = self._run(FAKE_EXIT_CODE="7")
        self.assertEqual(result.returncode, 1, result.stderr)
        session = self._session()
        self.assertEqual(session["verdict"]["status"], "execution")
        self.assertEqual(session["execution"]["command_exit"], 7)
        self.assertEqual(session["execution"]["command_status"], "failed")
        self.assertEqual(session["stages"]["replay"]["assertion_gate"]["status"], "fail")

    def test_explicit_allowed_exit_code_is_honoured(self) -> None:
        result = self._run("--allow-exit-code", "7", FAKE_EXIT_CODE="7")
        self.assertEqual(result.returncode, 0, result.stderr)
        execution = self._session()["execution"]
        self.assertEqual(execution["allowed_exit_codes"], [0, 7])
        self.assertEqual(execution["command_status"], "ok")

    def test_replay_assertions_use_saved_run_without_a_second_execution(self) -> None:
        assertions = self.workspace / "replaykit.assertions.json"
        assertions.write_text(json.dumps({"must_call": ["missing"]}), encoding="utf-8")
        result = self._run()
        self.assertEqual(result.returncode, 1, result.stderr)
        session = self._session()
        self.assertEqual(session["verdict"]["status"], "replay_assertions")
        self.assertEqual(session["execution"]["agent_invocations"], 1)
        self.assertEqual(session["stages"]["replay"]["assertion_gate"]["failed_codes"], ["MUST_CALL"])

    def test_context_transcript_adds_runtime_evidence(self) -> None:
        transcript = self.workspace / "run.jsonl"
        transcript.write_text('{"type":"assistant"}\n', encoding="utf-8")
        result = self._run("--context-transcript", str(transcript))
        self.assertEqual(result.returncode, 0, result.stderr)
        context = self._session()["stages"]["context"]
        self.assertEqual(context["scope"], "declared-context-sources")
        self.assertEqual(context["runtime"]["evidence"], "transcript")
        self.assertEqual(context["runtime"]["status"], "pass")

    def test_context_gate_rejects_aggregate_status_mismatch(self) -> None:
        transcript = self.workspace / "run.jsonl"
        transcript.write_text('{"type":"assistant"}\n', encoding="utf-8")
        result = self._run(
            "--context-transcript", str(transcript),
            FAKE_CONTEXT_GATE_INCONSISTENT="1",
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self._session()["stages"]["error"]["failed_stage"], "context")

    def test_replay_gate_rejects_aggregate_verdict_mismatch(self) -> None:
        result = self._run("--no-observe", FAKE_REPLAY_GATE_INCONSISTENT="1")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self._session()["stages"]["error"]["failed_stage"], "replay")

    def test_verify_artifacts_detects_post_run_tampering(self) -> None:
        self._run()
        session = self._session()
        run_dir = self.workspace / ".agentstack" / "runs" / session["id"]
        plandiff = run_dir / session["artifacts"]["plandiff"]
        plandiff.write_text(plandiff.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        verify = support.run_cli(
            ["verify-artifacts", session["id"], "--dir", str(self.workspace)],
            env=self.env,
        )
        self.assertEqual(verify.returncode, 1, verify.stderr)
        self.assertIn("mismatched", verify.stdout)


if __name__ == "__main__":
    unittest.main()
