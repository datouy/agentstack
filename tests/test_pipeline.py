"""端到端：四次外部调用（假工具）+ 一个 run 目录 + 一个退出码。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import support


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
        runs = sorted((self.workspace / ".agentstack" / "runs").iterdir())
        return support.read_session(runs[-1])

    def test_four_stages_are_recorded(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        session = self._session()
        self.assertEqual(set(session["stages"]), {"context", "replay", "observe", "gate"})
        self.assertEqual(session["stages"]["context"]["entries"], 3)
        self.assertEqual(session["stages"]["replay"]["matched"], 2)
        self.assertEqual(session["stages"]["observe"]["files_added"], 1)
        self.assertEqual(session["verdict"]["status"], "pass")

    def test_failing_gate_gives_exit_code_1(self) -> None:
        result = self._run(FAKE_FAIL="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        session = self._session()
        self.assertEqual(session["verdict"]["status"], "fail")
        self.assertEqual(session["stages"]["gate"]["errors"], 1)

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

    def test_skipping_replay_is_recorded_as_skipped(self) -> None:
        result = support.run_cli(
            ["run", "--dir", str(self.workspace), "--no-observe", "--no-replay", "--", "python", "agent.py"],
            env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._session()["stages"]["replay"]["status"], "skipped")

    def test_missing_policy_is_a_usage_error(self) -> None:
        (self.workspace / "drygate.policy.json").unlink()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("策略文件不存在", result.stderr)
        self.assertIn("as init", result.stderr)

    def test_missing_cassette_is_a_usage_error(self) -> None:
        (self.workspace / "fail.cassette.json").unlink()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("cassette 不存在", result.stderr)
        self.assertIn("as capture", result.stderr)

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


if __name__ == "__main__":
    unittest.main()
