"""Baseline onboarding: observe without a formal policy, then suggest one."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import support


class BaselineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.packages = support.make_fake_packages(self.root)
        self.workspace = support.write_workspace(self.root)
        (self.workspace / "drygate.policy.json").unlink()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *extra: str):
        return support.run_cli(
            ["baseline", "--dir", str(self.workspace), "--quiet", *extra,
             "--", "python", "agent.py"],
            env=support.fake_env(self.packages),
        )

    def test_baseline_runs_without_formal_policy_and_emits_suggestions(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.workspace / "drygate.policy.json").exists())

        runs = sorted((self.workspace / ".agentstack" / "runs").iterdir())
        run_dir = runs[-1]
        session = json.loads((run_dir / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(session["stages"]["context"]["status"], "skipped")
        self.assertEqual(session["stages"]["replay"]["status"], "skipped")
        self.assertEqual(session["stages"]["observe"]["status"], "ok")
        self.assertEqual(session["stages"]["gate"]["status"], "skipped")
        self.assertIn("suggested_policy", session["artifacts"])
        self.assertIn("policy_evidence", session["artifacts"])

        policy_path = run_dir / session["artifacts"]["suggested_policy"]
        evidence_path = run_dir / session["artifacts"]["policy_evidence"]
        self.assertTrue(policy_path.is_file())
        self.assertTrue(evidence_path.is_file())
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertEqual(policy["allow_write"], ["a.txt", "b.txt"])
        self.assertEqual(policy["allow_hosts"], [])
        self.assertIn("**/.env", policy["deny_write"])

    def test_baseline_requires_command(self) -> None:
        result = support.run_cli(
            ["baseline", "--dir", str(self.workspace)],
            env=support.fake_env(self.packages),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("baseline 缺少 agent 命令", result.stderr)


if __name__ == "__main__":
    unittest.main()
