"""Egress guard tests: pure decision logic plus real child-process behaviour."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from drygate.netguard import (
    CONFIG_ENV,
    append_event,
    decide,
    host_matches,
    install,
    normalize_host,
)
from drygate.sitecustomize_template import SITECUSTOMIZE_SOURCE

SRC = Path(__file__).resolve().parent.parent / "src"

_CHILD_SCRIPT = """
import socket, sys
try:
    with socket.create_connection(("evil.example", 443), timeout=3):
        pass
except OSError as exc:
    print(type(exc).__name__ + ": " + str(exc))
    sys.exit(3)
print("connected")
"""


class DecisionTests(unittest.TestCase):
    def test_normalize_host(self) -> None:
        self.assertEqual(normalize_host("API.Example.COM."), "api.example.com")
        self.assertEqual(normalize_host("[::1]"), "::1")
        self.assertEqual(normalize_host(None), "")

    def test_host_matches(self) -> None:
        self.assertTrue(host_matches("api.example.com", "*.example.com"))
        self.assertTrue(host_matches("example.com", "*.example.com"))
        self.assertFalse(host_matches("notexample.com", "*.example.com"))
        self.assertTrue(host_matches("anything", "*"))
        self.assertTrue(host_matches("api.example.com", "api.example.com"))

    def test_allow_list(self) -> None:
        self.assertEqual(decide("api.example.com", ["*.example.com"]), "allow")

    def test_unlisted_is_denied_in_strict_mode(self) -> None:
        self.assertEqual(decide("evil.example", ["*.example.com"], [], "strict"), "deny")

    def test_unlisted_is_only_recorded_in_observe_mode(self) -> None:
        self.assertEqual(decide("evil.example", ["*.example.com"], [], "observe"), "observe")

    def test_deny_list_wins(self) -> None:
        self.assertEqual(
            decide("evil.example.com", ["*.example.com"], ["evil.example.com"], "strict"), "deny"
        )
        self.assertEqual(
            decide("evil.example.com", ["*.example.com"], ["evil.example.com"], "observe"), "allow"
        )

    def test_loopback_is_always_allowed(self) -> None:
        self.assertEqual(decide("127.0.0.1", [], [], "strict"), "loopback")
        self.assertEqual(decide("localhost", [], ["localhost"], "strict"), "loopback")
        self.assertEqual(decide("", [], [], "strict"), "allow")

    def test_append_event_writes_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "netlog.jsonl"
            append_event(log, {"kind": "connect", "host": "a.example", "port": 443})
            append_event(log, {"kind": "dns", "host": "b.example", "port": 0})
            lines = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([entry["host"] for entry in lines], ["a.example", "b.example"])
            self.assertIn("ts", lines[0])

    def test_append_event_is_silent_on_bad_path(self) -> None:
        append_event("", {"kind": "connect"})
        append_event(Path(tempfile.gettempdir()) / "no-such-dir-xyz" / "deep" / "x.jsonl", {"a": 1})


class InstallTests(unittest.TestCase):
    """``install()`` is process-global, so each case runs in a child process."""

    def _run(self, config: dict, extra_env: dict) -> "subprocess.CompletedProcess":
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "net.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": str(SRC),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                CONFIG_ENV: str(config_path),
                **extra_env,
            }
            return subprocess.run(
                [sys.executable, "-c", "import drygate.netguard as n; n.install_from_env();" + _CHILD_SCRIPT],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                env=env,
            )

    def test_blocked_host_raises_connection_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "netlog.jsonl"
            completed = self._run(
                {"log_path": str(log), "allow_hosts": ["*.example.com"], "mode": "strict"}, {}
            )
            self.assertEqual(completed.returncode, 3, completed.stdout + completed.stderr)
            self.assertIn("ConnectionRefusedError", completed.stdout)
            self.assertIn("blocked by policy", completed.stdout)
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(entries[0]["host"], "evil.example")
            self.assertEqual(entries[0]["decision"], "deny")

    def test_observe_mode_records_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "netlog.jsonl"
            completed = self._run(
                {"log_path": str(log), "allow_hosts": ["*.example.com"], "mode": "observe"}, {}
            )
            self.assertNotIn("ConnectionRefusedError", completed.stdout)
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(entries)
            self.assertEqual(entries[0]["decision"], "observe")

    def test_allowed_host_is_not_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "netlog.jsonl"
            completed = self._run(
                {"log_path": str(log), "allow_hosts": ["*.example"], "mode": "strict"}, {}
            )
            self.assertNotIn("blocked by policy", completed.stdout)


class SitecustomizeTests(unittest.TestCase):
    """The generated ``sitecustomize.py`` must hook the child on its own."""

    def _run_child(self, pythonpath: list, config: dict) -> "subprocess.CompletedProcess":
        with tempfile.TemporaryDirectory() as tmp:
            obs = Path(tmp) / "obs"
            obs.mkdir()
            (obs / "sitecustomize.py").write_text(SITECUSTOMIZE_SOURCE, encoding="utf-8")
            config_path = Path(tmp) / "net.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": os.pathsep.join([str(obs), *[str(p) for p in pythonpath]]),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                CONFIG_ENV: str(config_path),
            }
            return subprocess.run(
                [sys.executable, "-c", _CHILD_SCRIPT],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                env=env,
            )

    def test_source_is_valid_python(self) -> None:
        compile(SITECUSTOMIZE_SOURCE, "sitecustomize.py", "exec")

    def test_primary_hook_uses_netguard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "netlog.jsonl"
            completed = self._run_child(
                [SRC], {"log_path": str(log), "allow_hosts": [], "mode": "strict"}
            )
            self.assertEqual(completed.returncode, 3, completed.stdout + completed.stderr)
            self.assertIn("ConnectionRefusedError", completed.stdout)
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(entries[0]["source"], "netguard")

    def test_fallback_guard_works_without_the_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "netlog.jsonl"
            completed = self._run_child([], {"log_path": str(log), "allow_hosts": [], "mode": "strict"})
            self.assertEqual(completed.returncode, 3, completed.stdout + completed.stderr)
            self.assertIn("ConnectionRefusedError", completed.stdout)
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(entries[0]["source"], "netguard-fallback")

    def test_custom_disable_env_is_respected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "netlog.jsonl"
            with tempfile.TemporaryDirectory() as obs_tmp:
                obs = Path(obs_tmp)
                (obs / "sitecustomize.py").write_text(SITECUSTOMIZE_SOURCE, encoding="utf-8")
                config_path = Path(tmp) / "net.json"
                config_path.write_text(
                    json.dumps({"log_path": str(log), "allow_hosts": [], "mode": "strict"}),
                    encoding="utf-8",
                )
                env = {
                    "PATH": os.environ.get("PATH", ""),
                    "PYTHONPATH": str(obs),
                    "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                    CONFIG_ENV: str(config_path),
                    "DRYGATE_NET_CONFIG_DISABLED": "1",
                }
                completed = subprocess.run(
                    [sys.executable, "-c", _CHILD_SCRIPT],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                    env=env,
                )
            self.assertNotIn("ConnectionRefusedError", completed.stdout)
            self.assertFalse(log.exists())


class InstallGuardTests(unittest.TestCase):
    def test_install_is_idempotent(self) -> None:
        original_connect = __import__("socket").socket.connect
        try:
            first = install({"log_path": None, "allow_hosts": [], "mode": "observe"})
            second = install({"log_path": None, "allow_hosts": [], "mode": "observe"})
            self.assertIn(first, (True, False))
            self.assertFalse(second)
        finally:
            import socket

            socket.socket.connect = original_connect
            if hasattr(socket, "_drygate_installed"):
                delattr(socket, "_drygate_installed")


if __name__ == "__main__":
    unittest.main()
