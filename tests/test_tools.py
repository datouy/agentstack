"""工具定位：monorepo / PATH / 模块 三条路，以及都找不到时的明确报错。"""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import support  # noqa: F401  —— 把 src/ 放进 sys.path

from agentstack.tools import (
    TOOLS,
    ToolMissing,
    describe,
    locate,
    locate_all,
    packages_dir,
    probe_version,
    run_tool,
)


class MonorepoResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.packages = support.make_fake_packages(self.root)
        self._env = mock.patch.dict("os.environ", {"AGENTSTACK_PACKAGES": str(self.packages)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_packages_dir_honours_env(self) -> None:
        self.assertEqual(packages_dir(), self.packages)

    def test_locate_prefers_monorepo_src(self) -> None:
        tool = locate(TOOLS["ctx"])
        self.assertEqual(tool.source, "monorepo")
        self.assertEqual(tool.argv, [sys.executable, "-m", "ctxplane"])
        self.assertTrue(tool.pythonpath.endswith(str(Path("ctxplane") / "src")))

    def test_locate_all_returns_three(self) -> None:
        tools = locate_all()
        self.assertEqual(set(tools), {"ctx", "replaykit", "drygate"})
        self.assertTrue(all(tool.source == "monorepo" for tool in tools.values()))

    def test_probe_version_runs_the_tool(self) -> None:
        tool = locate(TOOLS["replaykit"])
        self.assertEqual(probe_version(tool), "9.9.9")

    def test_describe_mentions_source_and_path(self) -> None:
        text = describe(locate(TOOLS["drygate"]))
        self.assertIn("monorepo", text)
        self.assertIn("drygate", text)

    def test_run_tool_injects_pythonpath(self) -> None:
        tool = locate(TOOLS["ctx"])
        proc = run_tool(tool, ["build", "--out", str(self.root / "m.json"), "--format", "json"])
        self.assertEqual(proc.returncode, 0)
        self.assertIn("stats", proc.stdout)
        self.assertTrue((self.root / "m.json").is_file())


class MissingToolTests(unittest.TestCase):
    def test_missing_tool_explains_three_ways_to_fix(self) -> None:
        with mock.patch("agentstack.tools.packages_dir", return_value=None), \
                mock.patch("agentstack.tools.shutil.which", return_value=None), \
                mock.patch("agentstack.tools.importlib.util.find_spec", return_value=None):
            with self.assertRaises(ToolMissing) as caught:
                locate(TOOLS["ctx"])
        message = str(caught.exception)
        self.assertIn("pip install ctxplane", message)
        self.assertIn("AGENTSTACK_PACKAGES", message)

    def test_missing_tool_message_goes_to_stderr_in_cli(self) -> None:
        with mock.patch("agentstack.tools.packages_dir", return_value=None), \
                mock.patch("agentstack.tools.shutil.which", return_value=None), \
                mock.patch("agentstack.tools.importlib.util.find_spec", return_value=None):
            from agentstack.cli import main

            buffer = io.StringIO()
            with redirect_stderr(buffer):
                code = main(["doctor"])
        self.assertEqual(code, 2)
        self.assertIn("找不到 ctx", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
