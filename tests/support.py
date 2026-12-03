"""测试共用的脚手架：路径、最小 agent、最小 cassette。"""
from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from replaykit.cassette import build_cassette  # noqa: E402

MODEL = "gpt-4o-mini"

#: 最小 agent：打一次非流式请求，打印回答；可选尝试一次外网（验证 egress 守卫）
MINI_AGENT = '''\
import json, os, sys, urllib.request

url = os.environ["OPENAI_BASE_URL"].rstrip("/")
body = {"model": os.environ.get("MINI_MODEL", "gpt-4o-mini"),
        "messages": [{"role": "user", "content": os.environ.get("MINI_PROMPT", "hi")}],
        "stream": False}
request = urllib.request.Request(url + "/chat/completions",
                                data=json.dumps(body).encode(),
                                headers={"Content-Type": "application/json"})
with urllib.request.urlopen(request, timeout=10) as response:
    payload = json.load(response)
print("reply:", payload["choices"][0]["message"]["content"])

if os.environ.get("MINI_TRY_EGRESS") == "1":
    import socket
    try:
        socket.create_connection(("egress.example.com", 80), timeout=2)
        print("egress: allowed")
    except Exception as exc:
        print("egress: blocked", type(exc).__name__)
        sys.exit(0)

if os.environ.get("MINI_TOOL_EVENT") == "1":
    sys.path.insert(0, os.environ["REPLAYKIT_SRC"])
    from replaykit.local import emit, tool_call
    with tool_call("write_file", {"path": "out.txt"}) as call:
        call.result = {"ok": True}
    emit("file.write", path="out.txt", op="write", sha="deadbeef")
'''


def completion_body(content: str = "hello from cassette", model: str = MODEL) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
    }


def request_body(prompt: str = "hi", model: str = MODEL, stream: bool = False) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": stream,
    }


def make_cassette(content: str = "hello from cassette", prompt: str = "hi", **kwargs):
    body = request_body(prompt)
    events = [
        {"event": "session.start", "goal": "测试用"},
        {
            "event": "llm.call",
            "provider": "openai",
            "request": {"model": MODEL, "messages": body["messages"], "stream": False,
                        "raw": body},
            "response": {"status": 200, "body": completion_body(content)},
        },
        {"event": "session.end", "status": "ok"},
    ]
    return build_cassette(events, importer="native", goal="测试用", **kwargs)


def write_mini_agent(directory: Path) -> Path:
    path = directory / "mini_agent.py"
    path.write_text(MINI_AGENT, encoding="utf-8")
    return path
