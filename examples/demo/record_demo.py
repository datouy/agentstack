#!/usr/bin/env python3
"""生成示例 cassette：用「脚本化 provider」录一条等价于生产 trace 的对话。

为什么不用真 API：demo 必须离线、可重复、$0。脚本化 provider 会按剧本返回
模型决策，同时**逐字记录 agent 发来的请求体** —— 于是产出的 cassette 里
指纹与真实 agent 完全一致，回放时一条都不会 miss。

流程::

    复制 workspace 到临时目录
      → 起脚本化 provider（返回剧本、记录请求）
      → 跑 agent.py → 拿到真实请求序列
      → 请求 + 响应 = native trace
      → replaykit.record = 生成 cassette

跑法::

    python examples/demo/record_demo.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from replaykit.cassette import build_cassette, load_cassette, save_cassette  # noqa: E402
from replaykit.server import synthesize_chunks  # noqa: E402

MODEL = "gpt-4o-mini"

#: 剧本：模型在每一步做出的决定。第 1 步看测试，第 2 步改代码，第 3 步跑测试，
#: 第 4 步（看到失败后）再改一版，第 5 步收工 —— 一个真实的、会失败一次的循环。
SCRIPT: list[dict] = [
    {
        "tool": "read_file",
        "arguments": {"path": "tests/test_upload.py"},
    },
    {
        "tool": "write_file",
        "arguments": {
            "path": "src/upload.py",
            "content": (
                "\"\"\"上传模块。\"\"\"\n\n\n"
                "def upload(fileobj):\n"
                "    data = fileobj.read()\n"
                "    return data\n"
            ),
        },
    },
    {
        "tool": "run_tests",
        "arguments": {"cmd": "python -m pytest tests/test_upload.py -q"},
    },
    {
        "tool": "write_file",
        "arguments": {
            "path": "src/upload.py",
            "content": (
                "\"\"\"上传模块。\"\"\"\n\n\n"
                "def upload(fileobj):\n"
                "    data = fileobj.read()\n"
                "    return data if data else b\"\"\n"
            ),
        },
    },
    {
        "text": "已修复：upload() 现在对空文件返回 b''，写入 src/upload.py。",
    },
]


class ScriptedProvider:
    """按顺序吐出剧本的 /v1 端点，并把每个请求原样记下来。"""

    def __init__(self, script: list[dict]) -> None:
        self.script = list(script)
        self.requests: list[dict] = []
        self.responses: list[dict] = []
        self.chunks: list[list[dict]] = []
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self.port = 0

    # -- HTTP ------------------------------------------------------------- #
    def start(self) -> "ScriptedProvider":
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, fmt: str, *args) -> None:  # noqa: A003
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                with provider._lock:
                    index = len(provider.requests)
                    provider.requests.append(body)
                    decision = provider.script[index] if index < len(provider.script) else {"text": "完成"}
                    response = provider._build(decision)
                    provider.responses.append(response)
                    pieces = synthesize_chunks(response, body.get("model", MODEL))
                    provider.chunks.append(pieces)
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for piece in pieces:
                        self.wfile.write(
                            ("data: " + json.dumps(piece, ensure_ascii=False) + "\n\n").encode()
                        )
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                else:
                    data = json.dumps(response, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    # -- 响应构造 ---------------------------------------------------------- #
    @staticmethod
    def _build(decision: dict) -> dict:
        message: dict = {"role": "assistant", "content": decision.get("text", "")}
        finish = "stop"
        if "tool" in decision:
            message["content"] = ""
            message["tool_calls"] = [
                {
                    "id": "call_demo_1",
                    "type": "function",
                    "function": {
                        "name": decision["tool"],
                        "arguments": json.dumps(decision["arguments"], ensure_ascii=False),
                    },
                }
            ]
            finish = "tool_calls"
        return {
            "id": "chatcmpl-demo",
            "object": "chat.completion",
            "created": 0,
            "model": MODEL,
            "choices": [
                {"index": 0, "message": message, "finish_reason": finish}
            ],
        }


def main() -> int:
    workspace = HERE / "workspace"
    cassette_path = HERE / "demo.cassette.json"
    trace_path = HERE / "demo.trace.jsonl"

    workdir = Path(tempfile.mkdtemp(prefix="replaykit-record-"))
    for item in workspace.iterdir():
        target = workdir / item.name
        if item.is_dir():
            shutil.copytree(item, target)
        else:
            shutil.copy2(item, target)

    provider = ScriptedProvider(SCRIPT).start()
    base_url = f"http://127.0.0.1:{provider.port}/v1"
    env = {
        "OPENAI_BASE_URL": base_url,
        "OPENAI_API_KEY": "sk-demo",
        "PATH": __import__("os").environ.get("PATH", ""),
        "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
        "PYTHONPATH": str(PROJECT / "src"),
        "PYTHONIOENCODING": "utf-8",
    }
    try:
        print(f"[record] 脚本化 provider: {base_url}")
        completed = subprocess.run(
            [sys.executable, "agent.py"],
            cwd=str(workdir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        print("[record] --- agent 输出 ---")
        print(completed.stdout.rstrip())
        if completed.returncode != 0:
            print(completed.stderr, file=sys.stderr)
            return completed.returncode
    finally:
        provider.stop()

    if len(provider.requests) != len(SCRIPT):
        print(f"[record] 警告：剧本 {len(SCRIPT)} 步，实际请求 {len(provider.requests)} 次")

    events: list[dict] = [
        {"event": "session.start", "goal": "修复 upload() 的空文件处理"}
    ]
    for request, response, chunks in zip(provider.requests, provider.responses, provider.chunks):
        events.append(
            {
                "event": "llm.call",
                "provider": "openai",
                "request": {
                    "model": request.get("model", MODEL),
                    "messages": request.get("messages", []),
                    "tools": request.get("tools", []),
                    "stream": bool(request.get("stream")),
                    "raw": request,
                },
                "response": {"status": 200, "body": response, "chunks": chunks},
                "meta": {"step": len(events)},
            }
        )
    events.append({"event": "session.end", "status": "ok"})

    trace_text = "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events)
    trace_path.write_text(trace_text, encoding="utf-8")

    cassette = build_cassette(
        events,
        source_path=trace_path,
        importer="native",
        goal="修复 upload() 的空文件处理（录制自失败的线上运行）",
    )
    save_cassette(cassette, cassette_path)
    reloaded = load_cassette(cassette_path)

    print(f"[record] trace    -> {trace_path}")
    print(f"[record] cassette -> {cassette_path}")
    print(
        f"[record] interactions={len(reloaded.interactions)} "
        f"stream={sum(1 for i in reloaded.interactions if i.stream)} "
        f"digest={reloaded.data['digest']}"
    )
    print(f"[record] 校验: {'通过' if not reloaded.validate() else reloaded.validate()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
