"""Smoke tests for demo-repo."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.app import main  # noqa: E402


class AppTest(unittest.TestCase):
    def test_main_greets(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = main(["ctxplane"])
        self.assertEqual(code, 0)
        self.assertIn("hello ctxplane", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
