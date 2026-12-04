from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import support
from agentstack.policy_suggest import (
    EVIDENCE_SCHEMA,
    SuggestionError,
    suggest,
    write_suggestions,
)


class PolicySuggestionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()

    def _write_run(self, *, network_verified: bool = True) -> None:
        session = {
            "id": "20261204T000000Z-abcdef",
            "command": ["python", "agent.py"],
            "git": {"sha": "a" * 40, "short": "aaaaaaa", "branch": "main", "dirty": False},
        }
        plandiff = {
            "schema": "drygate/plandiff@1",
            "run": {"id": "drygate-run", "argv": ["python", "agent.py"]},
            "files": {
                "added": [{"path": "src/new.py"}],
                "modified": [{"path": "secrets/token.txt", "lines_added": 4, "lines_removed": 3}],
                "deleted": [],
            },
            "network": [
                {"kind": "http", "host": "api.example.com", "decision": "allow"},
                {"kind": "http", "host": "blocked.example.com", "decision": "deny"},
                {"kind": "connect", "host": "169.254.169.254", "decision": "deny"},
                {"kind": "connect", "host": "127.0.0.1"},
            ],
            "commands": [{"argv": ["git", "status"], "cwd": "/repo", "source": "shim"}],
            "tools": [
                {"tool": "write_file", "args": {"path": "src/new.py", "content": "x"}},
                {"tool": "lookup", "args": {"limit": 3, "enabled": True}},
            ],
            "cost": {
                "files_changed": 2,
                "new_files": 1,
                "diff_lines": 7,
                "commands": 1,
                "network_calls": 3,
                "tool_calls": 2,
            },
            "observations": {
                "limits": [],
                "coverage": {
                    "network_verified": network_verified,
                    "unobserved_runtimes": [] if network_verified else ["node"],
                },
            },
        }
        (self.run_dir / "session.json").write_text(json.dumps(session), encoding="utf-8")
        (self.run_dir / "plandiff.json").write_text(json.dumps(plandiff), encoding="utf-8")

    def test_generates_minimal_policy_and_separate_evidence(self) -> None:
        self._write_run()
        policy, evidence, _plandiff, _session = suggest(self.run_dir)
        self.assertEqual(policy["allow_write"], ["src/new.py"])
        self.assertIn("secrets/**", policy["deny_write"])
        self.assertEqual(policy["allow_hosts"], ["api.example.com"])
        self.assertEqual(policy["max_changed_files"], 2)
        self.assertEqual(policy["max_new_files"], 1)
        self.assertEqual(policy["max_diff_lines"], 7)
        self.assertEqual(policy["require_tool_schema"]["write_file"], {
            "content": "string",
            "path": "string",
        })
        self.assertEqual(policy["require_tool_schema"]["lookup"], {
            "enabled": "boolean",
            "limit": "integer",
        })
        self.assertEqual(evidence["schema"], EVIDENCE_SCHEMA)
        self.assertEqual(evidence["source"]["run_id"], "20261204T000000Z-abcdef")
        self.assertEqual(evidence["observed"]["commands"][0]["argv"], ["git", "status"])
        self.assertIn("blocked.example.com", evidence["observed"]["hosts"])
        self.assertEqual(evidence["observed"]["allowed_hosts"], ["api.example.com"])
        self.assertEqual(evidence["observed"]["withheld_hosts"], ["blocked.example.com"])
        self.assertIn("sensitive write", " ".join(evidence["warnings"]))

    def test_denied_network_attempts_are_evidence_not_permission(self) -> None:
        self._write_run()
        path = self.run_dir / "plandiff.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        for event in document["network"]:
            if event.get("host") != "127.0.0.1":
                event["decision"] = "deny"
        path.write_text(json.dumps(document), encoding="utf-8")

        policy, evidence, _plandiff, _session = suggest(self.run_dir)

        self.assertEqual(policy["allow_hosts"], [])
        self.assertEqual(evidence["observed"]["allowed_hosts"], [])
        self.assertIn("api.example.com", evidence["observed"]["withheld_hosts"])
        self.assertTrue(any("evidence only" in item for item in evidence["warnings"]))

    def test_incomplete_coverage_never_grants_hosts(self) -> None:
        self._write_run(network_verified=False)
        policy, evidence, _plandiff, _session = suggest(self.run_dir)
        self.assertEqual(policy["allow_hosts"], [])
        self.assertTrue(any("network_verified=false" in item for item in evidence["warnings"]))

    def test_glob_absolute_paths_and_wildcard_hosts_never_become_grants(self) -> None:
        self._write_run()
        path = self.run_dir / "plandiff.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["files"]["added"] = [{"path": "**"}, {"path": "/etc/passwd"}]
        document["network"] = [{"kind": "http", "host": "*", "decision": "allow"}]
        document["cost"] = {"diff_lines": 999999, "commands": 999999, "network_calls": 999999}
        path.write_text(json.dumps(document), encoding="utf-8")
        policy, _evidence, _plandiff, _session = suggest(self.run_dir)
        self.assertEqual(policy["allow_write"], [])
        self.assertEqual(policy["allow_hosts"], [])
        self.assertEqual(policy["max_diff_lines"], 7)
        self.assertEqual(policy["max_commands"], 1)
        self.assertEqual(policy["max_network_calls"], 1)

    def test_writer_refuses_existing_or_formal_policy(self) -> None:
        self._write_run()
        policy, evidence, _plandiff, _session = suggest(self.run_dir)
        with self.assertRaisesRegex(SuggestionError, "formal policy"):
            write_suggestions(
                policy,
                evidence,
                output=self.root / "drygate.policy.json",
                evidence_output=self.root / "drygate.policy.evidence.json",
            )
        existing = self.root / "suggested.json"
        existing.write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(SuggestionError, "refusing to overwrite"):
            write_suggestions(
                policy,
                evidence,
                output=existing,
                evidence_output=self.root / "suggested.evidence.json",
            )

    def test_cli_writes_both_files(self) -> None:
        self._write_run()
        output = self.root / "drygate.policy.suggested.json"
        result = support.run_cli([
            "policy",
            "suggest",
            "--from",
            str(self.run_dir),
            "--out",
            str(output),
            "--json",
        ], env=support.fake_env(self.root / "packages"))
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertTrue(output.is_file())
        self.assertTrue(Path(payload["evidence"]).is_file())


if __name__ == "__main__":
    unittest.main()
