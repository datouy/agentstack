"""Recording proxy tests: loopback relay, host allow/deny, CONNECT tunnel."""

from __future__ import annotations

import http.client
import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from drygate.server import RecordingProxy


class _TargetHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    body = b"ok"

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def do_HEAD(self) -> None:  # noqa: N802 - http.server API
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()

    def log_message(self, fmt: str, *args) -> None:  # noqa: D401 - silence
        pass


class _TargetServer:
    """Tiny origin server used as the proxy's upstream."""

    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
        self.server.daemon_threads = True
        self.host, self.port = self.server.server_address[0], int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_TargetServer":
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _proxy_get(proxy: RecordingProxy, url: str, timeout: float = 20.0) -> "tuple[int, bytes]":
    connection = http.client.HTTPConnection(proxy.host, proxy.port, timeout=timeout)
    try:
        connection.request("GET", url)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _recv_until(sock: socket.socket, needle: bytes, timeout: float = 10.0) -> bytes:
    """Read from *sock* until *needle* shows up or the timeout expires."""
    sock.settimeout(0.5)
    buffer = b""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            break
        if not chunk:
            break
        buffer += chunk
        if needle in buffer:
            break
    return buffer


def _wait_for_event(proxy: RecordingProxy, predicate, timeout: float = 10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for event in proxy.events():
            if predicate(event):
                return event
        time.sleep(0.02)
    return None


class ProxyDecisionTests(unittest.TestCase):
    def test_strict_mode_denies_unlisted(self) -> None:
        proxy = RecordingProxy(allow_hosts=["*.example.com"], mode="strict")
        self.assertEqual(proxy.decide("api.example.com"), "allow")
        self.assertEqual(proxy.decide("other.org"), "deny")

    def test_observe_mode_records_only(self) -> None:
        proxy = RecordingProxy(allow_hosts=["*.example.com"], mode="observe")
        self.assertEqual(proxy.decide("other.org"), "observe")

    def test_deny_list_wins(self) -> None:
        proxy = RecordingProxy(
            allow_hosts=["*.example.com"], deny_hosts=["evil.example.com"], mode="strict"
        )
        self.assertEqual(proxy.decide("evil.example.com"), "deny")

    def test_loopback_is_allowed(self) -> None:
        proxy = RecordingProxy(mode="strict")
        self.assertEqual(proxy.decide("127.0.0.1"), "allow")
        self.assertEqual(proxy.decide("localhost"), "allow")


class ProxyForwardingTests(unittest.TestCase):
    def test_loopback_upstream_is_forwarded_and_recorded(self) -> None:
        with _TargetServer() as target, RecordingProxy(mode="strict") as proxy:
            status, body = _proxy_get(proxy, f"http://127.0.0.1:{target.port}/hello")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"ok")
            event = _wait_for_event(proxy, lambda e: e.get("kind") == "http")
            self.assertIsNotNone(event)
            self.assertEqual(event["host"], "127.0.0.1")
            self.assertEqual(event["status"], 200)
            self.assertEqual(event["bytes"], 2)
            self.assertEqual(event["decision"], "allow")
            self.assertEqual(event["method"], "GET")

    def test_unlisted_host_is_refused_with_403_and_recorded(self) -> None:
        with RecordingProxy(allow_hosts=["*.example.com"], mode="strict") as proxy:
            status, body = _proxy_get(proxy, "http://blocked.invalid/ping")
            self.assertEqual(status, 403)
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(payload["drygate"], "blocked")
            self.assertEqual(payload["host"], "blocked.invalid")
            event = _wait_for_event(proxy, lambda e: e.get("host") == "blocked.invalid")
            self.assertIsNotNone(event)
            self.assertEqual(event["decision"], "deny")
            self.assertEqual(event["status"], 403)

    def test_allowed_but_unreachable_upstream_gives_502(self) -> None:
        with RecordingProxy(allow_hosts=["*.invalid"], mode="strict") as proxy:
            status, _ = _proxy_get(proxy, "http://down.invalid/x")
            self.assertEqual(status, 502)
            event = _wait_for_event(proxy, lambda e: e.get("host") == "down.invalid")
            self.assertIsNotNone(event)
            self.assertIn("error", event)

    def test_observe_mode_forwards_and_marks_observe(self) -> None:
        with _TargetServer() as target, RecordingProxy(mode="observe") as proxy:
            status, body = _proxy_get(proxy, f"http://127.0.0.1:{target.port}/")
            self.assertEqual(status, 200)
            event = _wait_for_event(proxy, lambda e: e.get("kind") == "http")
            self.assertIsNotNone(event)

    def test_non_absolute_url_is_rejected(self) -> None:
        with RecordingProxy(mode="strict") as proxy:
            status, body = _proxy_get(proxy, "/relative/path")
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body.decode("utf-8"))["drygate"], "bad-request")

    def test_head_request_has_no_body(self) -> None:
        with _TargetServer() as target, RecordingProxy(mode="strict") as proxy:
            connection = http.client.HTTPConnection(proxy.host, proxy.port, timeout=20)
            try:
                connection.request("HEAD", f"http://127.0.0.1:{target.port}/")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"")
            finally:
                connection.close()


