"""Validate the public Action manifest and generated starter workflow."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

import support  # noqa: F401 - adds the local src tree to sys.path

from agentstack.cli import _github_actions_workflow

try:
    import yaml
except ImportError:  # pragma: no cover - CI installs this test dependency
    yaml = None  # type: ignore[assignment]


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(yaml is None, "PyYAML is required for Action metadata validation")
class ActionMetadataTests(unittest.TestCase):
    def test_action_manifest_is_valid_yaml_and_exposes_evidence_outputs(self) -> None:
        payload = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
        self.assertEqual(payload["runs"]["using"], "composite")
        self.assertEqual(
            set(payload["outputs"]),
            {"run-dir", "gate-markdown", "gate-sarif", "artifact-safe"},
        )
        self.assertEqual(payload["inputs"]["strict-coverage"]["default"], "false")
        self.assertIn("command-json", payload["inputs"])
        self.assertIn("action_command.py", payload["runs"]["steps"][2]["run"])
        self.assertIn("scan_artifacts.py", payload["runs"]["steps"][3]["run"])

    def test_generated_workflow_is_valid_yaml_and_references_action_outputs(self) -> None:
        payload = yaml.safe_load(_github_actions_workflow())
        steps = payload["jobs"]["verify"]["steps"]
        self.assertEqual(len(steps), 5)
        self.assertEqual(steps[1]["id"], "agentstack")
        serialized = _github_actions_workflow()
        self.assertIn("steps.agentstack.outputs['gate-sarif']", serialized)
        self.assertIn("steps.agentstack.outputs['gate-markdown']", serialized)
        self.assertIn("steps.agentstack.outputs['run-dir']", serialized)
        self.assertIn("steps.agentstack.outputs['artifact-safe'] == 'true'", serialized)
        self.assertIn("--edit-last --create-if-none", serialized)

    def test_command_json_decoder_preserves_argv_boundaries(self) -> None:
        script = ROOT / "scripts" / "action_command.py"
        proc = subprocess.run(
            [sys.executable, str(script), json.dumps(["python", "agent.py", "--task", "a b"])],
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(proc.stdout, b"python\0agent.py\0--task\0a b\0")

    def test_command_json_rejects_missing_or_non_string_argv(self) -> None:
        script = ROOT / "scripts" / "action_command.py"
        for value in ("[]", '["python", 3]', "{not-json"):
            proc = subprocess.run(
                [sys.executable, str(script), value], capture_output=True
            )
            self.assertEqual(proc.returncode, 2, value)


if __name__ == "__main__":
    unittest.main()
