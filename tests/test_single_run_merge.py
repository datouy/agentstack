from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401 - puts src/ on sys.path
from agentstack.runner import _merge_single_run
from agentstack.session import Session


class SingleRunMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.session = Session(
            id="run-1",
            directory=self.root / "run",
            workspace=self.root / "workspace",
            command=["python", "agent.py"],
        )
        self.session.directory.mkdir()
        self.replay = self.session.directory / "replay"
        self.replay.mkdir()
        (self.replay / "egress.jsonl").write_text("", encoding="utf-8")

    def _write_plandiff(self) -> None:
        payload = {
            "run": {"id": "pl-1"},
            "files": {"added": [], "modified": [], "deleted": []},
            "network": [],
            "commands": [],
            "tools": [],
            "cost": {},
            "observations": {
                "coverage": {
                    "runtimes": [
                        {"runtime": "node", "observed": "none", "commands": 1},
                        {"runtime": "python", "observed": "socket-hook+proxy", "commands": 1},
                    ],
                    "unobserved_runtimes": ["node"],
                    "network_sources": ["proxy"],
                    "network_verified": False,
                    "note": "stale",
                },
            },
        }
        self.session.path("plandiff.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_node_guard_updates_runtime_and_note_together(self) -> None:
        self._write_plandiff()
        merged = _merge_single_run(
            self.session,
            {"guards": ["python:sitecustomize", "node:guard.mjs"]},
            self.replay,
        )
        coverage = merged["observations"]["coverage"]
        self.assertEqual(coverage["unobserved_runtimes"], [])
        self.assertTrue(coverage["network_verified"])
        node = next(item for item in coverage["runtimes"] if item["runtime"] == "node")
        self.assertEqual(node["observed"], "node-guard+offline-proxy")
        self.assertNotIn("存在未挂钩", coverage["note"])

    def test_missing_node_guard_keeps_incomplete_coverage(self) -> None:
        self._write_plandiff()
        merged = _merge_single_run(
            self.session,
            {"guards": ["python:sitecustomize"]},
            self.replay,
        )
        coverage = merged["observations"]["coverage"]
        self.assertEqual(coverage["unobserved_runtimes"], ["node"])
        self.assertFalse(coverage["network_verified"])
        self.assertIn("存在未挂钩", coverage["note"])

    def test_two_different_urls_on_same_host_are_both_counted(self) -> None:
        self._write_plandiff()
        (self.replay / "egress.jsonl").write_text(
            "\n".join(json.dumps(item) for item in [
                {"event": "http.call", "url": "https://api.example/a"},
                {"event": "http.call", "url": "https://api.example/b"},
            ]) + "\n",
            encoding="utf-8",
        )
        merged = _merge_single_run(self.session, {}, self.replay)
        self.assertEqual(len(merged["network"]), 2)
        self.assertEqual(merged["cost"]["network_calls"], 2)

    def test_overlapping_network_event_preserves_multiplicity(self) -> None:
        self._write_plandiff()
        document = json.loads(self.session.path("plandiff.json").read_text(encoding="utf-8"))
        document["network"] = [{
            "kind": "http", "host": "api.example", "url": "https://api.example/a"
        }]
        self.session.path("plandiff.json").write_text(json.dumps(document), encoding="utf-8")
        (self.replay / "egress.jsonl").write_text(
            "\n".join(json.dumps(item) for item in [
                {"event": "http.call", "url": "https://api.example/a"},
                {"event": "http.call", "url": "https://api.example/a"},
            ]) + "\n",
            encoding="utf-8",
        )
        merged = _merge_single_run(self.session, {}, self.replay)
        self.assertEqual(len(merged["network"]), 2)
        self.assertEqual(merged["cost"]["network_calls"], 2)


if __name__ == "__main__":
    unittest.main()
