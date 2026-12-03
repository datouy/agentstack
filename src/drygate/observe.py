"""Observation session: everything that watches one ``drygate run``.

The session owns a private directory holding:

``shim/``                      PATH wrappers that record command invocations
``sitecustomize.py``           egress recorder imported by child Python
``net.json``                   config consumed by the netguard
``netlog.jsonl``               DNS/connect events from the child process
``proxy.jsonl``                proxy events (HTTP + CONNECT)
``cmdlog.jsonl``               command invocations (from the shims)
``tools.jsonl``                structured tool calls written by the agent
``stdout.log`` / ``stderr.log`` child output
``stash/``                     pre-run file contents, for unified diffs
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import PLANDIFF_SCHEMA  # noqa: F401  (re-exported for convenience)
from .netguard import CMDLOG_ENV, CONFIG_ENV
from .server import ProxyError, RecordingProxy
from .shims import SHIM_NAMES, ShimError, generate_shims
from .sitecustomize_template import SITECUSTOMIZE_SOURCE

__all__ = [
    "ObservationError",
    "ObservationSession",
    "ObservedData",
    "read_jsonl",
    "TOOL_LOG_ENV",
    "SHIM_DIR_ENV",
    "OBS_DIR_ENV",
]

TOOL_LOG_ENV = "DRYGATE_TOOL_LOG"
SHIM_DIR_ENV = "DRYGATE_SHIM_DIR"
OBS_DIR_ENV = "DRYGATE_OBS_DIR"


class ObservationError(Exception):
    """Raised when the observation layer cannot be set up."""


def read_jsonl(path: "Path | str") -> List[Dict[str, Any]]:
    """Read a JSONL file, skipping blank/garbled lines (best-effort)."""
    file_path = Path(path)
    if not file_path.is_file():
        return []
    entries: List[Dict[str, Any]] = []
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            entries.append(payload)
    return entries


@dataclass
class ObservedData:
    """Everything collected from one run."""

    commands: List[Dict[str, Any]] = field(default_factory=list)
    network: List[Dict[str, Any]] = field(default_factory=list)
    tools: List[Dict[str, Any]] = field(default_factory=list)
    limits: List[str] = field(default_factory=list)


class ObservationSession:
    """Create, expose and tear down the observation plumbing."""

    def __init__(
        self,
        allow_hosts: Sequence[str] = (),
        deny_hosts: Sequence[str] = (),
        mode: str = "strict",
        base_dir: "Path | str | None" = None,
        shim_names: Optional[Sequence[str]] = None,
    ) -> None:
        self.allow_hosts = list(allow_hosts)
        self.deny_hosts = list(deny_hosts)
        self.mode = mode if mode in ("strict", "observe") else "strict"
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self._shim_names = shim_names
        self.root: Optional[Path] = None
        self.proxy: Optional[RecordingProxy] = None
        self._started = False
        self.limits: List[str] = []

    # -- paths
    @property
    def shim_dir(self) -> Path:
        return self._require_root() / "shim"

    @property
    def stash_dir(self) -> Path:
        return self._require_root() / "stash"

    @property
    def cmdlog(self) -> Path:
        return self._require_root() / "cmdlog.jsonl"

    @property
    def netlog(self) -> Path:
        return self._require_root() / "netlog.jsonl"

    @property
    def proxylog(self) -> Path:
        return self._require_root() / "proxy.jsonl"

    @property
    def toolslog(self) -> Path:
        return self._require_root() / "tools.jsonl"

    @property
    def net_config(self) -> Path:
        return self._require_root() / "net.json"

    @property
    def stdout_path(self) -> Path:
        return self._require_root() / "stdout.log"

    @property
    def stderr_path(self) -> Path:
        return self._require_root() / "stderr.log"

    def _require_root(self) -> Path:
        if self.root is None:
            raise ObservationError("observation session is not started")
        return self.root

    # -- lifecycle
    def start(self) -> "ObservationSession":
        """Create the directory layout, the proxy and the shims."""
        if self._started:
            return self
        if self._base_dir is not None:
            root = self._base_dir
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ObservationError(f"cannot create observation dir {root}: {exc}") from exc
        else:
            try:
                root = Path(tempfile.mkdtemp(prefix="drygate-obs-"))
            except OSError as exc:
                raise ObservationError(f"cannot create temp observation dir: {exc}") from exc
        self.root = root

        try:
            (root / "sitecustomize.py").write_text(SITECUSTOMIZE_SOURCE, encoding="utf-8")
            config = {
                "log_path": str(self.netlog),
                "allow_hosts": self.allow_hosts,
                "deny_hosts": self.deny_hosts,
                "mode": self.mode,
            }
            self.net_config.write_text(json.dumps(config, indent=2), encoding="utf-8")
            self.stash_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ObservationError(f"cannot prepare observation files: {exc}") from exc

        try:
            self.proxy = RecordingProxy(
                allow_hosts=self.allow_hosts,
                deny_hosts=self.deny_hosts,
                mode=self.mode,
                log_path=self.proxylog,
            )
            self.proxy.start()
        except ProxyError as exc:
            self.limits.append(f"代理未能启动（网络观测降级为仅 Python 钩子）：{exc}")
            self.proxy = None

        try:
            resolved = generate_shims(
                self.shim_dir,
                self.cmdlog,
                names=self._shim_names or SHIM_NAMES,
                python_exe=sys.executable,
            )
        except ShimError as exc:
            raise ObservationError(f"cannot generate shims: {exc}") from exc
        missing = [name for name, real in resolved.items() if not real]
        if missing:
            self.limits.append(
                "以下命令在本机不存在真实可执行文件，shim 只能记录尝试："
                + ", ".join(sorted(missing))
            )
        self._started = True
        return self

    def stop(self) -> None:
        """Stop the proxy (idempotent)."""
        if self.proxy is not None:
            self.proxy.stop()
            self.proxy = None
        self._started = False

    def cleanup(self) -> None:
        """Remove the observation directory (best effort)."""
        self.stop()
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
            self.root = None

    def __enter__(self) -> "ObservationSession":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # -- child environment
    def build_env(self, base_env: "Dict[str, str] | None" = None) -> Dict[str, str]:
        """Return the environment for the child process."""
        root = self._require_root()
        env = dict(os.environ if base_env is None else base_env)

        env["PATH"] = str(self.shim_dir) + os.pathsep + env.get("PATH", "")
        env[SHIM_DIR_ENV] = str(self.shim_dir)
        env[OBS_DIR_ENV] = str(root)
        env[CONFIG_ENV] = str(self.net_config)
        env[TOOL_LOG_ENV] = str(self.toolslog)
        env[CMDLOG_ENV] = str(self.cmdlog)

        python_entries = [str(root)]
        package_root = Path(__file__).resolve().parent.parent
        python_entries.append(str(package_root))
        existing = env.get("PYTHONPATH")
        if existing:
            python_entries.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(python_entries)

        if self.proxy is not None:
            proxy_url = self.proxy.url
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env[key] = proxy_url
        no_proxy_entries = ["127.0.0.1", "localhost", "::1"]
        current_no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
        for item in current_no_proxy.split(","):
            item = item.strip()
            if item and item not in no_proxy_entries:
                no_proxy_entries.append(item)
        env["NO_PROXY"] = ",".join(no_proxy_entries)
        env["no_proxy"] = env["NO_PROXY"]
        return env

    # -- collection
    def collect(self) -> ObservedData:
        """Read every log produced during the run."""
        root = self.root
        if root is None:
            return ObservedData()
        commands = read_jsonl(self.cmdlog)
        tools = read_jsonl(self.toolslog)
        netguard_events = []
        for entry in read_jsonl(self.netlog):
            entry.setdefault("source", "netguard")
            netguard_events.append(entry)
        proxy_events = read_jsonl(self.proxylog)
        for entry in (self.proxy.events() if self.proxy is not None else []):
            if not any(
                e.get("ts") == entry.get("ts")
                and e.get("host") == entry.get("host")
                and e.get("url") == entry.get("url")
                for e in proxy_events
            ):
                proxy_events.append(entry)

        network: List[Dict[str, Any]] = []
        network.extend(proxy_events)
        network.extend(netguard_events)
        network.sort(key=lambda item: (str(item.get("ts", "")), str(item.get("host", ""))))

        for command in commands:
            command.setdefault("source", "shim")
        for tool in tools:
            tool.setdefault("source", "tool-log")
        return ObservedData(
            commands=commands,
            network=network,
            tools=tools,
            limits=list(self.limits),
        )

    def describe_paths(self) -> Dict[str, str]:
        """Debug helper used by ``drygate doctor`` and verbose runs."""
        if self.root is None:
            return {}
        return {
            "root": str(self.root),
            "shim": str(self.shim_dir),
            "cmdlog": str(self.cmdlog),
            "netlog": str(self.netlog),
            "proxylog": str(self.proxylog),
            "tools": str(self.toolslog),
        }
