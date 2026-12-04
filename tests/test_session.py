"""session.json 的读写、一致性告警、run 检索。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401

from agentstack import SESSION_SCHEMA
from agentstack.session import Session, find_runs, git_info, resolve_run


def _make_session(root: Path, **kwargs) -> Session:
    workspace = root / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    return Session.create(root / ".agentstack", workspace, ["python", "agent.py"], "测试任务")


class RoundTripTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_makes_run_directory(self) -> None:
        session = _make_session(self.root)
        self.assertTrue(session.directory.is_dir())
        self.assertTrue(session.id.endswith(session.directory.name))

    def test_write_and_load_roundtrip(self) -> None:
        session = _make_session(self.root)
        session.record("context", status="ok", entries=3)
        session.path("context.manifest.json").write_text("{}", encoding="utf-8")
        session.artifact("manifest", session.path("context.manifest.json"))
        session.finish(status="pass", exit_code=0, violations={"errors": 0})
        session.write()

        loaded = Session.load(session.directory)
        self.assertEqual(loaded.id, session.id)
        self.assertEqual(loaded.stages["context"]["entries"], 3)
        self.assertEqual(loaded.artifacts["manifest"], "context.manifest.json")
        self.assertEqual(loaded.verdict["status"], "pass")
        self.assertIn("manifest", loaded.artifact_integrity)
        self.assertEqual(loaded.verify_artifacts()["status"], "pass")

    def test_artifact_integrity_detects_tampering_and_missing_files(self) -> None:
        session = _make_session(self.root)
        artifact = session.path("verdict.json")
        artifact.write_text('{"schema": "test/verdict@1", "ok": true}', encoding="utf-8")
        session.artifact("verdict", artifact)
        self.assertEqual(session.verify_artifacts()["status"], "pass")
        artifact.write_text('{"schema": "test/verdict@1", "ok": false}', encoding="utf-8")
        result = session.verify_artifacts()
        self.assertEqual(result["status"], "fail")
        self.assertEqual(result["mismatched"][0]["reason"], "size")
        artifact.unlink()
        result = session.verify_artifacts()
        self.assertIn("verdict", result["missing"])

    def test_old_session_without_integrity_is_unverifiable(self) -> None:
        session = _make_session(self.root)
        payload = session.to_dict()
        payload.pop("artifact_integrity")
        self.assertEqual(Session.from_dict(payload, session.directory).verify_artifacts()["status"],
                         "unverifiable")

    def test_schema_is_written(self) -> None:
        session = _make_session(self.root)
        payload = json.loads(session.write().read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], SESSION_SCHEMA)
        self.assertNotIn("raw", payload)

    def test_unknown_schema_is_rejected(self) -> None:
        directory = self.root / "weird"
        directory.mkdir()
        (directory / "session.json").write_text('{"schema": "nope@9"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            Session.load(directory)


class ConsistencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dirty_workspace_and_copy_workdir_are_reported(self) -> None:
        session = _make_session(self.root)
        session.git = {"sha": "abc", "short": "abc", "branch": "main", "dirty": True}
        session.record("observe", status="ok")
        warnings = session.check_consistency(
            plandiff={"run": {"workdir_mode": "copy"},
                      "observations": {"coverage": {"network_verified": False,
                                                    "unobserved_runtimes": ["node"]}}}
        )
        joined = "\n".join(warnings)
        self.assertIn("未提交改动", joined)
        self.assertIn("临时副本", joined)
        self.assertIn("node", joined)

    def test_two_runs_note_only_when_both_ran(self) -> None:
        session = _make_session(self.root)
        session.record("replay", status="ok")
        session.record("observe", status="ok")
        session.check_consistency()
        self.assertTrue(any("两次 agent" in item for item in session.warnings))

        single = _make_session(self.root)
        single.record("observe", status="ok")
        single.check_consistency()
        self.assertTrue(any("没有「能不能复现」" in item for item in single.warnings))
        self.assertFalse(any("两次 agent" in item for item in single.warnings))

    def test_single_run_does_not_report_two_executions(self) -> None:
        session = _make_session(self.root)
        session.execution["mode"] = "single-run"
        session.record("replay", status="ok")
        session.record("observe", status="ok")
        session.check_consistency()
        session.finish(status="pass", exit_code=0)
        self.assertFalse(any("两次 agent" in item for item in session.warnings))
        self.assertEqual(session.execution["agent_invocations"], 1)

    def test_single_run_counts_drift_as_one_invocation(self) -> None:
        session = _make_session(self.root)
        session.execution["mode"] = "single-run"
        session.record("replay", status="drift")
        session.record("observe", status="ok")
        session.finish(status="drift", exit_code=1)
        self.assertEqual(session.execution["agent_invocations"], 1)

    def test_warnings_are_deduplicated(self) -> None:
        session = _make_session(self.root)
        session.warn("同一句话")
        session.warn("同一句话")
        self.assertEqual(session.warnings.count("同一句话"), 1)

    def test_git_info_outside_repo_is_none(self) -> None:
        info = git_info(self.root)
        self.assertIsNone(info["sha"])
        self.assertIsNone(info["dirty"])


class RunLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_find_runs_is_newest_first(self) -> None:
        first = _make_session(self.root)
        first.write()
        second = _make_session(self.root)
        second.write()
        runs = find_runs(self.root / ".agentstack")
        self.assertEqual(runs[0].name, second.id)
        self.assertEqual(runs[1].name, first.id)

    def test_resolve_by_prefix(self) -> None:
        session = _make_session(self.root)
        session.write()
        found = resolve_run(session.id[:10], self.root / ".agentstack")
        self.assertEqual(found.name, session.id)

    def test_unknown_run_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            resolve_run("nope", self.root / ".agentstack")


if __name__ == "__main__":
    unittest.main()
