"""真第三方客户端：用官方 OpenAI SDK 走 capture → 离线回放。

手写 urllib 只能证明协议通；真 SDK 会带重试、连接池、自己的 SSE 解析器、
`Authorization` 头与超时策略 —— 它能不能被 cassette 伺候，才是用户关心的问题。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from support import SRC  # noqa: F401  (注入 sys.path)

from replaykit.capture import capture
from replaykit.cassette import load_cassette
from replaykit.runner import run_agent

try:  # 示例依赖是可选的，没装就跳过
    import openai  # noqa: F401

    HAS_OPENAI = True
except ImportError:  # pragma: no cover
    HAS_OPENAI = False

PROJECT = Path(__file__).resolve().parents[1]
AGENT = PROJECT / "examples" / "real-sdk" / "agent.py"


class ToolCallingProvider:
    """一个会返回 tool_call 的 SSE provider（扮演真 OpenAI 端点）。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self._httpd: ThreadingHTTPServer | None = None
        self.port = 0

    def start(self) -> "ToolCallingProvider":
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, fmt: str, *args) -> None:  # noqa: A003
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                provider.requests.append(body)
                model = body.get("model", "gpt-4o-mini")
                base = {"id": "chatcmpl-real", "object": "chat.completion.chunk",
                        "created": 0, "model": model}
                chunks = [
                    {**base, "choices": [{"index": 0, "delta": {"role": "assistant"},
                                          "finish_reason": None}]},
                    {**base, "choices": [{"index": 0, "delta": {"tool_calls": [{
                        "index": 0, "id": "call_sdk_1", "type": "function",
                        "function": {"name": "read_file",
                                     "arguments": '{"path": "tests/test_upload.py"}'}}]},
                        "finish_reason": None}]},
                    {**base, "choices": [{"index": 0, "delta": {},
                                          "finish_reason": "tool_calls"}]},
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


@unittest.skipUnless(HAS_OPENAI, "需要 openai SDK（pip install openai）")
@unittest.skipUnless(AGENT.exists(), "缺少 examples/real-sdk/agent.py")
class RealSdkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="replaykit-sdk-"))
        self.provider = ToolCallingProvider().start()
        self.addCleanup(self.provider.stop)

    def test_capture_then_replay_with_official_sdk(self) -> None:
        out = self.tmp / "sdk.cassette.json"
        captured = capture(
            [sys.executable, str(AGENT)],
            out,
            upstream=self.provider.url,
            cwd=self.tmp,
            goal="真 SDK 的 capture 回归",
            timeout=120,
        )
        self.assertEqual(captured.interactions, 1)
        self.assertIn("read_file", captured.stdout)

        cassette = load_cassette(out)
        interaction = cassette.interactions[0]
        self.assertTrue(interaction.stream, "SDK 走的是流式")
        self.assertEqual(interaction.response["body"]["choices"][0]["message"]
                         ["tool_calls"][0]["function"]["name"], "read_file")

        # 回放：真 SDK + 断网
        replay = run_agent(
            cassette,
            [sys.executable, str(AGENT)],
            cwd=self.tmp,
            run_dir=self.tmp / "run",
            timeout=120,
        )
        self.assertEqual(replay.exit_code, 0, replay.stderr)
        self.assertEqual(replay.unmatched, [], "真 SDK 的请求必须命中 cassette")
        self.assertIn("read_file", replay.stdout)
        # 只打了一次上游请求：回放没有再碰真 provider
        self.assertEqual(len(self.provider.requests), 1)


if __name__ == "__main__":
    unittest.main()
