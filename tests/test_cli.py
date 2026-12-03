"""CLI 表面：doctor / list / diff / 用法错误 / --version。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import support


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


if __name__ == "__main__":
    unittest.main()
