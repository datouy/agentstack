"""CLI 边界：可预期的错误一行话 + 退出码 2，--debug 才吐 traceback。"""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from ctxplane import cli


class DebugFlagTests(unittest.TestCase):
    def test_parser_accepts_debug(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["--debug", "build"])
        self.assertTrue(args.debug)
        self.assertFalse(parser.parse_args(["build"]).debug)


class ErrorBoundaryTests(unittest.TestCase):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_unexpected_error_is_reported_without_traceback(self) -> None:
        with mock.patch.object(cli, "cmd_build", side_effect=RuntimeError("boom")):
            code, out, err = self._run(["build"])
        self.assertEqual(code, 2)
        self.assertIn("internal error", err)
        self.assertIn("--debug", err)
        self.assertNotIn("Traceback", err + out)

    def test_debug_flag_reraises(self) -> None:
        with mock.patch.object(cli, "cmd_build", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cli.main(["--debug", "build"])

    def test_missing_path_is_reported_as_not_found(self) -> None:
        with mock.patch.object(cli, "cmd_build", side_effect=FileNotFoundError(2, "nope", "missing.json")):
            code, out, err = self._run(["build"])
        self.assertEqual(code, 2)
        self.assertIn("找不到文件", err)
        self.assertNotIn("Traceback", err + out)


if __name__ == "__main__":
    unittest.main()
