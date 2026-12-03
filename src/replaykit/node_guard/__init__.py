"""replaykit 注入到 Node 进程的守卫资源（`NODE_OPTIONS=--require guard.cjs`）。"""
from __future__ import annotations

from importlib import resources
from pathlib import Path

GUARD_FILENAME = "guard.cjs"


def guard_source() -> str:
    """读取 guard.cjs 的源码（兼容已安装与 `python run.py` 两种形态）。"""
    try:
        return (resources.files(__package__) / GUARD_FILENAME).read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, AttributeError):
        return (Path(__file__).resolve().parent / GUARD_FILENAME).read_text(encoding="utf-8")
