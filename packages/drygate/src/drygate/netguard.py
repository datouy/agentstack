"""Egress guard injected into the child Python process.

The child gets ``sitecustomize.py`` on ``PYTHONPATH``; that file imports this
module and calls :func:`install`, which patches ``socket.socket.connect`` and
``socket.getaddrinfo``.  Every non-loopback target is appended to a JSONL log;
in ``strict`` mode a target outside ``allow_hosts`` raises
``ConnectionRefusedError`` before the kernel ever sees the packet.

The policy decision is a pure function (:func:`decide`) so it can be unit
tested without touching sockets.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence

__all__ = [
    "normalize_host",
    "host_matches",
    "is_loopback",
    "decide",
    "append_event",
    "append_command",
    "install_command_log",
    "install",
    "install_from_env",
    "CONFIG_ENV",
    "CMDLOG_ENV",
    "LOG_ENV",
]

CONFIG_ENV = "DRYGATE_NET_CONFIG"
CMDLOG_ENV = "DRYGATE_CMDLOG"

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "ip6-localhost"})
_LOCK = threading.Lock()


def normalize_host(host: Any) -> str:
    """Lowercase, strip brackets and the trailing root dot."""
    text = str(host or "").strip().strip("[]")
    if text.endswith(".") and text != ".":
        text = text[:-1]
    return text.lower()


def is_loopback(host: Any) -> bool:
    """True for hosts that are always permitted (proxy, local fixtures)."""
    text = normalize_host(host)
    if text in _LOOPBACK:
        return True
    return text.startswith("127.")


def host_matches(host: Any, pattern: str) -> bool:
    """Same semantics as the policy matcher (exact, ``*.suffix``, ``*``)."""
    target = normalize_host(host)
    rule = normalize_host(pattern)
    if not target or not rule:
        return False
    if rule == "*":
        return True
    if rule.startswith("*."):
        suffix = rule[1:]
        return target == rule[2:] or target.endswith(suffix)
    if rule.startswith("."):
        return target.endswith(rule) or target == rule[1:]
    return target == rule


def decide(
    host: Any,
    allow_hosts: Sequence[str] = (),
    deny_hosts: Sequence[str] = (),
    mode: str = "strict",
) -> str:
    """Return ``"loopback" | "deny" | "allow"`` for one target host.

    ``observe`` mode never returns ``deny``: it only records the attempt.
    """
    target = normalize_host(host)
    if not target:
        return "allow"
    if is_loopback(target):
        return "loopback"
    if any(host_matches(target, rule) for rule in deny_hosts):
        return "deny" if mode == "strict" else "allow"
    if any(host_matches(target, rule) for rule in allow_hosts):
        return "allow"
    return "deny" if mode == "strict" else "observe"


def append_event(log_path: "Path | str | None", event: Dict[str, Any]) -> None:
    """Append one JSON line to the network log (never raises)."""
    if not log_path:
        return
    payload = dict(event)
    payload.setdefault("ts", round(time.time(), 6))
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    try:
        with _LOCK:
            with open(os.fspath(log_path), "a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError:  # pragma: no cover - best effort by design
        pass


def _split_address(address: Any) -> "tuple[str, int]":
    if isinstance(address, (tuple, list)) and address:
        host = str(address[0])
        try:
            port = int(address[1]) if len(address) > 1 else 0
        except (TypeError, ValueError):
            port = 0
        return host, port
    return str(address), 0


def append_command(log_path: str, entry: Dict[str, Any]) -> None:
    """Append one command invocation to ``cmdlog.jsonl`` (same shape as the shims)."""
    if not log_path:
        return
    try:
        with _LOCK:
            with open(log_path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass  # logging must never break the agent


def install_command_log(log_path: str) -> bool:
    """Record ``subprocess.Popen`` calls made by a Python agent.

    Windows 上 ``subprocess.run(["git", ...])`` 不会走 ``.cmd`` shim（CreateProcess
    只补 ``.exe``），所以「跑了什么命令」这一层会漏。这里在进程内直接钩 Popen，
    把 argv 记进同一个 cmdlog —— 覆盖了绝大多数 Python agent 的真实路径。
    """
    if not log_path:
        return False
    try:
        import subprocess
    except Exception:  # pragma: no cover
        return False
    if getattr(subprocess.Popen, "_drygate_command_log", False):
        return False
    original_init = subprocess.Popen.__init__

    def _init(self, args, *rest, **kwargs):  # type: ignore[no-untyped-def]
        try:
            argv = args if isinstance(args, (list, tuple)) else [args]
            append_command(
                log_path,
                {
                    "source": "python-popen",
                    "name": Path(str(argv[0])).name if argv else "",
                    "argv": [str(item) for item in argv],
                    "cwd": str(kwargs.get("cwd") or os.getcwd()),
                    "pid": os.getpid(),
                },
            )
        except Exception:  # pragma: no cover - never break the child
            pass
        return original_init(self, args, *rest, **kwargs)

    subprocess.Popen.__init__ = _init  # type: ignore[assignment]
    subprocess.Popen._drygate_command_log = True  # type: ignore[attr-defined]
    return True


def install(config: Dict[str, Any]) -> bool:
    """Patch the socket layer.  Returns ``False`` when already installed."""
    log_path = config.get("log_path")
    allow = list(config.get("allow_hosts") or [])
    deny = list(config.get("deny_hosts") or [])
    mode = str(config.get("mode") or "strict")
    if mode not in ("strict", "observe"):
        mode = "strict"
    if getattr(socket, "_drygate_installed", False):
        return False
    socket._drygate_installed = True  # type: ignore[attr-defined]

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def _record(kind: str, host: str, port: int, decision: str) -> None:
        if decision == "loopback":
            return  # traffic to the recording proxy / local fixtures is noise
        append_event(
            log_path,
            {
                "source": "netguard",
                "kind": kind,
                "host": normalize_host(host),
                "port": port,
                "decision": decision,
                "mode": mode,
                "pid": os.getpid(),
            },
        )

    def guarded_connect(self, address):  # type: ignore[no-untyped-def]
        host, port = _split_address(address)
        decision = decide(host, allow, deny, mode)
        _record("connect", host, port, decision)
        if decision == "deny":
            raise ConnectionRefusedError(
                f"drygate: egress to {normalize_host(host)}:{port} blocked by policy "
                f"(mode=strict, allow_hosts={allow})"
            )
        return original_connect(self, address)

    def guarded_connect_ex(self, address):  # type: ignore[no-untyped-def]
        try:
            guarded_connect(self, address)
        except ConnectionRefusedError:
            return 111  # ECONNREFUSED on both Linux and Windows(WSAECONNREFUSED=10061)
        return 0

    def guarded_getaddrinfo(host, port, *args, **kwargs):  # type: ignore[no-untyped-def]
        numeric_port = 0
        try:
            numeric_port = int(port)
        except (TypeError, ValueError):
            numeric_port = 0
        decision = "allow"
        try:
            decision = decide(host, allow, deny, mode)
            _record("dns", str(host), numeric_port, decision)
        except Exception:  # pragma: no cover - never break DNS on a logging bug
            decision = "allow"
        if decision == "deny":
            raise ConnectionRefusedError(
                f"drygate: name resolution for {normalize_host(host)} blocked by policy "
                f"(mode=strict, allow_hosts={allow})"
            )
        return original_getaddrinfo(host, port, *args, **kwargs)

    socket.socket.connect = guarded_connect  # type: ignore[assignment]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[assignment]
    socket.getaddrinfo = guarded_getaddrinfo  # type: ignore[assignment]
    return True


def install_from_env(env: "Dict[str, str] | None" = None) -> bool:
    """Read ``DRYGATE_NET_CONFIG`` and install the hooks; no-op when unset."""
    environ = os.environ if env is None else env
    install_command_log(environ.get(CMDLOG_ENV, ""))
    raw = environ.get(CONFIG_ENV)
    if not raw or not Path(raw).is_file():
        return False
    try:
        config = json.loads(Path(raw).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(config, dict):
        return False
    try:
        return install(config)
    except Exception as exc:  # pragma: no cover - defensive
        print(f"drygate: netguard install failed: {exc}", file=sys.stderr)
        return False
