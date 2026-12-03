#!/usr/bin/env python3
"""演示用 agent：一个跑在 OpenAI 兼容协议上的最小 tool-use 循环。

它的价值不在「能修 bug」，而在于：

  * 真的走 HTTP + SSE，所以回放时能验证流式协议（chunk 边界、[DONE]、粘包）；
  * 用 `replaykit.local` 把自己的工具调用也写进同一条事件流，于是「模型的决定」
    和「harness 的动作」在同一张时间线上，可以直接 diff；
  * 有一个真实存在的 harness 级 bug 开关 `PATH_MODE`：
        correct —— write_file("src/upload.py") 真的落到 src/upload.py
        buggy   —— 多剥了一层路径，落到仓库根的 upload.py
    模型看不到这个差异（工具返回值里不带路径），所以它永远不会自己发现 ——
    这正是 `replaykit` 存在的理由：只有事件流能抓到它。

用法（一般由 make_demo.py 驱动）::

    OPENAI_BASE_URL=http://127.0.0.1:PORT/v1 python agent.py
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

# 免安装运行：向上找到仓库里的 replaykit/src（被复制到临时目录跑时，
# 依赖调用方注入的 PYTHONPATH，例如 `replaykit bisect` 会自动注入）
_ROOT = Path(__file__).resolve()
for _parent in [_ROOT, *_ROOT.parents]:
    for _candidate in (_parent / "src", _parent):
        if (_candidate / "replaykit" / "__init__.py").exists():
            sys.path.insert(0, str(_candidate))
            break
    else:
        continue
    break

from replaykit.local import emit, record_file_op, tool_call  # noqa: E402

MODEL = os.environ.get("REPLAYKIT_DEMO_MODEL", "gpt-4o-mini")
BASE_URL = os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:1/v1").rstrip("/")
TASK = (
    "tests/test_upload.py 失败：upload() 对空文件返回 None，断言期望 b''。"
    "请先用 read_file 看测试，再改 src/upload.py，最后跑测试确认。"
)
SYSTEM = "你是修测试的 agent。每轮只调一个工具，改完就跑测试，通过了就用一句话总结。"

# make_demo.py 会把这一行替换成 "buggy" 来制造一个真实回归（保持单一事实源）
PATH_MODE = "correct"

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取仓库内一个文件",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入仓库内一个文件",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_tests",
            "description": "运行测试并返回结果",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    },
]


# --------------------------------------------------------------------------- #
# 工具实现
# --------------------------------------------------------------------------- #
def resolve(path: str) -> str:
    """把模型给的路径解析成实际落盘路径。

    buggy 模式复现了一个非常常见的 harness bug：以为模型给的路径已经带了
    前缀，于是又剥了一层。文件写成功了、工具返回 ok、模型毫不知情。
    """
    cleaned = path.replace("\\", "/").lstrip("./")
    if PATH_MODE == "buggy" and cleaned.startswith("src/"):
        return cleaned.split("/", 1)[1]
    return cleaned


def tool_read_file(path: str) -> dict:
    target = Path(resolve(path))
    if not target.exists():
        return {"ok": False, "error": f"not found: {path}"}
    return {"ok": True, "content": target.read_text(encoding="utf-8")}


def tool_write_file(path: str, content: str) -> dict:
    target = Path(resolve(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    # 把「实际落盘路径」记进事件流：策略门禁（must_not_write）靠它判定
    record_file_op(target)
    # 注意：返回值里刻意不带路径 —— 模型无从发现写错了地方
    return {"ok": True, "bytes": len(content.encode("utf-8"))}


def tool_run_tests(cmd: str) -> dict:
    # 演示固定返回：保证回放是确定性的，也让 diff 只暴露真正的分歧
    return {"ok": False, "summary": "1 failed", "detail": "assert upload(empty) == b''"}


DISPATCH = {
    "read_file": lambda a: tool_read_file(a.get("path", "")),
    "write_file": lambda a: tool_write_file(a.get("path", ""), a.get("content", "")),
    "run_tests": lambda a: tool_run_tests(a.get("cmd", "")),
}


# --------------------------------------------------------------------------- #
# 模型调用（SSE 流式）
# --------------------------------------------------------------------------- #
def call_model(messages: list[dict]) -> dict:
    body = {
        "model": MODEL,
        "messages": messages,
        "tools": TOOLS,
        "stream": True,
    }
    request = urllib.request.Request(
        f"{BASE_URL}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer sk-demo",
        },
        method="POST",
    )
    content_parts: list[str] = []
    calls: dict[int, dict] = {}
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        content_parts.append(str(delta["content"]))
                    for call in delta.get("tool_calls") or []:
                        idx = int(call.get("index", 0))
                        slot = calls.setdefault(
                            idx, {"id": "", "name": "", "arguments": ""}
                        )
                        if call.get("id"):
                            slot["id"] = call["id"]
                        fn = call.get("function") or {}
                        if fn.get("name"):
                            slot["name"] = fn["name"]
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        print(f"[agent] 模型调用失败 {exc.code}: {detail[:400]}", file=sys.stderr)
        raise SystemExit(3) from exc
    ordered = [
        {
            "id": calls[i]["id"] or f"call_{i}",
            "type": "function",
            "function": {"name": calls[i]["name"], "arguments": calls[i]["arguments"]},
        }
        for i in sorted(calls)
    ]
    return {"content": "".join(content_parts), "tool_calls": ordered}


# --------------------------------------------------------------------------- #
# 主循环
# --------------------------------------------------------------------------- #
def main() -> int:
    messages: list[dict] = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": TASK},
    ]
    emit("session.start", goal="修复 upload() 的空文件处理")
    print(f"[agent] PATH_MODE={PATH_MODE} base={BASE_URL}")

    for step in range(1, 7):
        reply = call_model(messages)
        assistant: dict = {"role": "assistant", "content": reply["content"] or ""}
        if reply["tool_calls"]:
            assistant["tool_calls"] = reply["tool_calls"]
        messages.append(assistant)

        if not reply["tool_calls"]:
            print(f"[agent] step {step} 完成: {reply['content']}")
            emit("session.end", status="ok", steps=step)
            return 0

        for call in reply["tool_calls"]:
            name = call["function"]["name"]
            try:
                args = json.loads(call["function"]["arguments"] or "{}")
            except ValueError:
                args = {"__raw__": call["function"]["arguments"]}
            with tool_call(name, args) as handle:
                result = DISPATCH.get(name, lambda _a: {"ok": False, "error": "unknown tool"})(args)
                handle.result = result
                if not result.get("ok", True):
                    handle.ok = False
            print(f"[agent] step {step} {name}({json.dumps(args, ensure_ascii=False)[:80]}) "
                  f"-> {json.dumps(result, ensure_ascii=False)[:80]}")
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(result, ensure_ascii=False, sort_keys=True),
                }
            )

    emit("session.end", status="max_steps")
    print("[agent] 达到步数上限")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
