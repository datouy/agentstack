"""Shim generation tests, including the anti-recursion guarantees."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from drygate.shims import (
    SHIM_NAMES,
    ShimError,
    check_no_recursion,
    generate_shims,
    resolve_real_executable,
    shim_path_for,
)

IS_WINDOWS = os.name == "nt"


class ShimGenerationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="drygate-shims-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.shim_dir = self.root / "shim"
        self.cmdlog = self.root / "cmdlog.jsonl"

    def test_wrapper_exists_for_every_name(self) -> None:
        resolved = generate_shims(self.shim_dir, self.cmdlog)
        self.assertEqual(set(resolved), set(SHIM_NAMES))
        for name in SHIM_NAMES:
            target = shim_path_for(self.shim_dir, name)
            self.assertTrue(target.is_file(), f"missing wrapper for {name}")

    def test_wrapper_content_points_at_launcher_and_log(self) -> None:
        generate_shims(self.shim_dir, self.cmdlog, names=["git"])
        content = shim_path_for(self.shim_dir, "git").read_text(encoding="utf-8")
        self.assertIn("shim_launcher.py", content)
        self.assertIn(str(self.cmdlog), content)
        self.assertIn("git", content)
        if IS_WINDOWS:
            self.assertTrue(content.startswith("@echo off"))
            self.assertIn("%*", content)
        else:
            self.assertTrue(content.startswith("#!/bin/sh"))
            self.assertIn('"$@"', content)

    def test_posix_wrapper_is_executable(self) -> None:
        generate_shims(self.shim_dir, self.cmdlog, names=["git"])
        target = shim_path_for(self.shim_dir, "git")
        if IS_WINDOWS:
            self.skipTest("executable bit is POSIX only")
        self.assertTrue(os.access(target, os.X_OK))

    def test_real_executable_never_inside_shim_dir(self) -> None:
        resolved = generate_shims(self.shim_dir, self.cmdlog)
        problems = check_no_recursion(self.shim_dir, resolved=resolved)
        self.assertEqual(problems, [])
        for name, real in resolved.items():
            if real is None:
                continue
            self.assertNotIn(str(self.shim_dir.resolve()), str(Path(real).resolve()), name)

    def test_check_no_recursion_detects_missing_wrapper(self) -> None:
        generate_shims(self.shim_dir, self.cmdlog, names=["git"])
        problems = check_no_recursion(self.shim_dir, names=["git", "curl"])
        self.assertTrue(any("curl" in problem for problem in problems))

    def test_check_no_recursion_detects_self_reference(self) -> None:
        generate_shims(self.shim_dir, self.cmdlog, names=["git"])
        own = str(shim_path_for(self.shim_dir, "git"))
        problems = check_no_recursion(self.shim_dir, names=["git"], resolved={"git": own})
        self.assertEqual(len(problems), 1)
        self.assertIn("resolves to its own shim", problems[0])

    def test_missing_launcher_raises(self) -> None:
        with mock.patch("drygate.shims.launcher_path", return_value=self.root / "nope.py"):
            with self.assertRaises(ShimError):
                generate_shims(self.shim_dir, self.cmdlog, names=["git"])

    def test_resolve_skips_shim_dir(self) -> None:
        generate_shims(self.shim_dir, self.cmdlog, names=["git"])
        with mock.patch.dict(os.environ, {"PATH": str(self.shim_dir) + os.pathsep + os.environ["PATH"]}):
            real = resolve_real_executable("git", [self.shim_dir])
        if real is not None:
            self.assertNotIn("shim", Path(real).parts)


class ShimExecutionTests(unittest.TestCase):
    """End-to-end: invoke a generated wrapper and inspect the command log."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="drygate-shimexec-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.shim_dir = self.root / "shim"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.cmdlog = self.root / "cmdlog.jsonl"
        self.tool = "drygatetestcmd"

    def _install_fake_tool(self) -> Path:
        """A copy of this interpreter named like the tool (arg-independent)."""
        suffix = ".exe" if IS_WINDOWS else ""
        target = self.bin_dir / f"{self.tool}{suffix}"
        shutil.copy2(sys.executable, target)
        if not IS_WINDOWS:
            target.chmod(0o755)
        return target

    def _run_shim(self, *args: str) -> subprocess.CompletedProcess:
        shim = shim_path_for(self.shim_dir, self.tool)
        if IS_WINDOWS:
            command = ["cmd", "/c", str(shim), *args]
            return subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120, cwd=str(self.root)
            )
        return subprocess.run(
            [str(shim), *args], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120, cwd=str(self.root)
        )

    def _entries(self) -> list:
        if not self.cmdlog.is_file():
            return []
        return [
            json.loads(line)
            for line in self.cmdlog.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_shim_records_single_invocation_without_recursion(self) -> None:
        expected = self._install_fake_tool()
        with mock.patch.dict(os.environ, {"PATH": str(self.bin_dir) + os.pathsep + os.environ["PATH"]}):
            resolved = generate_shims(self.shim_dir, self.cmdlog, names=[self.tool])
        self.assertEqual(resolved[self.tool], str(expected.resolve()))

        completed = self._run_shim("-c", "import sys")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        entries = self._entries()
        self.assertEqual(len(entries), 1, f"expected exactly one recorded command, got {entries}")
        entry = entries[0]
        self.assertEqual(entry["name"], self.tool)
        self.assertEqual(entry["argv"], [self.tool, "-c", "import sys"])
        self.assertEqual(entry["exit"], 0)
        self.assertEqual(Path(entry["cwd"]).resolve(), self.root.resolve())
        self.assertGreater(entry["pid"], 0)

    def test_depth_guard_stops_endless_nesting(self) -> None:
        self._install_fake_tool()
        generate_shims(self.shim_dir, self.cmdlog, names=[self.tool])
        env_backup = dict(os.environ)
        os.environ["DRYGATE_SHIM_DEPTH"] = "99"
        try:
            completed = self._run_shim("-c", "import sys")
        finally:
            os.environ.clear()
            os.environ.update(env_backup)
        self.assertEqual(completed.returncode, 127)
        entries = self._entries()
        self.assertEqual(entries[-1]["exit"], 127)
        self.assertIn("recursion limit", entries[-1]["error"])

    def test_refuses_executable_inside_shim_dir(self) -> None:
        """The launcher refuses to run a binary living in the shim directory."""
        generate_shims(self.shim_dir, self.cmdlog, names=["git"])
        fake_real = shim_path_for(self.shim_dir, "git")
        launcher = Path(__file__).resolve().parent.parent / "src" / "drygate" / "shim_launcher.py"
        completed = subprocess.run(
            [
                sys.executable,
                str(launcher),
                self.tool,
                str(self.cmdlog),
                str(fake_real),
                "--",
                "-c",
                "import sys",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env={**os.environ, "DRYGATE_SHIM_DIR": str(self.shim_dir)},
        )
        self.assertEqual(completed.returncode, 127)
        self.assertIn("recursion refused", completed.stderr)
        entries = self._entries()
        self.assertEqual(entries[-1]["exit"], 127)
        self.assertIn("shim dir", entries[-1]["error"])

    def test_missing_real_executable_is_recorded_not_crashed(self) -> None:
        generate_shims(self.shim_dir, self.cmdlog, names=[self.tool])
        self.assertIsNone(resolve_real_executable(self.tool, [self.shim_dir]))
        completed = self._run_shim("-c", "import sys")
        self.assertEqual(completed.returncode, 127)
        self.assertIn("no real executable", completed.stderr)
        entries = self._entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["exit"], 127)


if __name__ == "__main__":
    unittest.main()
