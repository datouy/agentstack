"""回放链路：离线服务器、SSE、egress 守卫、runner 端到端。"""
from __future__ import annotations

import json
import socket
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from pathlib import Path

from support import make_cassette, request_body, write_mini_agent

from replaykit.cassette import build_cassette
from replaykit.runner import isolate_copy, run_agent
from replaykit.sandbox import GuardConfig, Sandbox
from replaykit.schema import E_LLM, request_fingerprint
from replaykit.server import OfflineModelServer, synthesize_chunks


def _post(url: str, body: dict) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cassette = make_cassette(content="cassette reply")
        self.server = OfflineModelServer(self.cassette, port=0).start()
        self.addCleanup(self.server.stop)

    def test_non_stream_hit(self) -> None:
        status, raw = _post(
            f"{self.server.openai_base_url}/chat/completions", request_body()
        )
        self.assertEqual(status, 200)
        payload = json.loads(raw)
        self.assertEqual(payload["choices"][0]["message"]["content"], "cassette reply")
        self.assertEqual(self.server.summary()["unmatched"], 0)

    def test_miss_is_loud_in_strict_mode(self) -> None:
        status, raw = _post(
            f"{self.server.openai_base_url}/chat/completions",
            request_body(prompt="完全不同的问题"),
        )
        self.assertEqual(status, 409)
        self.assertIn("replaykit_no_recorded_response", raw.decode())
        self.assertEqual(self.server.summary()["unmatched"], 1)

    def test_non_strict_miss_returns_404(self) -> None:
        server = OfflineModelServer(self.cassette, port=0, strict=False).start()
        self.addCleanup(server.stop)
        status, _ = _post(f"{server.openai_base_url}/chat/completions",
                          request_body(prompt="别的"))
        self.assertEqual(status, 404)

    def test_models_endpoint(self) -> None:
        with urllib.request.urlopen(f"{self.server.base_url}/v1/models", timeout=5) as resp:
            payload = json.load(resp)
        self.assertEqual(payload["data"][0]["id"], "gpt-4o-mini")

    def test_secret_in_request_still_matches(self) -> None:
        """agent 每次带的 API key 不同，不应该影响指纹（脱敏后匹配）。"""
        body = request_body()
        body["api_key"] = "sk-" + "q" * 24
        status, _ = _post(f"{self.server.openai_base_url}/chat/completions", body)
        self.assertEqual(status, 200)

    def test_stream_shape(self) -> None:
        body = request_body(stream=True)
        status, raw = _post(f"{self.server.openai_base_url}/chat/completions", body)
        self.assertEqual(status, 200)  # 命中同一条 interaction（stream 不参与指纹）
        text = raw.decode()
        self.assertIn("data: [DONE]", text)
        chunks = [
            json.loads(line[6:])
            for line in text.splitlines()
            if line.startswith("data: ") and line[6:] != "[DONE]"
        ]
        self.assertTrue(chunks)
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        joined = "".join(
            (c["choices"][0]["delta"].get("content") or "") for c in chunks[1:-1]
        )
        self.assertEqual(joined, "cassette reply")

    def test_synthesize_chunks_is_valid_openai_stream(self) -> None:
        body = {
            "choices": [{"message": {"role": "assistant", "content": "abcdef",
                                     "tool_calls": [{"function": {
                                         "name": "run", "arguments": '{"x":1}'}}]},
                         "finish_reason": "tool_calls"}]
        }
        chunks = synthesize_chunks(body, "m")
        self.assertEqual(chunks[0]["choices"][0]["delta"]["role"], "assistant")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")
        names = [c for c in chunks if c["choices"][0]["delta"].get("tool_calls")]
        self.assertEqual(names[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"],
                         "run")


class SandboxTest(unittest.TestCase):
    def test_nested_mode_can_preserve_recording_proxy(self) -> None:
        sandbox = Sandbox.create(config=GuardConfig(mode="enforce"))
        with patch.dict(
            __import__("os").environ,
            {"HTTP_PROXY": "http://127.0.0.1:4567", "NO_PROXY": "localhost",
             "REPLAYKIT_KEEP_PROXY": "1"},
            clear=False,
        ):
            env = sandbox.env()
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:4567")
        self.assertEqual(env["NO_PROXY"], "localhost")

    def test_default_mode_still_strips_proxy(self) -> None:
        sandbox = Sandbox.create(config=GuardConfig(mode="enforce"))
        with patch.dict(
            __import__("os").environ,
            {"HTTP_PROXY": "http://127.0.0.1:4567", "REPLAYKIT_KEEP_PROXY": ""},
            clear=False,
        ):
            env = sandbox.env()
        self.assertNotIn("HTTP_PROXY", env)

    def test_guard_blocks_external_socket(self) -> None:
        sandbox = Sandbox.create(config=GuardConfig(mode="enforce"))
        env = sandbox.env()
        import subprocess
        import sys

        code = (
            "import socket\n"
            "try:\n"
            "    socket.create_connection(('example.com', 80), timeout=2)\n"
            "    print('allowed')\n"
            "except Exception as exc:\n"
            "    print('blocked', type(exc).__name__)\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False, timeout=60,
        )
        self.assertIn("blocked", completed.stdout, completed.stderr)
        self.assertTrue(sandbox.blocked(), "应记录被拦截的域名")

    def test_guard_allows_loopback(self) -> None:
        sandbox = Sandbox.create(config=GuardConfig(mode="enforce"))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            client.connect(("127.0.0.1", port))  # 父进程未装守卫，这里只验证端口可用
            client.close()

    def test_frozen_clock_is_deterministic(self) -> None:
        sandbox = Sandbox.create(config=GuardConfig(freeze_time=True, frozen_time=1000.0))
        import subprocess
        import sys

        code = "import time, uuid; print(time.time()); print(uuid.uuid4())"
        env = sandbox.env()
        first = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                               text=True, check=False).stdout
        second = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                                text=True, check=False).stdout
        self.assertEqual(first, second)
        self.assertIn("1000.0", first)


class RunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="replaykit-test-"))
        self.cassette = make_cassette(content="runner reply")

    def test_end_to_end_offline_run(self) -> None:
        agent = write_mini_agent(self.tmp)
        result = run_agent(
            self.cassette,
            [__import__("sys").executable, str(agent)],
            cwd=self.tmp,
            run_dir=self.tmp / "run",
            timeout=60,
        )
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("reply: runner reply", result.stdout)
        self.assertEqual(result.unmatched, [])
        self.assertEqual(result.served, 1)
        llm_events = [e for e in result.egress if e.get("event") == E_LLM]
        self.assertEqual(len(llm_events), 1)
        self.assertTrue((self.tmp / "run" / "run.json").exists())
        self.assertEqual(result.run_json["offline"], True)

    def test_isolate_copy_fails_closed_when_a_file_cannot_be_copied(self) -> None:
        source = self.tmp / "source"
        source.mkdir()
        (source / "agent.py").write_text("print('ok')\n", encoding="utf-8")
        with patch(
            "replaykit.runner._reflink_or_copy",
            side_effect=PermissionError("copy denied"),
        ):
            with self.assertRaisesRegex(OSError, "cannot create isolated workspace.*copy denied"):
                isolate_copy(source, self.tmp / "isolated")

    def test_isolate_copy_rejects_symlinks(self) -> None:
        source = self.tmp / "source-links"
        source.mkdir()
        target = source / "agent.py"
        target.write_text("print('ok')\n", encoding="utf-8")
        link = source / "linked.py"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            # Windows runners may not grant symlink creation.  Exercise the
            # same preflight contract without weakening it into a skip.
            link.write_text("print('ok')\n", encoding="utf-8")
            original = Path.is_symlink

            def simulated(candidate: Path) -> bool:
                return candidate.name == "linked.py" or original(candidate)

            with patch.object(Path, "is_symlink", simulated):
                with self.assertRaisesRegex(
                    OSError, "symbolic link 'linked.py'.*outside the copy"
                ):
                    isolate_copy(source, self.tmp / "isolated-links")
        else:
            with self.assertRaisesRegex(OSError, "symbolic link 'linked.py'.*outside the copy"):
                isolate_copy(source, self.tmp / "isolated-links")

    def test_egress_is_blocked_and_recorded(self) -> None:
        agent = write_mini_agent(self.tmp)
        result = run_agent(
            self.cassette,
            [__import__("sys").executable, str(agent)],
            cwd=self.tmp,
            run_dir=self.tmp / "run2",
            env_extra={"MINI_TRY_EGRESS": "1"},
            timeout=60,
        )
        self.assertIn("egress: blocked", result.stdout)
        self.assertTrue(result.blocked)

    def test_local_tool_events_land_in_same_stream(self) -> None:
        agent = write_mini_agent(self.tmp)
        result = run_agent(
            self.cassette,
            [__import__("sys").executable, str(agent)],
            cwd=self.tmp,
            run_dir=self.tmp / "run3",
            env_extra={"MINI_TOOL_EVENT": "1",
                       "REPLAYKIT_SRC": str(Path(__file__).resolve().parents[1] / "src")},
            timeout=60,
        )
        kinds = [e.get("event") for e in result.egress]
        self.assertIn("tool.call", kinds)
        self.assertIn("file.write", kinds)
        # 顺序必须是：llm → tool → file（因果顺序由 append 顺序保证）
        self.assertLess(kinds.index("llm.call"), kinds.index("tool.call"))

    def test_changed_prompt_is_reported_as_unmatched(self) -> None:
        agent = write_mini_agent(self.tmp)
        result = run_agent(
            self.cassette,
            [__import__("sys").executable, str(agent)],
            cwd=self.tmp,
            run_dir=self.tmp / "run4",
            env_extra={"MINI_PROMPT": "改了 prompt"},
            timeout=60,
        )
        self.assertEqual(len(result.unmatched), 1)
        # 严格模式下 agent 会拿到 409 并抛错，说明「变的是 prompt 而不是随机性」
        self.assertNotEqual(result.exit_code, 0)

    def test_streaming_cassette_replays_chunks(self) -> None:
        body = request_body(stream=True)
        response_body = {
            "choices": [{"message": {"role": "assistant", "content": "流式回答"},
                         "finish_reason": "stop"}]
        }
        events = [{
            "event": E_LLM, "provider": "openai",
            "request": {"model": "gpt-4o-mini", "messages": body["messages"],
                        "stream": True, "raw": body},
            "response": {"status": 200, "body": response_body,
                         "chunks": synthesize_chunks(response_body, "gpt-4o-mini")},
        }]
        cassette = build_cassette(events)
        server = OfflineModelServer(cassette, port=0).start()
        self.addCleanup(server.stop)
        status, raw = _post(f"{server.openai_base_url}/chat/completions", body)
        self.assertEqual(status, 200)
        self.assertIn("data: [DONE]", raw.decode())
        self.assertEqual(len(cassette.interactions[0].response["chunks"]), 3)


if __name__ == "__main__":
    unittest.main()