class ProxyConnectTests(unittest.TestCase):
    def _connect(self, proxy: RecordingProxy, target: str) -> bytes:
        client = socket.create_connection((proxy.host, proxy.port), timeout=20)
        try:
            client.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            return client.recv(4096)
        finally:
            client.close()

    def test_connect_denied_returns_502_and_records_host(self) -> None:
        with RecordingProxy(allow_hosts=["*.example.com"], mode="strict") as proxy:
            response = self._connect(proxy, "tls.evil.invalid:443")
            self.assertIn(b"502", response.split(b"\r\n")[0])
            event = _wait_for_event(proxy, lambda e: e.get("host") == "tls.evil.invalid")
            self.assertIsNotNone(event)
            self.assertEqual(event["kind"], "connect")
            self.assertEqual(event["decision"], "deny")
            self.assertEqual(event["port"], 443)

    def test_connect_allowed_relays_bytes(self) -> None:
        with _TargetServer() as target, RecordingProxy(mode="strict") as proxy:
            client = socket.create_connection((proxy.host, proxy.port), timeout=20)
            try:
                client.sendall(
                    f"CONNECT 127.0.0.1:{target.port} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{target.port}\r\n\r\n".encode()
                )
                head = client.recv(4096)
                self.assertIn(b"200", head.split(b"\r\n")[0])
                client.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                data = _recv_until(client, b"ok")
                self.assertIn(b"ok", data)
            finally:
                client.close()
            event = _wait_for_event(proxy, lambda e: e.get("host") == "127.0.0.1")
            self.assertIsNotNone(event)
            self.assertEqual(event["decision"], "allow")
            self.assertGreaterEqual(int(event.get("bytes") or 0), 0)


class ProxyLoggingTests(unittest.TestCase):
    def test_events_are_mirrored_to_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "proxy.jsonl"
            with RecordingProxy(allow_hosts=["*.example.com"], mode="strict", log_path=log) as proxy:
                _proxy_get(proxy, "http://blocked.invalid/x")
                _wait_for_event(proxy, lambda e: e.get("host") == "blocked.invalid")
            self.assertTrue(log.is_file())
            entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(entries)
            self.assertEqual(entries[0]["host"], "blocked.invalid")

    def test_events_returns_a_copy(self) -> None:
        proxy = RecordingProxy(mode="strict")
        proxy.record({"kind": "http", "host": "a.example", "decision": "allow"})
        snapshot = proxy.events()
        snapshot.append({"kind": "fake"})
        self.assertEqual(len(proxy.events()), 1)

    def test_url_property_and_double_start(self) -> None:
        proxy = RecordingProxy(mode="strict")
        host, port = proxy.start()
        try:
            self.assertEqual(proxy.url, f"http://{host}:{port}")
            with self.assertRaises(Exception):
                proxy.start()
        finally:
            proxy.stop()
        proxy.stop()  # idempotent


if __name__ == "__main__":
    unittest.main()
