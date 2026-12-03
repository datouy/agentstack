"""Generated ``sitecustomize.py`` body for child Python processes.

``drygate run`` writes this file into the observation directory and prepends
that directory to ``PYTHONPATH``.  CPython imports ``sitecustomize`` at startup,
so the socket hooks are in place before any agent code runs.

Kept as a plain string (not a template with f-string holes) because the exact
file content is written verbatim and reviewed by humans in ``.drygate/obs``.
"""

from __future__ import annotations

__all__ = ["SITECUSTOMIZE_SOURCE"]

SITECUSTOMIZE_SOURCE = '''\
"""drygate egress recorder - generated file, safe to delete.

Installed by `drygate run` on PYTHONPATH so socket connects are logged before
the agent's own imports happen.  With `drygate` importable it delegates to
drygate.netguard; otherwise it degrades to a no-op so a child process can never
fail just because the observation package is missing.
"""

import os
import sys


def _install():
    if os.environ.get("DRYGATE_NET_CONFIG_DISABLED"):
        return False
    try:
        from drygate.netguard import install_from_env
    except Exception:
        return _install_fallback()
    try:
        return bool(install_from_env())
    except Exception:
        return False


def _install_fallback():
    """Minimal JSONL recorder used when drygate itself is not importable."""
    import json
    import socket
    import time

    cfg_path = os.environ.get("DRYGATE_NET_CONFIG")
    if not cfg_path or not os.path.isfile(cfg_path):
        return False
    try:
        with open(cfg_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except Exception:
        return False
    if not isinstance(config, dict):
        return False

    log_path = config.get("log_path")
    mode = str(config.get("mode") or "strict")
    allow = [str(h).lower() for h in (config.get("allow_hosts") or [])]
    deny = [str(h).lower() for h in (config.get("deny_hosts") or [])]

    def loopback(host):
        return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.startswith("127.")

    def matches(host, rule):
        if rule == "*":
            return True
        if rule.startswith("*."):
            return host == rule[2:] or host.endswith(rule[1:])
        return host == rule

    def decide(host):
        host = host.lower().strip("[]")
        if not host:
            return "allow"
        if loopback(host):
            return "loopback"
        if any(matches(host, rule) for rule in deny):
            return "deny" if mode == "strict" else "allow"
        if any(matches(host, rule) for rule in allow):
            return "allow"
        return "deny" if mode == "strict" else "observe"

    def record(kind, host, port, decision):
        if not log_path:
            return
        try:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "source": "netguard-fallback",
                    "kind": kind,
                    "host": host,
                    "port": port,
                    "decision": decision,
                    "mode": mode,
                    "pid": os.getpid(),
                    "ts": round(time.time(), 6),
                }) + "\\n")
        except Exception:
            pass

    original_connect = socket.socket.connect
    original_getaddrinfo = socket.getaddrinfo

    def guarded_connect(self, address):
        try:
            host = str(address[0])
            port = int(address[1])
        except Exception:
            host, port = str(address), 0
        decision = decide(host)
        record("connect", host.lower(), port, decision)
        if decision == "deny":
            raise ConnectionRefusedError(
                "drygate: egress to %s:%s blocked by policy (fallback guard)" % (host, port)
            )
        return original_connect(self, address)

    def guarded_getaddrinfo(host, port, *args, **kwargs):
        decision = decide(str(host))
        record("dns", str(host).lower(), 0, decision)
        if decision == "deny":
            raise ConnectionRefusedError(
                "drygate: name resolution for %s blocked by policy (fallback guard)" % host
            )
        return original_getaddrinfo(host, port, *args, **kwargs)

    socket.socket.connect = guarded_connect
    socket.getaddrinfo = guarded_getaddrinfo
    return True


if not os.environ.get("DRYGATE_NET_CONFIG_DISABLED"):
    _install()
del _install
'''
