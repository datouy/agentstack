"""CLI 表面：doctor / list / diff / 用法错误 / --version。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import support

from agentstack import __version__


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.packages = support.make_fake_packages(self.root)
        self.workspace = support.write_workspace(self.root)
        self.env = support.fake_env(self.packages)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str, **env: str):
        return support.run_cli(list(args), env=support.fake_env(self.packages, **env))

    def _pipeline(self, **env: str):
        return self._run(
            "run", "--dir", str(self.workspace), "--cassette",
            str(self.workspace / "fail.cassette.json"), "--", "python", "agent.py", **env
        )

    def test_version(self) -> None:
        result = self._run("--version")
        self.assertEqual(result.returncode, 0)
        self.assertIn("agentstack", result.stdout)

    def test_no_subcommand_prints_help_and_exits_2(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage", result.stdout.lower())

    def test_unknown_subcommand_exits_2(self) -> None:
        result = self._run("nope")
        self.assertNotEqual(result.returncode, 0)

    def test_doctor_lists_three_tools(self) -> None:
        result = self._run("doctor", "--dir", str(self.workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("ctx", "replaykit", "drygate"):
            self.assertIn(name, result.stdout)
        self.assertIn("9.9.9", result.stdout)
        self.assertIn("policy", result.stdout)

    def test_list_shows_runs(self) -> None:
        self._pipeline()
        result = self._run("list", "--dir", str(self.workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("run id", result.stdout)
        self.assertIn("pass", result.stdout)

    def test_list_without_runs_is_not_an_error(self) -> None:
        result = self._run("list", "--dir", str(self.workspace))
        self.assertEqual(result.returncode, 0)
        self.assertIn("还没有 run", result.stdout)

    def test_diff_between_two_runs(self) -> None:
        self._pipeline()
        self._pipeline(FAKE_FAIL="1")
        runs = sorted((self.workspace / ".agentstack" / "runs").iterdir())
        result = self._run("diff", runs[0].name, runs[1].name, "--dir", str(self.workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gate.errors", result.stdout)
        self.assertIn("verdict", result.stdout)
        self.assertIn("项发生变化", result.stdout)

    def test_diff_with_unknown_run_exits_2(self) -> None:
        result = self._run("diff", "nope", "nope2", "--dir", str(self.workspace))
        self.assertEqual(result.returncode, 2)
        self.assertIn("找不到 run", result.stderr)


class InitAndCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.packages = support.make_fake_packages(self.root)
        self.env = support.fake_env(self.packages)
        self.workspace = self.root / "fresh"
        self.workspace.mkdir()
        (self.workspace / "agent.py").write_text("print('hi')\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str):
        return support.run_cli(list(args), env=self.env)

    def test_init_creates_policy_and_prints_next_steps(self) -> None:
        result = self._run("init", "--dir", str(self.workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.workspace / "drygate.policy.json").is_file())
        self.assertTrue((self.workspace / ".drygateignore").is_file())
        self.assertIn("agentstack capture", result.stdout)
        self.assertIn("agentstack run", result.stdout)

    def test_init_is_idempotent_and_refuses_to_overwrite(self) -> None:
        self._run("init", "--dir", str(self.workspace))
        again = self._run("init", "--dir", str(self.workspace))
        self.assertEqual(again.returncode, 2)
        self.assertIn("不覆盖", again.stdout)

    def test_init_adds_agentstack_to_gitignore(self) -> None:
        (self.workspace / ".git").mkdir()
        (self.workspace / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        self._run("init", "--dir", str(self.workspace))
        text = (self.workspace / ".gitignore").read_text(encoding="utf-8")
        self.assertIn(".agentstack/", text)
        self.assertIn("*.pyc", text)          # 用户原有内容不许丢
        self.assertEqual(text.count(".agentstack/"), 1)

    def test_init_github_actions_writes_copyable_workflow(self) -> None:
        result = self._run("init", "--dir", str(self.workspace), "--github-actions")
        self.assertEqual(result.returncode, 0, result.stderr)
        workflow = self.workspace / ".github" / "workflows" / "agentstack.yml"
        text = workflow.read_text(encoding="utf-8")
        self.assertIn(f"uses: datouy/agentstack@v{__version__}", text)
        self.assertIn("github/codeql-action/upload-sarif@v3", text)
        self.assertIn("steps.agentstack.outputs['gate-sarif']", text)
        self.assertIn("gh pr comment", text)

    def test_init_github_actions_refuses_to_overwrite_workflow(self) -> None:
        workflow = self.workspace / ".github" / "workflows" / "agentstack.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: mine\n", encoding="utf-8")
        result = self._run("init", "--dir", str(self.workspace), "--github-actions")
        self.assertEqual(result.returncode, 2)
        self.assertIn("工作流已存在", result.stderr)
        self.assertFalse((self.workspace / "drygate.policy.json").exists())
        self.assertEqual(workflow.read_text(encoding="utf-8"), "name: mine\n")

    def test_init_then_run_works_end_to_end(self) -> None:
        self._run("init", "--dir", str(self.workspace))
        result = self._run("run", "--dir", str(self.workspace), "--no-replay", "--", "python", "agent.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("observe", result.stdout)

    def test_capture_writes_default_cassette_under_agentstack(self) -> None:
        result = self._run("capture", "--dir", str(self.workspace), "--", "python", "agent.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        cassettes = list((self.workspace / ".agentstack" / "cassettes").glob("*.json"))
        self.assertEqual(len(cassettes), 1)
        self.assertIn("agentstack run", result.stdout)

    def test_capture_requires_a_command(self) -> None:
        result = self._run("capture", "--dir", str(self.workspace))
        self.assertEqual(result.returncode, 2)
        self.assertIn("缺少要录的命令", result.stderr)

    def test_capture_honours_explicit_out(self) -> None:
        result = self._run("capture", "--dir", str(self.workspace), "--out", "cassettes/x.json",
                           "--", "python", "agent.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.workspace / "cassettes" / "x.json").is_file())


if __name__ == "__main__":
    unittest.main()
