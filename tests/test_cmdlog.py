"""命令观测：PATH shim 抓不到的那一半，用进程内 Popen 钩补上。

真实场景来自 webbook-saas 的回归：`subprocess.run(["git", ...])` 在 Windows 上
不会走 `.cmd` shim（CreateProcess 只补 `.exe`），于是 plandiff 里 commands=0。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from drygate.netguard import CMDLOG_ENV, CONFIG_ENV  # noqa: E402


def _read_jsonl(path: Path) -> list:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class CommandLogTest(unittest.TestCase):
    def test_popen_calls_are_written_to_cmdlog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            netlog = root / "netlog.jsonl"
            cmdlog = root / "cmdlog.jsonl"
            config = root / "net.json"
            config.write_text(
                json.dumps({"log_path": str(netlog), "allow_hosts": [], "mode": "observe"}),
                encoding="utf-8",
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "PYTHONPATH": str(SRC),
                CONFIG_ENV: str(config),
                CMDLOG_ENV: str(cmdlog),
            }
            child = (
                "import subprocess, sys\n"
                # 真跑时由 obs 目录里的 sitecustomize 调 install_from_env()；
                # 单测里直接调，避免依赖 site 的导入时机
                "from drygate.netguard import install_from_env\n"
                "install_from_env()\n"
                "subprocess.run([sys.executable, '-c', 'pass'])\n"
                "print('child done')\n"
            )
            completed = subprocess.run(
                [sys.executable, "-c", child], env=env, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            )
            self.assertIn("child done", completed.stdout, completed.stderr)
            entries = _read_jsonl(cmdlog)
            self.assertTrue(entries, "Popen 调用应被记录")
            self.assertEqual(entries[0]["source"], "python-popen")
            self.assertEqual(entries[0]["argv"][0], sys.executable)
            self.assertTrue(entries[0]["cwd"])

    def test_no_cmdlog_env_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "net.json"
            config.write_text(
                json.dumps({"log_path": str(Path(tmp) / "n.jsonl"), "allow_hosts": [],
                            "mode": "observe"}),
                encoding="utf-8",
            )
            env = {
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "PYTHONPATH": str(SRC),
                CONFIG_ENV: str(config),
            }
            completed = subprocess.run(
                [sys.executable, "-c", "import subprocess, sys; subprocess.run([sys.executable,'-c','pass']); print('ok')"],
                env=env, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120, check=False,
            )
            self.assertIn("ok", completed.stdout, completed.stderr)


if __name__ == "__main__":
    unittest.main()
