"""本地事件采集 API —— 让工具调用也进同一条 trace。

服务器只能看到 HTTP；工具（读写文件、跑测试、调 MCP）发生在你的进程里。
三行接入，不需要框架、不需要 monkeypatch::

    from replaykit.local import emit, tool_call

    emit("session.start", goal="修 upload 测试")

    with tool_call("write_file", {"path": "src/a.py"}) as call:
        Path("src/a.py").write_text("...")
        call.result = {"bytes": 12}

未设置 ``REPLAYKIT_EVENT_LOG`` 时全部是 no-op，所以这段代码可以永远留在
业务代码里，只在回放/录制时生效。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping


def enabled() -> bool:
    return bool(os.environ.get("REPLAYKIT_EVENT_LOG"))


def _append(event: Mapping[str, Any]) -> bool:
    path = os.environ.get("REPLAYKIT_EVENT_LOG")
    if not path:
        return False
    try:
        with open(path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def emit(name: str, **fields: Any) -> bool:
    """写一条事件；未开启采集时返回 False（调用方无需判断）。"""
    payload: dict[str, Any] = {"event": name}
    payload.update(fields)
    payload.setdefault("ts", time.time())
    return _append(payload)


def file_sha(path: str | Path) -> str:
    try:
        data = Path(path).read_bytes()
    except OSError:
        return ""
    return hashlib.sha256(data).hexdigest()[:16]


class ToolCall:
    """`tool_call()` 的句柄：退出 with 时把参数、结果、耗时落成一条事件。"""

    def __init__(self, name: str, arguments: Mapping[str, Any] | None = None) -> None:
        self.name = name
        self.arguments = dict(arguments or {})
        self.result: Any = None
        self.ok = True
        self.started = time.time()
        self.error: str = ""

    def fail(self, message: str) -> None:
        self.ok = False
        self.error = message

    def to_event(self) -> dict[str, Any]:
        event = {
            "event": "tool.call",
            "name": self.name,
            "arguments": self.arguments,
            "result": self.result,
            "ok": self.ok,
            "duration_ms": round((time.time() - self.started) * 1000, 3),
        }
        if self.error:
            event["error"] = self.error
        return event


@contextmanager
def tool_call(name: str, arguments: Mapping[str, Any] | None = None) -> Iterator[ToolCall]:
    call = ToolCall(name, arguments)
    try:
        yield call
    except Exception as exc:  # noqa: BLE001 - 记录后原样抛出，不吞异常
        call.fail(f"{type(exc).__name__}: {exc}")
        _append(call.to_event())
        raise
    else:
        _append(call.to_event())


def record_file_op(path: str | Path, op: str = "write") -> None:
    """在写文件之后调用，把文件哈希记进 trace（gate 可用于「不许改 .pem」）。"""
    emit("file.write", path=str(path), op=op, sha=file_sha(path))
