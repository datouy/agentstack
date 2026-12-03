"""End-to-end CLI behaviour: exit codes, formats and zero-install entry points."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ctxplane import __version__  # noqa: E402
from ctxplane.budget import BUDGET_NAME  # noqa: E402
from ctxplane.manifest import MANIFEST_NAME  # noqa: E402
from tests.helpers import (  # noqa: E402
    CLEAN_REPO,
    PROJECT_ROOT,
    SRC,
    VIOLATION_REPO,
    TempRepoMixin,
    run_cli,
    write_transcript,
)


class InitTest(TempRepoMixin):
    def test_init_writes_templates(self) -> None:
        root = self.empty_repo()
        code, out, _err = run_cli(["init", "--dir", str(root)])
        self.assertEqual(code, 0)
        self.assertIn("context.budget.json", out)
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertEqual(manifest["entries"], [])
        budget = json.loads((root / BUDGET_NAME).read_text(encoding="utf-8"))
        self.assertIn("max_context_tokens", budget)

    def test_init_refuses_to_overwrite(self) -> None:
        root = self.empty_repo()
        self.assertEqual(run_cli(["init", "--dir", str(root)])[0], 0)
        code, _out, err = run_cli(["init", "--dir", str(root)])
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)


class BuildTest(TempRepoMixin):
    def test_build_writes_manifest(self) -> None:
        root = self.repo(VIOLATION_REPO)
        code, out, _err = run_cli(["build", "--dir", str(root)])
        self.assertEqual(code, 0)
        self.assertIn("entries", out)
        data = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
        self.assertGreaterEqual(data["stats"]["entries"], 5)

    def test_build_manifest_alias(self) -> None:
        root = self.repo(VIOLATION_REPO)
        code, out, _err = run_cli(["manifest", "--dir", str(root)])
        self.assertEqual(code, 0)
        self.assertTrue((root / MANIFEST_NAME).exists())
        self.assertIn("entries", out)

    def test_build_json_format(self) -> None:
        root = self.repo(CLEAN_REPO)
        code, out, _err = run_cli(["build", "--dir", str(root), "--format", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["schema"], "ctxplane/manifest/v1")
        self.assertEqual(payload["stats"]["entries"], 1)


class LintCliTest(TempRepoMixin):
    def test_lint_exit_codes_and_formats(self) -> None:
        root = self.repo(VIOLATION_REPO)
        run_cli(["build", "--dir", str(root)])

        code, out, _err = run_cli(["lint", "--dir", str(root)])
        self.assertEqual(code, 1)
        self.assertIn("CONFLICT_DIRECTIVE", out)

        code, out, _err = run_cli(["lint", "--dir", str(root), "--format", "json"])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertEqual(payload["schema"], "ctxplane/lint/v1")
        self.assertTrue(payload["findings"])

        code, out, _err = run_cli(["lint", "--dir", str(root), "--format", "sarif"])
        self.assertEqual(code, 1)
        sarif = json.loads(out)
        self.assertEqual(sarif["version"], "2.1.0")

    def test_lint_strict_on_warnings_only(self) -> None:
        root = self.repo(
            {
                "AGENTS.md": "- Follow the best practices.\n",
                "context.budget.json": CLEAN_REPO["context.budget.json"],
            }
        )
        run_cli(["build", "--dir", str(root)])
        self.assertEqual(run_cli(["lint", "--dir", str(root)])[0], 0)
        self.assertEqual(run_cli(["lint", "--dir", str(root), "--strict"])[0], 1)

    def test_lint_only_filter(self) -> None:
        root = self.repo(VIOLATION_REPO)
        code, out, _err = run_cli(["lint", "--dir", str(root), "--only", "vague", "--format", "json"])
        payload = json.loads(out)
        self.assertEqual({item["code"] for item in payload["findings"]}, {"VAGUE_RULE"})
        self.assertEqual(code, 0)

    def test_lint_out_file(self) -> None:
        root = self.repo(VIOLATION_REPO)
        target = root / "out" / "lint.json"
        code, out, _err = run_cli(
            ["lint", "--dir", str(root), "--format", "json", "--out", str(target)]
        )
        self.assertEqual(code, 1)
        self.assertTrue(target.exists())
        self.assertIn("wrote", out)
        json.loads(target.read_text(encoding="utf-8"))

    def test_bad_format_is_usage_error(self) -> None:
        root = self.repo(CLEAN_REPO)
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["lint", "--dir", str(root), "--format", "yaml"])
        self.assertEqual(ctx.exception.code, 2)


class OtherCommandTest(TempRepoMixin):
    def test_measure_json(self) -> None:
        root = self.repo(VIOLATION_REPO)
        code, out, _err = run_cli(["measure", "--dir", str(root), "--format", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["schema"], "ctxplane/measure/v1")

    def test_trace_exit_code_and_json(self) -> None:
        root = self.repo(VIOLATION_REPO)
        path = write_transcript(root)
        code, out, _err = run_cli(
            ["trace", "--dir", str(root), "--input", str(path), "--per-agent-limit", "10"]
        )
        self.assertEqual(code, 1)
        self.assertIn("planner", out)

        code, out, _err = run_cli(
            ["trace", "--dir", str(root), "--input", str(path), "--format", "json"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["schema"], "ctxplane/trace/v1")

    def test_trace_missing_input(self) -> None:
        root = self.repo(CLEAN_REPO)
        code, _out, err = run_cli(["trace", "--dir", str(root), "--input", "nope.jsonl"])
        self.assertEqual(code, 2)
        self.assertIn("not found", err)

    def test_gate_all_formats(self) -> None:
        root = self.repo(VIOLATION_REPO)
        run_cli(["build", "--dir", str(root)])
        path = write_transcript(root)
        for fmt in ("markdown", "sarif", "junit", "json"):
            with self.subTest(fmt=fmt):
                code, out, _err = run_cli(
                    [
                        "gate",
                        "--dir",
                        str(root),
                        "--transcript",
                        str(path),
                        "--format",
                        fmt,
                    ]
                )
                self.assertEqual(code, 1)
                if fmt == "sarif":
                    self.assertEqual(json.loads(out)["version"], "2.1.0")
                elif fmt == "json":
                    self.assertEqual(json.loads(out)["schema"], "ctxplane/gate/v1")
                elif fmt == "junit":
                    ET.fromstring(out.split("\n", 1)[1])
                else:
                    self.assertIn("ctxplane gate", out)

    def test_gate_out_file(self) -> None:
        root = self.repo(VIOLATION_REPO)
        target = root / "gate.sarif"
        code, out, _err = run_cli(
            ["gate", "--dir", str(root), "--format", "sarif", "--out", str(target)]
        )
        self.assertEqual(code, 1)
        self.assertIn("wrote", out)
        json.loads(target.read_text(encoding="utf-8"))

    def test_handoff_writes_file(self) -> None:
        root = self.repo(VIOLATION_REPO)
        code, out, _err = run_cli(["handoff", "--dir", str(root), "--goal", "ship"])
        self.assertEqual(code, 0)
        payload = json.loads((root / "handoff.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["goal"], "ship")
        self.assertIn("rules", payload)
        self.assertIn("wrote", out)

    def test_explain_accepts_repo_relative_and_cwd_relative(self) -> None:
        root = self.repo(VIOLATION_REPO)
        code, out, _err = run_cli(["explain", "src/app.py", "--dir", str(root)])
        self.assertEqual(code, 0)
        self.assertIn("KEPT", out)
        absolute = str((root / "src" / "app.py").resolve())
        code, out, _err = run_cli(["explain", absolute, "--dir", str(root)])
        self.assertEqual(code, 0)
        self.assertIn("target files : src/app.py", out)

    def test_doctor(self) -> None:
        root = self.repo(VIOLATION_REPO)
        run_cli(["build", "--dir", str(root)])
        code, out, _err = run_cli(["doctor", "--dir", str(root)])
        self.assertEqual(code, 0)
        self.assertIn("[ok]", out)
        self.assertIn("python", out)

    def test_doctor_json(self) -> None:
        root = self.repo(CLEAN_REPO)
        code, out, _err = run_cli(["doctor", "--dir", str(root), "--format", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["schema"], "ctxplane/doctor/v1")
        self.assertTrue(payload["checks"])

    def test_missing_root_is_usage_error(self) -> None:
        code, _out, err = run_cli(["build", "--dir", "definitely-not-here"])
        self.assertEqual(code, 2)
        self.assertIn("does not exist", err)


class ParserTest(unittest.TestCase):
    def test_no_command_returns_two(self) -> None:
        code, out, _err = run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("usage", out)

    def test_version_exits(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["--version"])
        self.assertEqual(ctx.exception.code, 0)

    def test_argparse_choice_error_exits(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["gate", "--format", "yaml"])
        self.assertEqual(ctx.exception.code, 2)

    def test_trace_requires_input(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["trace"])
        self.assertEqual(ctx.exception.code, 2)


class ZeroInstallTest(unittest.TestCase):
    """The two documented ways of running without installing the package."""

    def _env(self) -> dict:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def test_python_m_ctxplane(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-m", "ctxplane", "--version"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env(),
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(__version__, completed.stdout)

    def test_python_m_ctxplane_without_pythonpath(self) -> None:
        """The root bootstrap package makes `python -m ctxplane` work uninstalled."""
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["PYTHONIOENCODING"] = "utf-8"
        completed = subprocess.run(
            [sys.executable, "-m", "ctxplane", "--version"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn(__version__, completed.stdout)

    def test_python_run_py_build(self) -> None:
        import shutil
        import tempfile

        tmp = Path(tempfile.mkdtemp(prefix="ctxplane-cli-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "AGENTS.md").write_text("- Always use tabs.\n", encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "run.py"), "build", "--dir", str(tmp)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env(),
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue((tmp / MANIFEST_NAME).exists())


if __name__ == "__main__":
    unittest.main()
