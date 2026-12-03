"""capture（录制代理）与 suite（套件门禁）。"""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from support import completion_body, make_cassette, request_body, write_mini_agent

from replaykit.capture import CaptureProxy, assemble_openai_chunks, capture
from replaykit.cassette import load_cassette, save_cassette
from replaykit.server import OfflineModelServer
from replaykit.suite import SuiteResult, discover, run_suite


class FakeUpstream:
    """一个「真 provider」替身：会记录请求、返回 JSON 或 SSE。"""

    def __init__(self, content: str = "来自上游的回答", stream_chunks: bool = True) -> None:
        self.content = content
        self.stream_chunks = stream_chunks
        self.requests: list[dict] = []
        self._httpd: ThreadingHTTPServer | None = None
        self.port = 0

    def start(self) -> "FakeUpstream":
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, fmt: str, *args) -> None:  # noqa: A003
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                upstream.requests.append(body)
                completion = completion_body(upstream.content, body.get("model", "m"))
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    chunks = [
                        {"id": "c", "object": "chat.completion.chunk", "created": 0,
                         "model": body.get("model", "m"),
                         "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
                        {"id": "c", "object": "chat.completion.chunk", "created": 0,
                         "model": body.get("model", "m"),
                         "choices": [{"index": 0,
                                      "delta": {"content": upstream.content}}]},
                        {"id": "c", "object": "chat.completion.chunk", "created": 0,
                         "model": body.get("model", "m"),
                         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                    ]
                    for chunk in chunks:
                        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                data = json.dumps(completion).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                payload = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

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


class AssembleTest(unittest.TestCase):
    def test_chunks_round_trip(self) -> None:
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"content": "he"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"content": "llo"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        body = assemble_openai_chunks(chunks, "m")
        self.assertEqual(body["choices"][0]["message"]["content"], "hello")
        self.assertEqual(body["choices"][0]["finish_reason"], "stop")

    def test_tool_call_chunks_are_reassembled(self) -> None:
        chunks = [
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "function": {"name": "read_file", "arguments": '{"pa'}}]},
                "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": 'th":"a.py"}'}}]},
                "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
        body = assemble_openai_chunks(chunks, "m")
        call = body["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "read_file")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"path": "a.py"})


class CaptureTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp = Path(tempfile.mkdtemp(prefix="replaykit-capture-"))
        self.agent = write_mini_agent(self.tmp)
        self.upstream = FakeUpstream().start()
        self.addCleanup(self.upstream.stop)

    def test_capture_then_replay_offline(self) -> None:
        out = self.tmp / "cass" / "demo.cassette.json"
        result = capture(
            [__import__("sys").executable, str(self.agent)],
            out,
            upstream=self.upstream.url,
            cwd=self.tmp,
            goal="录一次真实成功运行",
            timeout=60,
        )
        self.assertEqual(result.interactions, 1)
        self.assertIn("来自上游的回答", result.stdout)
        cassette = load_cassette(out)
        self.assertEqual(cassette.interactions[0].provider, "openai")
        self.assertEqual(cassette.interactions[0].response["body"]["choices"][0]
                         ["message"]["content"], "来自上游的回答")
        self.assertEqual(len(self.upstream.requests), 1)

        # 录完就能离线回放，且不再碰上游
        server = OfflineModelServer(cassette, port=0).start()
        self.addCleanup(server.stop)
        import urllib.request

        body = request_body()
        request = urllib.request.Request(
            f"{server.openai_base_url}/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            served = json.load(response)
        self.assertEqual(served["choices"][0]["message"]["content"], "来自上游的回答")
        self.assertEqual(server.summary()["unmatched"], 0)

    def test_stream_is_recorded_as_chunks(self) -> None:
        out = self.tmp / "cass" / "stream.cassette.json"
        capture(
            [__import__("sys").executable, "-c",
             "import json,os,urllib.request\n"
             "url=os.environ['OPENAI_BASE_URL']\n"
             "body={'model':'m','messages':[{'role':'user','content':'hi'}],'stream':True}\n"
             "r=urllib.request.Request(url+'/chat/completions',data=json.dumps(body).encode(),"
             "headers={'Content-Type':'application/json'})\n"
             "print(len(urllib.request.urlopen(r,timeout=10).read()))\n"],
            out,
            upstream=self.upstream.url,
            cwd=self.tmp,
            timeout=60,
        )
        cassette = load_cassette(out)
        interaction = cassette.interactions[0]
        self.assertTrue(interaction.stream)
        self.assertGreaterEqual(len(interaction.response["chunks"]), 3)
        self.assertEqual(interaction.response["body"]["choices"][0]["message"]["content"],
                         "来自上游的回答")

    def test_no_requests_raises_with_hint(self) -> None:
        out = self.tmp / "empty.json"
        with self.assertRaises(RuntimeError):
            capture([__import__("sys").executable, "-c", "print('no network')"],
                    out, upstream=self.upstream.url, cwd=self.tmp, timeout=60)

    def test_proxy_env_points_at_itself(self) -> None:
        proxy = CaptureProxy(self.upstream.url).start()
        self.addCleanup(proxy.stop)
        env = proxy.env()
        self.assertTrue(env["OPENAI_BASE_URL"].endswith("/v1"))
        self.assertIn(str(proxy.port), env["ANTHROPIC_BASE_URL"])


class SuiteTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self.tmp = Path(tempfile.mkdtemp(prefix="replaykit-suite-"))
        self.agent = write_mini_agent(self.tmp)
        self.cassettes = self.tmp / "cassettes"
        self.cassettes.mkdir()
        save_cassette(make_cassette(content="命中"), self.cassettes / "a.cassette.json")
        save_cassette(make_cassette(content="不该出现", prompt="别的 prompt"),
                      self.cassettes / "b.cassette.json")

    def test_discover_finds_cassette_files(self) -> None:
        found = discover(self.cassettes)
        self.assertEqual([p.name for p in found], ["a.cassette.json", "b.cassette.json"])

    def test_suite_runs_all_and_reports_failures(self) -> None:
        result = run_suite(
            discover(self.cassettes),
            [__import__("sys").executable, str(self.agent)],
            cwd=self.tmp,
            timeout=60,
        )
        self.assertEqual(len(result.entries), 2)
        self.assertFalse(result.passed)
        self.assertEqual(result.exit_code, 1)
        failed = [e.name for e in result.failed_entries]
        self.assertEqual(failed, ["b.cassette.json"])
        self.assertIn("1 failed", result.render_text())

    def test_suite_renderers_are_valid(self) -> None:
        import xml.etree.ElementTree as ET

        result = run_suite(
            discover(self.cassettes),
            [__import__("sys").executable, str(self.agent)],
            cwd=self.tmp,
            timeout=60,
        )
        sarif = json.loads(result.render("sarif"))
        self.assertEqual(sarif["version"], "2.1.0")
        self.assertTrue(sarif["runs"][0]["results"])
        root = ET.fromstring(result.render("junit"))
        self.assertEqual(root.tag, "testsuites")
        self.assertEqual(int(root.attrib["tests"]), 2)
        markdown = result.render("markdown")
        self.assertIn("a.cassette.json", markdown)
        self.assertIn("b.cassette.json", markdown)

    def test_broken_cassette_does_not_abort_suite(self) -> None:
        (self.cassettes / "c.cassette.json").write_text("{not json", encoding="utf-8")
        result = run_suite(
            discover(self.cassettes),
            [__import__("sys").executable, str(self.agent)],
            cwd=self.tmp,
            timeout=60,
        )
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(len(result.entries), 2)
        self.assertFalse(result.passed)

    def test_all_green_exits_zero(self) -> None:
        only = self.cassettes / "a.cassette.json"
        result = run_suite([only], [__import__("sys").executable, str(self.agent)],
                           cwd=self.tmp, timeout=60)
        self.assertTrue(result.passed)
        self.assertEqual(result.exit_code, 0)
        self.assertIsInstance(result, SuiteResult)


if __name__ == "__main__":
    unittest.main()
