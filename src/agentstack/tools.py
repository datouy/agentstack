"""工具定位：优先用 monorepo 里的 ``packages/*/src``，其次 PATH 上的命令，最后当前解释器。

为什么要三层：这三个包在两种场景下都要能跑 ——

* 在 monorepo 里开发：不装也能跑，``PYTHONPATH`` 指到 ``packages/<pkg>/src`` 就行；
* 用户装好了：``pip install agent-replaykit ctxplane drygate`` + ``pip install agentstack-run``，
  这时用 PATH 上的 console script。

两条路都不通就明确报错，并给出三种装法 —— 不做"悄悄少跑一个阶段"这种降级。
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence


class ToolMissing(RuntimeError):
    """某个被编排的工具既不在 monorepo 里，也没安装。"""

    def __init__(self, spec: "ToolSpec") -> None:
        super().__init__(
            f"找不到 {spec.cli}（{spec.dist}）：既没有 packages/{spec.package}/src，"
            f"也不在 PATH 上。装法任选其一：pip install {spec.dist}；"
            f"把仓库放到 packages/ 下；或设 AGENTSTACK_PACKAGES=<packages 目录>。"
        )
        self.spec = spec


@dataclass(frozen=True)
class ToolSpec:
    """一个被编排的外部工具。"""

    key: str
    cli: str
    module: str
    package: str
    dist: str


TOOLS: Dict[str, ToolSpec] = {
    "ctx": ToolSpec("ctx", "ctx", "ctxplane", "ctxplane", "ctxplane"),
    "replaykit": ToolSpec("replaykit", "replaykit", "replaykit", "replaykit", "agent-replaykit"),
    "drygate": ToolSpec("drygate", "drygate", "drygate", "drygate", "drygate"),
}


@dataclass
class LocatedTool:
    """一次定位的结果：怎么启动它、它的源码在哪、版本是多少。"""

    spec: ToolSpec
    argv: List[str]
    pythonpath: Optional[str] = None
    source: str = "cli"  # monorepo | cli | module
    version: Optional[str] = None
    extra_env: Dict[str, str] = field(default_factory=dict)

    def command(self, args: Sequence[str]) -> List[str]:
        return [*self.argv, *[str(item) for item in args]]


def packages_dir() -> Optional[Path]:
    """``packages/`` 在哪：环境变量优先，其次按本文件位置推断 monorepo 根。"""
    override = os.environ.get("AGENTSTACK_PACKAGES", "").strip()
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.is_dir() else None
    # src/agentstack/tools.py -> parents[0]=agentstack, [1]=src, [2]=repo root
    root = Path(__file__).resolve().parents[2]
    candidate = root / "packages"
    return candidate if candidate.is_dir() else None


def locate(spec: ToolSpec) -> LocatedTool:
    """按 monorepo → PATH 命令 → 当前解释器模块 的顺序定位一个工具。"""
    pkgs = packages_dir()
    if pkgs is not None:
        src = pkgs / spec.package / "src"
        if (src / spec.module / "__init__.py").is_file():
            return LocatedTool(spec=spec, argv=[sys.executable, "-m", spec.module],
                               pythonpath=str(src), source="monorepo")
    cli = shutil.which(spec.cli)
    if cli:
        return LocatedTool(spec=spec, argv=[cli], source="cli")
    if importlib.util.find_spec(spec.module) is not None:
        return LocatedTool(spec=spec, argv=[sys.executable, "-m", spec.module], source="module")
    raise ToolMissing(spec)


def locate_all(keys: Sequence[str] = ("ctx", "replaykit", "drygate")) -> Dict[str, LocatedTool]:
    return {key: locate(TOOLS[key]) for key in keys}


def _environment(tool: LocatedTool, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = dict(os.environ)
    if tool.pythonpath:
        existing = env.get("PYTHONPATH", "")
        parts = [tool.pythonpath] + ([existing] if existing else [])
        env["PYTHONPATH"] = os.pathsep.join(parts)
    # 三个包都要求 UTF-8 输出；这里统一，避免中文在 Windows 管道里乱码
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def run_tool(
    tool: LocatedTool,
    args: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env_extra: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess:
    """跑一个工具，返回 CompletedProcess（stdout/stderr 已按 UTF-8 解码）。"""
    return subprocess.run(
        tool.command(args),
        cwd=str(cwd) if cwd else None,
        env=_environment(tool, env_extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def stream_tool(
    tool: LocatedTool,
    args: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env_extra: Optional[Mapping[str, str]] = None,
) -> int:
    """继承 stdio 跑（录制、长任务用：用户要看见实时输出，也要能 Ctrl-C）。"""
    proc = subprocess.run(
        tool.command(args),
        cwd=str(cwd) if cwd else None,
        env=_environment(tool, env_extra),
        check=False,
    )
    return int(proc.returncode)


_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.\-]+)?)")


def probe_version(tool: LocatedTool) -> Optional[str]:
    """跑一次 ``--version`` 拿版本号；拿不到就返回 None（不阻断流程）。"""
    if tool.version:
        return tool.version
    try:
        proc = run_tool(tool, ["--version"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    text = f"{proc.stdout}\n{proc.stderr}"
    match = _VERSION_RE.search(text)
    tool.version = match.group(1) if match else None
    return tool.version


def describe(tool: LocatedTool) -> str:
    """给 doctor / 日志用的一行描述。"""
    if tool.source == "module":
        where = f"installed ({tool.spec.module})"
    else:
        where = tool.pythonpath or tool.argv[0]
    return f"{tool.spec.cli:10s} {tool.source:9s} {where}"
