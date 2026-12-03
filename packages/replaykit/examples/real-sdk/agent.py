#!/usr/bin/env python3
"""用**真实 OpenAI SDK**（不是手写 urllib）走一遍 capture → 离线回放。

为什么要有这个例子：手写 HTTP 只能证明协议通；真 SDK 会额外带来重试、连接池、
自己的 SSE 解析器、`extra_headers`、超时与重试策略 —— 这些才是「别人的代码能不能
被你的 cassette 伺候」的真实考验。

用法::

    # 录（需要真 key，或者对着一个本地假 provider）
    replaykit capture --out real-sdk.cassette.json --verify -- python examples/real-sdk/agent.py

    # 放（断网、$0）
    replaykit run --cassette real-sdk.cassette.json -- python examples/real-sdk/agent.py

依赖：`pip install openai`（这是**唯一一个**允许引入第三方依赖的示例）。
"""
from __future__ import annotations

import json
import os
import sys

try:
    from openai import OpenAI
except ImportError:  # pragma: no cover - 示例依赖可选
    print("[real-sdk] 需要先 pip install openai", file=sys.stderr)
    raise SystemExit(2)

MODEL = os.environ.get("REPLAYKIT_DEMO_MODEL", "gpt-4o-mini")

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
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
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

SYSTEM = "你是修测试的 agent。每轮只调一个工具，改完就跑测试，通过了就用一句话总结。"
TASK = (
    "tests/test_upload.py 失败：upload() 对空文件返回 None，断言期望 b''。"
    "请先用 read_file 看测试，再改 src/upload.py，最后跑测试确认。"
)


def main() -> int:
    client = OpenAI(
        base_url=os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:1/v1"),
        api_key=os.environ.get("OPENAI_API_KEY", "sk-real-sdk-demo"),
        max_retries=1,
        timeout=30.0,
    )
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": TASK},
    ]
    print(f"[real-sdk] openai sdk -> {client.base_url}")

    stream = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        tools=TOOLS,
        stream=True,
    )

    text_parts: list[str] = []
    calls: list[dict] = []
    for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta.content:
            text_parts.append(delta.content)
        for call in delta.tool_calls or []:
            index = call.index or 0
            while len(calls) <= index:
                calls.append({"id": "", "name": "", "arguments": ""})
            if call.id:
                calls[index]["id"] = call.id
            if call.function and call.function.name:
                calls[index]["name"] = call.function.name
            if call.function and call.function.arguments:
                calls[index]["arguments"] += call.function.arguments

    print(f"[real-sdk] 文本: {''.join(text_parts)[:120]!r}")
    for call in calls:
        print(f"[real-sdk] 工具调用: {call['name']}({call['arguments'][:120]})")
    if not calls and not text_parts:
        print("[real-sdk] 什么都没拿到", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
