"""非 Python 的两块短板：Node 硬断网 + 工具事件上报。"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path

from support import make_cassette

from replaykit.runner import run_agent
from replaykit.sandbox import GuardConfig, Sandbox
from replaykit.server import OfflineModelServer

NODE = shutil.which("node")


@unittest.skipUnless(NODE, "需要 Node.js（>=18.19 才支持 NODE_OPTIONS=--import）")
class NodeGuardTest(unittest.TestCase):
    def test_guard_is_armed_and_blocks_external_fetch(self) -> None:
        sandbox = Sandbox.create(config=GuardConfig(mode="enforce"))
        self.assertIn("node:guard.mjs", sandbox.armed_guards())
        code = (
            'fetch("http://example.com/whatever")'
            '  .then(() => console.log("allowed"))'
            '  .catch((e) => console.log("blocked", (e.cause && e.cause.code) || e.code || e.name));'
        )
        completed = subprocess.run(
            [NODE, "-e", code], env=sandbox.env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        self.assertIn("blocked", completed.stdout, completed.stderr)
        blocked = sandbox.blocked()
        self.assertTrue(blocked, "应记录被拦截的域名")
        self.assertEqual(blocked[0].get("runtime"), "node")

    def test_guard_allows_loopback(self) -> None:
        cassette = make_cassette()
        server = OfflineModelServer(cassette, port=0).start()
        self.addCleanup(server.stop)
        sandbox = Sandbox.create(config=GuardConfig(mode="enforce"))
        code = (
            f'fetch("{server.base_url}/healthz")'
            "  .then((r) => r.text())"
            '  .then((t) => console.log("ok", t.length > 0))'
            '  .catch((e) => console.log("blocked", e.name));'
        )
        completed = subprocess.run(
            [NODE, "-e", code], env=sandbox.env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        self.assertIn("ok true", completed.stdout, completed.stderr)
        self.assertEqual(sandbox.blocked(), [])


class LocalEventEndpointTest(unittest.TestCase):
    def test_posted_events_land_in_egress_order(self) -> None:
        cassette = make_cassette()
        tmp = Path(tempfile.mkdtemp(prefix="replaykit-events-"))
        sink = tmp / "egress.jsonl"
        sink.write_text("", encoding="utf-8")
        server = OfflineModelServer(cassette, port=0, sink=sink).start()
        self.addCleanup(server.stop)

        payload = json.dumps({
            "events": [
                {"event": "tool.call", "name": "write_file",
                 "arguments": {"path": "src/a.py"}, "result": {"ok": True}},
                {"event": "file.write", "path": "src/a.py", "op": "write", "sha": "abc"},
            ]
        }).encode()
        request = urllib.request.Request(
            f"{server.base_url}/__replaykit/events", data=payload,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.load(response)
        self.assertEqual(response.status, 202)
        self.assertEqual(body["accepted"], 2)

        kinds = [json.loads(line)["event"] for line in
                 sink.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(kinds, ["tool.call", "file.write"])

    def test_node_agent_reports_tool_events(self) -> None:
        """Node agent 的 tool.call 与 llm.call 必须落在同一条 egress 上。"""
        project = Path(__file__).resolve().parents[1]
        node_agent = project / "examples" / "node-agent" / "agent.mjs"
        if not NODE or not node_agent.exists():
            self.skipTest("需要 Node.js 与 examples/node-agent")
        from replaykit.cassette import load_cassette

        cassette = load_cassette(project / "examples" / "demo" / "demo.cassette.json")
        run = run_agent(
            cassette,
            [NODE, str(node_agent)],
            cwd=project / "examples" / "demo" / "workspace",
            isolate=True,
            run_dir=Path(tempfile.mkdtemp(prefix="replaykit-node-events-")) / "run",
            timeout=120,
        )
        self.assertEqual(run.unmatched, [])
        kinds = [e.get("event") for e in run.egress]
        self.assertIn("tool.call", kinds)
        self.assertIn("file.write", kinds)
        self.assertLess(kinds.index("llm.call"), kinds.index("tool.call"))
        self.assertEqual(run.run_json["guards"], ["python:sitecustomize", "node:guard.mjs"])


if __name__ == "__main__":
    unittest.main()
