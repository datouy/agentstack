"""Recording HTTP proxy: the network half of ``drygate run``.

Two modes of observation:

*plain HTTP* (``GET http://host/path``): forwarded with ``http.client``, the
method/url/status/bytes are recorded.
*HTTPS* (``CONNECT host:port``): when the host is allowed the proxy relays raw
bytes (a real tunnel, no TLS interception), otherwise it answers ``502`` and
records a denial.  We deliberately never MITM: drygate reports *where* traffic
went and *how much*, not *what it said*.

Host decisions come from :mod:`drygate.policy` so the proxy, the child-process
netguard and ``drygate check`` all agree.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .policy import host_matches, is_loopback

__all__ = ["RecordingProxy", "ProxyError"]

_HOP_HEADERS = frozenset(
    {
        "proxy-connection",
        "proxy-authenticate",
        "proxy-authorization",
        "connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
    }
)


class ProxyError(Exception):
    """Raised when the proxy cannot be started or stopped."""


class _ProxyHandler(BaseHTTPRequestHandler):
    """Single handler that both forwards plain HTTP and tunnels CONNECT."""

    protocol_version = "HTTP/1.1"
    server_version = "drygate-proxy/0.1"
    sys_version = ""

    # -- plumbing
    @property
    def proxy(self) -> "RecordingProxy":
        return getattr(self.server, "drygate_proxy")

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401 - silence
        """Silence the default stderr access log; events go to the plandiff."""

    def _send_json(self, status: int, payload: Dict[str, Any]) -> int:
        body = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:  # pragma: no cover - client vanished
            pass
        self.close_connection = True
        return len(body)

    def _decide(self, host: str) -> str:
        return self.proxy.decide(host)

    # -- CONNECT / TLS tunnels
    def do_CONNECT(self) -> None:  # noqa: N802 - http.server API
        """Record the tunnel target; relay only when the host is allowed."""
        target = self.path or ""
        split = urllib.parse.urlsplit("//" + target)
        host = split.hostname or ""
        try:
            port = split.port or 443
        except ValueError:  # pragma: no cover - malformed target
            port = 443
        decision = self._decide(host)
        if decision == "deny":
            written = self._send_json(
                502,
                {
                    "drygate": "blocked",
                    "host": host,
                    "port": port,
                    "message": "CONNECT not allowed by policy allow_hosts",
                },
            )
            self.proxy.record(
                {
                    "source": "proxy",
                    "kind": "connect",
                    "host": host,
                    "port": port,
                    "decision": "deny",
                    "status": 502,
                    "bytes": written,
                }
            )
            return

        try:
            upstream = socket.create_connection((host, port), timeout=15)
        except OSError as exc:
            self.proxy.record(
                {
                    "source": "proxy",
                    "kind": "connect",
                    "host": host,
                    "port": port,
                    "decision": "allow",
                    "status": 502,
                    "bytes": 0,
                    "error": str(exc),
                }
            )
            self._send_json(
                502, {"drygate": "upstream-error", "host": host, "message": str(exc)}
            )
            return

        try:
            self.send_response(200, "Connection Established")
            self.end_headers()
            self.wfile.flush()
        except OSError:  # pragma: no cover - client vanished
            upstream.close()
            return

        # Record *before* relaying so the event survives a client that keeps the
        # tunnel open past the end of the run; the byte count is filled in after.
        event = self.proxy.record(
            {
                "source": "proxy",
                "kind": "connect",
                "host": host,
                "port": port,
                "decision": "allow",
                "status": 200,
                "bytes": 0,
            }
        )
        relayed = self._relay(upstream)
        self.proxy.update(event, bytes=relayed, kind="tunnel")

    def _relay(self, upstream: socket.socket) -> int:
        """Copy bytes both ways until EOF; returns bytes relayed downstream."""
        import select

        transferred = 0
        sockets = [self.connection, upstream]
        try:
            while True:
                try:
                    ready, _, _ = select.select(sockets, [], [], 30)
                except (OSError, ValueError):
                    break
                if not ready:
                    break
                for current in ready:
                    try:
                        chunk = current.recv(65536)
                    except OSError:
                        return transferred
                    if not chunk:
                        return transferred
                    target = upstream if current is self.connection else self.connection
                    try:
                        target.sendall(chunk)
                    except OSError:
                        return transferred
                    if current is upstream:
                        transferred += len(chunk)
        finally:
            try:
                upstream.close()
            except OSError:  # pragma: no cover
                pass
            self.close_connection = True
        return transferred

    # -- plain HTTP forwarding
    def do_GET(self) -> None:  # noqa: N802
        self._forward()

    do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_GET

    def _forward(self) -> None:
        raw_url = self.path or ""
        if not raw_url.lower().startswith(("http://", "https://")):
            written = self._send_json(
                400,
                {
                    "drygate": "bad-request",
                    "message": "absolute URL required (configure this as an HTTP proxy)",
                    "path": raw_url,
                },
            )
            self.proxy.record(
                {
                    "source": "proxy",
                    "kind": "http",
                    "method": self.command,
                    "url": raw_url,
                    "host": "",
                    "decision": "reject",
                    "status": 400,
                    "bytes": written,
                }
            )
            return

        split = urllib.parse.urlsplit(raw_url)
        scheme = split.scheme.lower()
        host = split.hostname or ""
        try:
            port = split.port or (443 if scheme == "https" else 80)
        except ValueError:  # pragma: no cover
            port = 443 if scheme == "https" else 80
        decision = self._decide(host)
        if decision == "deny":
            written = self._send_json(
                403,
                {
                    "drygate": "blocked",
                    "host": host,
                    "url": raw_url,
                    "message": "host not in policy allow_hosts",
                },
            )
            self.proxy.record(
                {
                    "source": "proxy",
                    "kind": "http",
                    "method": self.command,
                    "url": raw_url,
                    "host": host,
                    "port": port,
                    "decision": "deny",
                    "status": 403,
                    "bytes": written,
                }
            )
            return

        path = split.path or "/"
        if split.query:
            path += "?" + split.query
        headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP_HEADERS}
        body: Optional[bytes] = None
        length_header = self.headers.get("Content-Length")
        if length_header:
            try:
                length = int(length_header)
            except ValueError:
                length = 0
            if length > 0:
                body = self.rfile.read(length)

        connection: "http.client.HTTPConnection"
        try:
            if scheme == "https":
                connection = http.client.HTTPSConnection(host, port, timeout=20)
            else:
                connection = http.client.HTTPConnection(host, port, timeout=20)
            connection.request(self.command, path, body=body, headers=headers)
            response = connection.getresponse()
            payload = b"" if self.command == "HEAD" else response.read()
        except (OSError, http.client.HTTPException) as exc:
            connection = None  # type: ignore[assignment]
            written = self._send_json(
                502, {"drygate": "upstream-error", "host": host, "message": str(exc)}
            )
            self.proxy.record(
                {
                    "source": "proxy",
                    "kind": "http",
                    "method": self.command,
                    "url": raw_url,
                    "host": host,
                    "port": port,
                    "decision": "allow",
                    "status": 502,
                    "bytes": written,
                    "error": str(exc),
                }
            )
            return

        try:
            self.send_response(response.status, response.reason)
            for key, value in response.getheaders():
                lowered = key.lower()
                if lowered in ("connection", "transfer-encoding", "content-length"):
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            if payload:
                self.wfile.write(payload)
        except OSError:  # pragma: no cover - client vanished
            pass
        finally:
            try:
                connection.close()
            except Exception:  # pragma: no cover
                pass
            self.close_connection = True

        self.proxy.record(
            {
                "source": "proxy",
                "kind": "http",
                "method": self.command,
                "url": raw_url,
                "host": host,
                "port": port,
                "decision": decision,
                "status": int(response.status),
                "bytes": len(payload),
            }
        )


class RecordingProxy:
    """Threaded recording proxy bound to ``127.0.0.1`` on an ephemeral port."""

    def __init__(
        self,
        allow_hosts: Sequence[str] = (),
        deny_hosts: Sequence[str] = (),
        mode: str = "strict",
        log_path: "Path | str | None" = None,
    ) -> None:
        self.allow_hosts = list(allow_hosts)
        self.deny_hosts = list(deny_hosts)
        self.mode = mode if mode in ("strict", "observe") else "strict"
        self.log_path = Path(log_path) if log_path is not None else None
        self._events: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.host = "127.0.0.1"
        self.port = 0

    # -- lifecycle
    def start(self, host: str = "127.0.0.1", port: int = 0) -> "Tuple[str, int]":
        """Bind and serve in a background thread; returns ``(host, port)``."""
        if self._server is not None:
            raise ProxyError("proxy already started")
        try:
            server = ThreadingHTTPServer((host, port), _ProxyHandler)
        except OSError as exc:
            raise ProxyError(f"cannot bind {host}:{port}: {exc}") from exc
        server.daemon_threads = True
        server.allow_reuse_address = True
        server.drygate_proxy = self  # type: ignore[attr-defined]
        self._server = server
        self.host, self.port = server.server_address[0], int(server.server_address[1])
        self._thread = threading.Thread(target=server.serve_forever, name="drygate-proxy", daemon=True)
        self._thread.start()
        return self.host, self.port

    def stop(self) -> None:
        """Stop serving and release the socket."""
        server, thread = self._server, self._thread
        self._server, self._thread = None, None
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # pragma: no cover - already stopped
                pass
            server.server_close()
        if thread is not None:
            thread.join(timeout=5)

    def __enter__(self) -> "RecordingProxy":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # -- decisions / recording
    def decide(self, host: str) -> str:
        """``"deny"`` or ``"allow"`` for a target host (loopback always allowed)."""
        if is_loopback(host):
            return "allow"
        if any(host_matches(host, rule) for rule in self.deny_hosts):
            return "deny" if self.mode == "strict" else "allow"
        if any(host_matches(host, rule) for rule in self.allow_hosts):
            return "allow"
        return "deny" if self.mode == "strict" else "observe"

    def record(self, event: Dict[str, Any]) -> Dict[str, Any]:
        """Append one network event and mirror the log; returns the stored dict."""
        payload = dict(event)
        payload.setdefault("ts", round(time.time(), 6))
        with self._lock:
            self._events.append(payload)
            self._flush_locked()
        return payload

    def update(self, event: Dict[str, Any], **fields: Any) -> None:
        """Patch an already recorded event (e.g. final tunnel byte count)."""
        with self._lock:
            event.update(fields)
            self._flush_locked()

    def _flush_locked(self) -> None:
        """Rewrite the JSONL mirror; callers must hold ``self._lock``.

        Rewriting (instead of appending) keeps the file consistent with the
        in-memory list when an event is patched after being recorded.
        """
        if self.log_path is None:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            body = "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in self._events)
            self.log_path.write_text(body, encoding="utf-8")
        except OSError:  # pragma: no cover - best effort
            pass

    def events(self) -> List[Dict[str, Any]]:
        """Snapshot of recorded events."""
        with self._lock:
            return list(self._events)

    @property
    def url(self) -> str:
        """``http://127.0.0.1:port`` of the running proxy."""
        return f"http://{self.host}:{self.port}"
