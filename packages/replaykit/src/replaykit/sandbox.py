"""隔离与确定性 —— 让「离线回放」不是一句口号。

在子进程里注入两种东西，都不需要改被测 agent 的一行代码：

1. **egress guard**：`sitecustomize.py` 拦截 `socket.connect` / `socket.getaddrinfo`，
   非 loopback 目标一律抛 `PermissionError` 并写入 `netlog.jsonl`。跑完之后
   `egress_blocked > 0` 就是「你的回放其实偷偷调了外网」的硬证据。
2. **确定性旋钮**：冻结 `time.time` / `perf_counter` / `monotonic`，固定
   `random.seed`，把 `uuid.uuid4` 换成计数器 —— 于是同一份 cassette 两次回放
   产出的事件流逐字节相同（可以直接当 snapshot 用）。

此外还设置 `PYTHONHASHSEED=0`、`TZ=UTC`、清掉代理变量，避免环境差异污染回放。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

GUARD_SOURCE = r'''
"""replaykit 注入的进程内守卫（自动生成，不要手改）。"""
import json
import os
import random
import socket
import sys
import time
import uuid as _uuid

_CFG_PATH = os.environ.get("REPLAYKIT_GUARD_CONFIG", "")
try:
    with open(_CFG_PATH, "r", encoding="utf-8") as _fh:
        _CFG = json.load(_fh)
except Exception:  # 配置缺失就退化成「只记录不拦截」，绝不把被测进程搞崩
    _CFG = {"mode": "observe", "netlog": "", "allow": ["127.0.0.1", "::1", "localhost"]}

_ALLOW = {str(h).lower() for h in _CFG.get("allow", [])}
_LOG = _CFG.get("netlog") or ""
_MODE = _CFG.get("mode", "enforce")


def _log(record):
    if not _LOG:
        return
    try:
        with open(_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _host_of(address):
    if isinstance(address, tuple) and address:
        return str(address[0]), address[1] if len(address) > 1 else None
    if isinstance(address, str):
        return address, None
    return "", None


def _allowed(host):
    host = (host or "").lower().strip("[]")
    if host in _ALLOW:
        return True
    return host.startswith("127.") or host in {"0.0.0.0", "::", ""}


if _MODE == "enforce":
    _orig_connect = socket.socket.connect
    _orig_connect_ex = socket.socket.connect_ex

    def _connect(self, address, *args, **kwargs):
        host, port = _host_of(address)
        if host and not _allowed(host):
            _log({"kind": "blocked", "host": host, "port": port})
            raise PermissionError(
                "replaykit: 离线模式已切断外网访问 -> %s:%s" % (host, port)
            )
        _log({"kind": "connect", "host": host, "port": port})
        return _orig_connect(self, address, *args, **kwargs)

    def _connect_ex(self, address, *args, **kwargs):
        host, port = _host_of(address)
        if host and not _allowed(host):
            _log({"kind": "blocked", "host": host, "port": port})
            raise PermissionError(
                "replaykit: 离线模式已切断外网访问 -> %s:%s" % (host, port)
            )
        return _orig_connect_ex(self, address, *args, **kwargs)

    socket.socket.connect = _connect
    socket.socket.connect_ex = _connect_ex

    _orig_gai = socket.getaddrinfo

    def _getaddrinfo(host, *args, **kwargs):
        if host and not _allowed(str(host)):
            _log({"kind": "blocked-dns", "host": str(host)})
            raise socket.gaierror(
                socket.EAI_NONAME, "replaykit: 离线模式不做 DNS 解析 (%s)" % host
            )
        return _orig_gai(host, *args, **kwargs)

    socket.getaddrinfo = _getaddrinfo


if _CFG.get("freeze_time"):
    _frozen = float(_CFG.get("frozen_time", 0.0))
    _tick = [0]

    def _fake_time():
        return _frozen

    def _fake_counter(step=0.001):
        def _inner():
            _tick[0] += 1
            return _frozen + _tick[0] * step
        return _inner

    time.time = _fake_time
    time.monotonic = _fake_counter(0.001)
    time.perf_counter = _fake_counter(0.0005)
    time.time_ns = lambda: int(_frozen * 1e9)
    time.monotonic_ns = lambda: int((_frozen + _tick[0] * 0.001) * 1e9)

if "rng_seed" in _CFG:
    _seed = int(_CFG.get("rng_seed") or 0)
    random.seed(_seed)
    try:
        import numpy  # noqa: F401  (可选：装了 numpy 也一起固定)
        numpy.random.seed(_seed % (2 ** 32))
    except Exception:
        pass

if _CFG.get("freeze_uuid"):
    _counter = [0]

    def _uuid4():
        _counter[0] += 1
        return _uuid.UUID(int=_counter[0], version=4)

    _uuid.uuid4 = _uuid4

if os.environ.get("REPLAYKIT_HOOK_DRYGATE") == "1":
    # agentstack single-run nests replaykit under drygate.  Keep one
    # sitecustomize owning socket policy while reusing drygate's command hook.
    try:
        from drygate.netguard import install_command_log
        install_command_log(os.environ.get("DRYGATE_CMDLOG", ""))
    except Exception:
        pass
'''


@dataclass
class GuardConfig:
    """注入子进程的守卫配置。字段名与 GUARD_SOURCE 一一对应。"""

    mode: str = "enforce"  # enforce | observe
    allow: list[str] = field(default_factory=lambda: ["127.0.0.1", "::1", "localhost"])
    freeze_time: bool = True
    frozen_time: float = 1_700_000_000.0
    rng_seed: int = 0
    freeze_uuid: bool = True
    netlog: Path | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "allow": list(self.allow),
            "freeze_time": self.freeze_time,
            "frozen_time": self.frozen_time,
            "rng_seed": self.rng_seed,
            "freeze_uuid": self.freeze_uuid,
            "netlog": str(self.netlog or ""),
        }


@dataclass
class Sandbox:
    """一次回放用的临时目录：sitecustomize + 配置 + 日志。用完可留可删。"""

    root: Path
    guard_dir: Path
    netlog: Path
    config_path: Path
    config: GuardConfig
    node_guard: Path | None = None
    node_esm: Path | None = None

    @classmethod
    def create(cls, root: Path | None = None, config: GuardConfig | None = None,
               node_guard: bool = True) -> "Sandbox":
        base = Path(root) if root else Path(tempfile.mkdtemp(prefix="replaykit-guard-"))
        base.mkdir(parents=True, exist_ok=True)
        guard_dir = base / "_guard"
        guard_dir.mkdir(parents=True, exist_ok=True)
        netlog = base / "netlog.jsonl"
        config = config or GuardConfig()
        config.netlog = netlog
        config_path = base / "guard.json"
        config_path.write_text(json.dumps(config.to_json(), indent=2), encoding="utf-8")
        init_file = guard_dir / "sitecustomize.py"
        init_file.write_text(GUARD_SOURCE, encoding="utf-8", newline="\n")
        node_file = base / "guard.cjs"
        node_esm = base / "guard.mjs"
        if node_guard:
            from .node_guard import guard_source

            try:
                source = guard_source()
            except OSError:
                # 打包漏了 guard.cjs 时不要让整个回放挂掉：降级成「没有 Node 守卫」，
                # 并在 run.json 的 guards 里如实反映（release.yml 会断言这个文件存在）
                source = ""
            if source:
                node_file.write_text(source, encoding="utf-8", newline="\n")
                # ESM 包装：`--import <file-url>` 没有空格/引号问题，也不占环境变量体积
                node_esm.write_text(
                    'import { createRequire } from "node:module";\n'
                    "const require = createRequire(import.meta.url);\n" + source,
                    encoding="utf-8",
                    newline="\n",
                )
        return cls(root=base, guard_dir=guard_dir, netlog=netlog,
                   config_path=config_path, config=config, node_guard=node_file,
                   node_esm=node_esm)

    # -- 环境 --------------------------------------------------------------- #
    def env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """构造子进程环境：保留 PATH/HOME 等，但抹掉所有能偷偷出网的开关。

        同时武装两种语言的守卫：
          * Python → `PYTHONPATH` 前置 sitecustomize
          * Node   → `NODE_OPTIONS=--require guard.cjs`（net/dns/fetch 全经过闸门）
        其他运行时（Go/Rust/Java）没有等价的注入点，需要容器级隔离 —— 这一点在
        README 的语言支持矩阵里如实写明。
        """
        env = dict(os.environ)
        keep_proxy = env.get("REPLAYKIT_KEEP_PROXY") == "1"
        noisy = [
            "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "REPLAYKIT_GUARD_CONFIG",
        ]
        if not keep_proxy:
            noisy.extend([
                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
                "https_proxy", "all_proxy", "NO_PROXY", "no_proxy",
            ])
        for item in noisy:
            env.pop(item, None)
        existing = env.get("PYTHONPATH", "")
        parts = [str(self.guard_dir)]
        if existing:
            parts.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        env["REPLAYKIT_GUARD_CONFIG"] = str(self.config_path)
        env["PYTHONHASHSEED"] = "0"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["TZ"] = "UTC"
        env["PYTHONNOUSERSITE"] = "1"
        env["REPLAYKIT_OFFLINE"] = "1"
        if self.node_guard is not None and self.node_guard.exists():
            flag, target = self._node_preload()
            if flag and target:
                existing_options = env.get("NODE_OPTIONS", "").strip()
                env["NODE_OPTIONS"] = f"{flag}{target} {existing_options}".strip()
        if extra:
            env.update({k: str(v) for k, v in extra.items()})
        return env

    def _node_preload(self) -> tuple[str, str]:
        """选一种 Node 注入方式。

        * Node ≥ 18.19 → `--import=file:///…`：file URL 里空格会被百分号编码，
          所以路径带空格也不炸，且不占环境变量体积；
        * 老版本 → `--require=<绝对路径>`（NODE_OPTIONS 不支持引号，路径有空格就放弃）；
        * 没有 node → 什么都不做，并在 run.json 里如实反映。
        """
        binary = shutil.which("node")
        if not binary:
            return "", ""
        version = _node_version(binary)
        if version >= (18, 19) and self.node_esm is not None and self.node_esm.exists():
            return "--import=", self.node_esm.as_uri()
        if self.node_guard is not None and self.node_guard.exists() and " " not in str(self.node_guard):
            return "--require=", str(self.node_guard)
        return "", ""

    def armed_guards(self) -> list[str]:
        """回放到 run.json 里：让「到底有没有断网」可被机器断言。"""
        guards = ["python:sitecustomize"]
        flag, _ = self._node_preload()
        if flag:
            guards.append("node:guard" + (".mjs" if flag.startswith("--import") else ".cjs"))
        return guards

    # -- 观测 --------------------------------------------------------------- #
    def netlog_events(self) -> list[dict[str, Any]]:
        if not self.netlog.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.netlog.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def blocked(self) -> list[dict[str, Any]]:
        return [e for e in self.netlog_events() if str(e.get("kind", "")).startswith("blocked")]


def isolated_pythonpath(guard_dir: Path) -> str:
    return str(guard_dir) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else "")


_NODE_VERSION_CACHE: dict[str, tuple[int, ...]] = {}


def _node_version(binary: str) -> tuple[int, ...]:
    """`node --version` 探一次并缓存；失败就当不支持。"""
    if binary in _NODE_VERSION_CACHE:
        return _NODE_VERSION_CACHE[binary]
    version: tuple[int, ...] = (0,)
    try:
        completed = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=5, check=False
        )
        raw = (completed.stdout or "").strip().lstrip("v")
        if raw:
            version = tuple(int(part) for part in raw.split(".")[:3] if part.isdigit())
    except (OSError, ValueError, subprocess.SubprocessError):
        version = (0,)
    _NODE_VERSION_CACHE[binary] = version
    return version


def python_executable() -> str:
    return sys.executable or "python"
