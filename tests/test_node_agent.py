"""跨语言：同一份 cassette，Node 侧也要能命中。

这是 replaykit 与「Python-only fixture 库」的分水岭：cassette 只描述 HTTP 上发生了什么，
所以录制在 Python、回放在 Node 是同一个断言。
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from support import SRC  # noqa: F401  (注入 sys.path)

from replaykit.cassette import load_cassette
from replaykit.runner import run_agent

PROJECT = Path(__file__).resolve().parents[1]
DEMO = PROJECT / "examples" / "demo"
NODE_AGENT = PROJECT / "examples" / "node-agent" / "agent.mjs"
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "需要 Node.js（>=18 才有全局 fetch）")
class NodeAgentTest(unittest.TestCase):
    def test_node_replays_python_recorded_cassette(self) -> None:
        cassette = load_cassette(DEMO / "demo.cassette.json")
        run_dir = Path(tempfile.mkdtemp(prefix="replaykit-node-")) / "run"
        result = run_agent(
            cassette,
            [NODE, str(NODE_AGENT)],
            cwd=DEMO / "workspace",
            isolate=True,
            run_dir=run_dir,
            timeout=120,
        )
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.unmatched, [], "Node 侧发出去的请求必须命中同一份 cassette")
        self.assertGreaterEqual(result.matched, 2)
        self.assertIn("同一份 cassette，Node 侧回放命中", result.stdout)


if __name__ == "__main__":
    unittest.main()
