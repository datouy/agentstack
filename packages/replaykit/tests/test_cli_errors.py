"""CLI 边界：用户错误给一行话 + 退出码 2，--debug 才吐 traceback。

第一印象就差在这些地方：``replaykit run --cassette nope.json`` 曾经直接抛
``FileNotFoundError`` traceback，而同项目的 ``bisect`` 却是友好报错。
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401  —— 把 src/ 放进 sys.path（与其他测试一致）
from replaykit.cli import main
from replaykit.runner import normalize_command


class NormalizeCommandTests(unittest.TestCase):
    """`-- python agent.py` 不该由 PATH 决定跑哪个解释器。"""

    def test_bare_python_becomes_current_interpreter(self) -> None:
        self.assertEqual(normalize_command(["python", "agent.py"]), [sys.executable, "agent.py"])
        self.assertEqual(normalize_command(["python3", "-m", "pkg"]), [sys.executable, "-m", "pkg"])

    def test_windows_launcher_name_is_recognized(self) -> None:
        self.assertEqual(normalize_command(["PY.EXE", "agent.py"]), [sys.executable, "agent.py"])

    def test_explicit_path_is_left_alone(self) -> None:
        """用户显式写了别的解释器就照他说的跑。"""
        argv = [os.path.join(os.sep, "opt", "venv", "bin", "python"), "agent.py"]
        self.assertEqual(normalize_command(argv), argv)

    def test_non_python_command_is_untouched(self) -> None:
        self.assertEqual(normalize_command(["node", "agent.mjs"]), ["node", "agent.mjs"])
        self.assertEqual(normalize_command([]), [])


class CliErrorBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        os.chdir(self._tmp.name)

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_missing_cassette_is_a_one_line_error(self) -> None:
        code, out, err = self._run(["run", "--cassette", "nope.json", "--", "python", "-c", "pass"])
        self.assertEqual(code, 2)
        self.assertIn("找不到文件", err)
        self.assertNotIn("Traceback", err + out)
        self.assertIn("replaykit validate", err)

    def test_debug_flag_reraises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            main(["--debug", "run", "--cassette", "nope.json", "--", "python", "-c", "pass"])

    def test_invalid_cassette_json_does_not_print_a_traceback(self) -> None:
        """validate 的语义是「报告产物是否有效」：坏文件 → 退出码 1 + 一行 FAIL，不是 traceback。"""
        Path("broken.json").write_text("{not json", encoding="utf-8")
        code, out, err = self._run(["validate", "broken.json"])
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)
        self.assertNotIn("Traceback", err + out)


if __name__ == "__main__":
    unittest.main()
