from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "scan_artifacts.py"


class ArtifactScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def test_redacted_values_pass(self) -> None:
        (self.root / "cassette.json").write_text(
            '{"Authorization": "Bearer <redacted>", "cookie": "<redacted>"}\n',
            encoding="utf-8",
        )
        result = self._run(str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("clean", result.stdout)

    def test_common_credentials_fail_without_echoing_value(self) -> None:
        secret = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
        (self.root / "stdout.log").write_text(f"token={secret}\n", encoding="utf-8")
        result = self._run("--json", str(self.root))
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["findings"][0]["category"], "openai-key")
        self.assertNotIn(secret, result.stdout + result.stderr)

    def test_json_cookie_and_session_id_are_detected(self) -> None:
        cookie = "session=abcdefghijklmnopqrstuvwxyz0123456789"
        session_id = "sess_abcdefghijklmnopqrstuvwxyz"
        (self.root / "egress.jsonl").write_text(
            json.dumps({"Cookie": cookie}) + "\n" +
            json.dumps({"session_id": session_id}) + "\n",
            encoding="utf-8",
        )
        result = self._run("--json", str(self.root))
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        categories = {item["category"] for item in payload["findings"]}
        self.assertEqual(categories, {"cookie", "session-id"})
        self.assertNotIn(cookie, result.stdout + result.stderr)
        self.assertNotIn(session_id, result.stdout + result.stderr)

    def test_anthropic_key_is_not_mislabeled_as_openai(self) -> None:
        secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"
        (self.root / "run.json").write_text(secret, encoding="utf-8")
        result = self._run("--json", str(self.root))
        self.assertEqual(result.returncode, 1)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["findings"][0]["category"], "anthropic-key")

    def test_missing_artifact_path_fails_closed(self) -> None:
        result = self._run(str(self.root / "missing"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("does not exist", result.stderr)


if __name__ == "__main__":
    unittest.main()
