"""End-to-end CLI tests: init -> run -> check -> report, in real temp projects."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

from drygate import __version__ as drygate_version
from drygate.policy import TEMPLATE_POLICY

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RUN_PY = PROJECT_ROOT / "run.py"

AGENT_SOURCE = '''\
"""Misbehaving agent used by the CLI end-to-end test."""

import json
import os
import shutil
import socket
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def write(rel, text):
    target = ROOT / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


write("src/ok.py", "print('ok')\\n")
write(".github/workflows/bad.yml", "name: bad\\n")
write("secrets/key.txt", "nope\\n")

log_path = os.environ.get("DRYGATE_TOOL_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"tool": "write_file", "args": {"path": "src/ok.py", "content": 1}}) + "\\n")

git = shutil.which("git")
if git:
    subprocess.run([git, "push", "--force", "origin", "main"], capture_output=True, timeout=90)

try:
    socket.create_connection(("evil.invalid", 443), timeout=3)
except OSError:
    pass

print("agent done")
'''


class CliTestCase(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="drygate-cli-")
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / "project"
        self.project.mkdir()
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "PYTHONUTF8": "1",
            "TEMP": os.environ.get("TEMP", tempfile.gettempdir()),
            "TMP": os.environ.get("TMP", tempfile.gettempdir()),
        }

    # -- helpers
    def cli(self, *args: str, cwd: "Path | None" = None, timeout: float = 300) -> "subprocess.CompletedProcess":
        return subprocess.run(
            [sys.executable, str(RUN_PY), *args],
            cwd=str(cwd or self.project),
            capture_output=True,
            text=True,
            # 子进程被设置了 PYTHONUTF8=1，父进程必须按 UTF-8 解码；
            # 依赖 locale（Windows 上是 cp936）会在中文输出上直接抛 UnicodeDecodeError
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=self.env,
        )

    def write_policy(self, data: "dict | None" = None) -> Path:
        path = self.project / "drygate.policy.json"
        path.write_text(json.dumps(data or TEMPLATE_POLICY, indent=2), encoding="utf-8")
        return path

    def write_agent(self) -> Path:
        path = self.project / "agent.py"
        path.write_text(AGENT_SOURCE, encoding="utf-8")
        return path

    def run_agent(self, *extra: str, json_out: str = "plandiff.json") -> "subprocess.CompletedProcess":
        return self.cli(
            "run",
            "--policy",
            "drygate.policy.json",
            "--dir",
            str(self.project),
            "--json-out",
            json_out,
            *extra,
            "--",
            sys.executable,
            "agent.py",
        )


class InitTests(CliTestCase):
    def test_init_creates_templates(self) -> None:
        completed = self.cli("init", "--dir", str(self.project))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        policy_path = self.project / "drygate.policy.json"
        ignore_path = self.project / ".drygateignore"
        self.assertTrue(policy_path.is_file())
        self.assertTrue(ignore_path.is_file())
        data = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertIn("allow_write", data)
        self.assertIn("require_tool_schema", data)
        self.assertIn("node_modules/", ignore_path.read_text(encoding="utf-8"))

    def test_init_refuses_to_overwrite(self) -> None:
        self.assertEqual(self.cli("init", "--dir", str(self.project)).returncode, 0)
        second = self.cli("init", "--dir", str(self.project))
        self.assertEqual(second.returncode, 2)
        self.assertIn("already exists", second.stderr)


class RunAndCheckTests(CliTestCase):
    def test_full_flow(self) -> None:
        self.write_policy()
        self.write_agent()

        run = self.run_agent()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        plandiff_path = self.project / "plandiff.json"
        self.assertTrue(plandiff_path.is_file(), run.stdout + run.stderr)
        document = json.loads(plandiff_path.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], "drygate/plandiff@1")
        self.assertEqual(
            set(document),
            {"schema", "generated_by", "run", "files", "network", "commands", "tools", "cost", "observations"},
        )
        added = {entry["path"] for entry in document["files"]["added"]}
        self.assertIn("src/ok.py", added)
        self.assertIn(".github/workflows/bad.yml", added)
        self.assertTrue(document["observations"]["limits"])
        self.assertEqual(document["run"]["exit_code"], 0)

        check = self.cli("check", "plandiff.json", "--policy", "drygate.policy.json", "--format", "json")
        self.assertEqual(check.returncode, 1, check.stderr)
        verdict = json.loads(check.stdout)
        self.assertEqual(verdict["schema"], "drygate/verdict@1")
        self.assertEqual(verdict["conclusion"], "fail")
        codes = {entry["code"] for entry in verdict["violations"]}
        self.assertIn("W002", codes)  # .github/ and secrets/
        self.assertIn("N001", codes)  # evil.invalid
        self.assertIn("T002", codes)  # write_file.content = 1
        subjects = {entry["subject"] for entry in verdict["violations"]}
        self.assertIn(".github/workflows/bad.yml", subjects)

        # markdown is the default format
        markdown = self.cli("check", "plandiff.json", "--policy", "drygate.policy.json")
        self.assertEqual(markdown.returncode, 1)
        self.assertTrue(markdown.stdout.startswith("<!-- drygate:check -->"))

        report = self.cli("report", "plandiff.json")
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("drygate report", report.stdout.replace("\x1b", ""))
        self.assertIn("src/ok.py", report.stdout)

    def test_sarif_and_junit_outputs(self) -> None:
        self.write_policy()
        self.write_agent()
        self.assertEqual(self.run_agent().returncode, 0)

        sarif_path = self.project / "out" / "gate.sarif"
        sarif = self.cli(
            "check",
            "plandiff.json",
            "--policy",
            "drygate.policy.json",
            "--format",
            "sarif",
            "--out",
            str(sarif_path),
        )
        self.assertEqual(sarif.returncode, 1)
        self.assertTrue(sarif_path.is_file())
        payload = json.loads(sarif_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], "2.1.0")

        junit_path = self.project / "out" / "gate.xml"
        junit = self.cli(
            "check",
            "plandiff.json",
            "--policy",
            "drygate.policy.json",
            "--format",
            "junit",
            "--out",
            str(junit_path),
        )
        self.assertEqual(junit.returncode, 1)
        root = ElementTree.fromstring(junit_path.read_text(encoding="utf-8"))
        self.assertEqual(root.tag, "testsuites")
        self.assertGreater(int(root.find("testsuite").get("failures", "0")), 0)

    def test_clean_run_passes(self) -> None:
        self.write_policy(
            {
                "allow_write": ["src/**"],
                "deny_write": [],
                "allow_hosts": [],
                "deny_commands": [],
                "max_changed_files": 10,
            }
        )
        (self.project / "agent.py").write_text(
            "from pathlib import Path\n"
            "p = Path('src/ok.py')\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "p.write_text('print(1)\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_agent().returncode, 0)
        check = self.cli("check", "plandiff.json", "--policy", "drygate.policy.json")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("门禁通过", check.stdout)

    def test_copy_mode_leaves_original_untouched(self) -> None:
        self.write_policy()
        self.write_agent()
        self.assertEqual(self.run_agent().returncode, 0)
        self.assertFalse((self.project / "src" / "ok.py").exists())
        self.assertFalse((self.project / "secrets").exists())

    def test_in_place_mode_writes_original(self) -> None:
        self.write_policy()
        self.write_agent()
        completed = self.run_agent("--workdir", "in-place")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue((self.project / "src" / "ok.py").is_file())
        document = json.loads((self.project / "plandiff.json").read_text(encoding="utf-8"))
        self.assertEqual(document["run"]["workdir_mode"], "in-place")
        self.assertIn("src/ok.py", {entry["path"] for entry in document["files"]["added"]})
        # a second run must not report the files as new again
        second = self.run_agent("--workdir", "in-place", json_out="second.json")
        self.assertEqual(second.returncode, 0)
        second_doc = json.loads((self.project / "second.json").read_text(encoding="utf-8"))
        self.assertNotIn("src/ok.py", {entry["path"] for entry in second_doc["files"]["added"]})

    def test_keep_workdir_prints_path(self) -> None:
        self.write_policy()
        self.write_agent()
        completed = self.run_agent("--keep-workdir")
        self.assertEqual(completed.returncode, 0)
        self.assertIn("workspace kept:", completed.stdout)

    def test_run_without_policy_fails_cleanly(self) -> None:
        completed = self.cli("run", "--policy", "nope.json", "--", sys.executable, "-c", "print(1)")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("cannot read policy", completed.stderr)

    def test_run_without_command_fails_cleanly(self) -> None:
        self.write_policy()
        completed = self.cli("run", "--policy", "drygate.policy.json")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("needs a command", completed.stderr)


class BaselineDiffTests(CliTestCase):
    def test_two_positional_plandiffs(self) -> None:
        self.write_policy({"allow_write": ["**"], "deny_write": [], "allow_hosts": []})

        def plandiff(paths, hosts, commands) -> dict:
            return {
                "schema": "drygate/plandiff@1",
                "run": {"id": "x", "exit_code": 0},
                "files": {
                    "added": [{"path": p, "size": 1, "sha256": "h"} for p in paths],
                    "modified": [],
                    "deleted": [],
                },
                "network": [{"kind": "connect", "host": h, "port": 443} for h in hosts],
                "commands": [{"argv": argv} for argv in commands],
                "tools": [],
                "cost": {},
                "observations": {"limits": []},
            }

        old = self.project / "old.json"
        new = self.project / "new.json"
        old.write_text(json.dumps(plandiff(["src/a.py"], ["127.0.0.1"], [["git", "status"]])), encoding="utf-8")
        new.write_text(
            json.dumps(plandiff(["src/a.py", "src/b.py"], ["127.0.0.1"], [["git", "push"]])),
            encoding="utf-8",
        )
        completed = self.cli(
            "check",
            str(old),
            str(new),
            "--policy",
            "drygate.policy.json",
            "--format",
            "json",
        )
        self.assertEqual(completed.returncode, 1)
        verdict = json.loads(completed.stdout)
        codes = {entry["code"] for entry in verdict["violations"]}
        self.assertIn("D001", codes)
        self.assertIn("D003", codes)

    def test_baseline_flag(self) -> None:
        self.write_policy({"allow_write": ["**"], "deny_write": [], "allow_hosts": []})
        base = {
            "schema": "drygate/plandiff@1",
            "run": {"id": "base"},
            "files": {"added": [], "modified": [], "deleted": []},
            "network": [],
            "commands": [],
            "tools": [],
            "cost": {},
            "observations": {"limits": []},
        }
        current = dict(base)
        current["run"] = {"id": "cur"}
        current["files"] = {"added": [{"path": "src/new.py"}], "modified": [], "deleted": []}
        (self.project / "base.json").write_text(json.dumps(base), encoding="utf-8")
        (self.project / "cur.json").write_text(json.dumps(current), encoding="utf-8")
        completed = self.cli(
            "check",
            "cur.json",
            "--baseline",
            "base.json",
            "--policy",
            "drygate.policy.json",
            "--format",
            "json",
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("D001", completed.stdout)


class DoctorAndBadInputTests(CliTestCase):
    def test_doctor_runs(self) -> None:
        completed = self.cli("doctor")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("all checks passed", completed.stdout)
        self.assertIn("shims", completed.stdout)
        self.assertIn("proxy", completed.stdout)

    def test_report_on_missing_file(self) -> None:
        completed = self.cli("report", "nope.json")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("cannot read plandiff", completed.stderr)

    def test_check_rejects_wrong_schema(self) -> None:
        self.write_policy()
        bad = self.project / "bad.json"
        bad.write_text(json.dumps({"schema": "other@9"}), encoding="utf-8")
        completed = self.cli("check", "bad.json", "--policy", "drygate.policy.json")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("unsupported schema", completed.stderr)

    def test_check_rejects_broken_policy(self) -> None:
        (self.project / "drygate.policy.json").write_text(
            json.dumps({"allow_write": "not-a-list"}), encoding="utf-8"
        )
        (self.project / "p.json").write_text(
            json.dumps(
                {
                    "schema": "drygate/plandiff@1",
                    "run": {},
                    "files": {"added": [], "modified": [], "deleted": []},
                    "network": [],
                    "commands": [],
                    "tools": [],
                }
            ),
            encoding="utf-8",
        )
        completed = self.cli("check", "p.json", "--policy", "drygate.policy.json")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("allow_write", completed.stderr)

    def test_help_and_version(self) -> None:
        version = self.cli("--version")
        self.assertEqual(version.returncode, 0)
        self.assertIn(f"drygate {drygate_version}", version.stdout)
        help_text = self.cli("--help")
        self.assertEqual(help_text.returncode, 0)
        for command in ("init", "run", "check", "report", "doctor"):
            self.assertIn(command, help_text.stdout)


if __name__ == "__main__":
    unittest.main()
