"""离线模型服务器 —— 回放的引擎。

它不是「LLM mock server」（那个赛道已被 VidaiMock 之类占住），而是
**cassette 的播放器**：只回答 cassette 里真实录制过的请求，流式响应按录制
的 chunk 边界重放，未命中就明确报错而不是「编一个看起来合理的回答」。

关键取舍：
  * 匹配用请求指纹（provider + model + messages + tools），不是顺序索引 ——
    所以 agent 内部并发、重试、跳过某步都不会把 fixture 串味。
  * 未命中默认 409（严格），并把请求原文记进 `unmatched.jsonl`，方便判断
    是「prompt 真的变了」还是「只是模型名变了」。
  * SSE 按 chunk 回放：流式协议的 bug（丢 chunk、粘包、提前 EOF）必须能被复现，
    否则你修不了 SO 77605798 那类问题。
"""
from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cassette import Cassette, redact_payload
from .schema import E_LLM, canonical, request_fingerprint

OPENAI_PATHS = {
    "/v1/chat/completions",
    "/chat/completions",
    "/v1/completions",
    "/completions",
    "/v1/responses",
    "/responses",
}
ANTHROPIC_PATHS = {"/v1/messages", "/messages", "/v1/messages/count_tokens"}


@dataclass
class ServedRequest:
    seq: int
    path: str
    provider: str
    fingerprint: str
    matched: bool
    status: int
    interaction_seq: int | None
    latency_ms: float = 0.0


@dataclass
class ServerState:
    served: list[ServedRequest] = field(default_factory=list)
    unmatched: list[dict[str, Any]] = field(default_factory=list)
    egress: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


def _split_chunks(text: str, size: int = 24) -> list[str]:
    if not text:
        return []
    return [text[i : i + size] for i in range(0, len(text), size)]


def synthesize_chunks(body: Mapping[str, Any], model: str) -> list[dict[str, Any]]:
    """把非流式响应体切成合法的 OpenAI streaming chunk 序列。"""
    choices = body.get("choices") if isinstance(body.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    base = {
        "id": "chatcmpl-replaykit",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": model,
    }
    chunks: list[dict[str, Any]] = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                              "finish_reason": None}]}
    ]
    content = message.get("content")
    if isinstance(content, str):
        for piece in _split_chunks(content):
            chunks.append(
                {**base, "choices": [{"index": 0, "delta": {"content": piece},
                                      "finish_reason": None}]}
            )
    tool_calls = message.get("tool_calls") or []
    for index, call in enumerate(tool_calls if isinstance(tool_calls, list) else []):
        fn = (call or {}).get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = canonical(args or {})
        chunks.append(
            {
                **base,
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": index,
                                    # 有原始 id 就沿用：否则「流式客户端」与「非流式客户端」
                                    # 生成的对话里同一个调用的 id 会不一致，很迷惑
                                    "id": call.get("id") or f"call_replay_{index}",
                                    "type": "function",
                                    "function": {"name": fn.get("name", ""), "arguments": args},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ],
            }
        )
    finish = choice.get("finish_reason") or ("tool_calls" if tool_calls else "stop")
    chunks.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    return chunks


def anthropic_chunks(body: Mapping[str, Any], model: str) -> list[dict[str, Any]]:
    """把 Anthropic messages 响应体切成 SSE 事件序列。"""
    blocks = body.get("content") if isinstance(body.get("content"), list) else []
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_replaykit",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    ]
    for block in blocks:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            for piece in _split_chunks(block["text"]):
                events.append(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": piece},
                    }
                )
    events.append({"type": "content_block_stop", "index": 0})
    events.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": body.get("stop_reason") or "end_turn",
                      "stop_sequence": None},
        }
    )
    events.append({"type": "message_stop"})
    return events


class OfflineModelServer:
    """起一个只认 cassette 的 /v1 端点，并把每个请求写进 egress 事件流。"""

    def __init__(
        self,
        cassette: Cassette,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        strict: bool = True,
        chunk_delay_ms: float = 0.0,
        catch_all: bool = False,
        sink: Path | None = None,
    ) -> None:
        self.cassette = cassette
        self.host = host
        self.port = port
        self.strict = strict
        self.chunk_delay_ms = chunk_delay_ms
        self.catch_all = catch_all
        self.sink = Path(sink) if sink else None
        self.state = ServerState()
        self._index = cassette.index()
        self._relaxed = cassette.relax
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- 生命周期 ----------------------------------------------------------- #
    def start(self) -> "OfflineModelServer":
        handler = _make_handler(self)
        self._httpd = ThreadingHTTPServer((self.host, self.port), handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="replaykit-server",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "OfflineModelServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- 地址 --------------------------------------------------------------- #
    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def openai_base_url(self) -> str:
        return f"{self.base_url}/v1"

    def env(self, provider: str = "openai") -> dict[str, str]:
        """把主流 SDK 的 base_url 环境变量一次配好，agent 代码零改动。"""
        base = self.base_url
        return {
            "OPENAI_BASE_URL": f"{base}/v1",
            "OPENAI_API_BASE": f"{base}/v1",
            "OPENAI_API_KEY": "sk-replaykit-offline",
            "ANTHROPIC_BASE_URL": base,
            "ANTHROPIC_API_KEY": "sk-ant-replaykit-offline",
            "OPENROUTER_BASE_URL": f"{base}/v1",
            "OLLAMA_HOST": base,
            "LITELLM_API_BASE": f"{base}/v1",
            "REPLAYKIT_BASE_URL": base,
        }

    # -- 匹配 --------------------------------------------------------------- #
    def lookup(
        self, provider: str, body: Mapping[str, Any]
    ) -> tuple[Any | None, str, bool]:
        redacted = redact_payload(body)
        strict_key = (provider, request_fingerprint(provider, redacted))
        if strict_key in self._index:
            return self._index[strict_key], strict_key[1], True
        if self._relaxed:
            relaxed = request_fingerprint(provider, redacted, self._relaxed)
            hit = self._index.get((provider, relaxed))
            if hit is not None:
                return hit, relaxed, False
        # 跨 provider 兜底：同一个 agent 可能同时打 openai 与 anthropic 兼容层
        for other in ("openai", "anthropic", "generic"):
            if other == provider:
                continue
            hit = self._index.get((other, request_fingerprint(other, redacted)))
            if hit is not None:
                return hit, hit.request.get("fingerprint", ""), False
        return None, strict_key[1], False

    def record(
        self,
        *,
        path: str,
        provider: str,
        body: Mapping[str, Any],
        interaction: Any | None,
        status: int,
        response_body: Mapping[str, Any],
        chunks: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        with self.state.lock:
            seq = len(self.state.served) + 1
            self.state.served.append(
                ServedRequest(
                    seq=seq,
                    path=path,
                    provider=provider,
                    fingerprint=request_fingerprint(provider, redact_payload(body)),
                    matched=interaction is not None,
                    status=status,
                    interaction_seq=interaction.seq if interaction is not None else None,
                )
            )
            redacted_body = redact_payload(body)
            self.state.egress.append(
                {
                    "event": E_LLM,
                    "provider": provider,
                    "request": {
                        "model": redacted_body.get("model", ""),
                        "messages": redacted_body.get("messages", []),
                        "tools": redacted_body.get("tools", []),
                        "raw": redacted_body,
                    },
                    "response": {
                        "status": status,
                        "body": redact_payload(dict(response_body)),
                        "chunks": [redact_payload(c) for c in chunks],
                    },
                    "meta": {"seq": seq, "matched": interaction is not None},
                }
            )
            if interaction is None:
                self.state.unmatched.append(
                    {
                        "seq": seq,
                        "path": path,
                        "provider": provider,
                        "body": redacted_body,
                    }
                )
            if self.sink is not None:
                # 与进程内 emit 写同一个文件：append 顺序即因果顺序
                try:
                    self.sink.parent.mkdir(parents=True, exist_ok=True)
                    with self.sink.open("a", encoding="utf-8", newline="\n") as handle:
                        handle.write(
                            json.dumps(self.state.egress[-1], ensure_ascii=False,
                                       sort_keys=True) + "\n"
                        )
                except OSError:
                    pass

    def summary(self) -> dict[str, Any]:
        served = len(self.state.served)
        matched = sum(1 for s in self.state.served if s.matched)
        return {
            "served": served,
            "matched": matched,
            "unmatched": served - matched,
            "interactions_in_cassette": len(self.cassette.interactions),
            "offline": True,
        }

    # -- 非 Python 的工具事件上报 -------------------------------------------- #
    def append_local(self, event: Mapping[str, Any]) -> None:
        """接收 agent 主动上报的工具事件（tool.call / file.write / http.call）。

        非 Python 的 agent 用它把「进程内发生了什么」塞进同一条 egress —— 顺序由
        同一个 append 文件保证，于是 diff / gate 对 Node 与 Python 一视同仁。
        """
        payload = redact_payload(dict(event))
        with self.state.lock:
            self.state.egress.append(payload)
            if self.sink is not None:
                try:
                    self.sink.parent.mkdir(parents=True, exist_ok=True)
                    with self.sink.open("a", encoding="utf-8", newline="\n") as handle:
                        handle.write(
                            json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
                        )
                except OSError:
                    pass


def _make_handler(server: OfflineModelServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"
        server_version = "replaykit/0.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return  # 保持终端干净；需要看流量就开 egress.jsonl

        # -- 读请求 ---------------------------------------------------------- #
        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                return {"__raw__": raw.decode("utf-8", "replace")}
            return data if isinstance(data, dict) else {"data": data}

        def _provider(self) -> str:
            path = self.path.split("?")[0]
            if path in ANTHROPIC_PATHS:
                return "anthropic"
            if path in OPENAI_PATHS:
                return "openai"
            if "anthropic" in (self.headers.get("X-Replaykit-Provider") or ""):
                return "anthropic"
            return "openai"

        def _handle_local_events(self) -> None:
            """非 Python agent 上报工具事件：`POST /__replaykit/events`。"""
            body = self._read_json()
            raw_events = body.get("events") if isinstance(body.get("events"), list) else [body]
            accepted = 0
            for event in raw_events:
                if not isinstance(event, dict) or not event.get("event"):
                    continue
                event.setdefault("reported_by", "agent")
                server.append_local(event)
                accepted += 1
            self._send_json(202, {"ok": True, "accepted": accepted})

        def _send_json(self, status: int, payload: Mapping[str, Any],
                       extra_headers: Mapping[str, str] | None = None) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _send_sse_start(self, headers: Mapping[str, str] | None = None) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def _write_sse(self, line: str) -> None:
            self.wfile.write((line + "\n\n").encode("utf-8"))
            self.wfile.flush()
            if server.chunk_delay_ms:
                time.sleep(server.chunk_delay_ms / 1000.0)

        # -- 路由 ------------------------------------------------------------ #
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path in {"/v1/models", "/models"}:
                models = sorted(
                    {
                        str(i.request.get("model") or "unknown")
                        for i in server.cassette.interactions
                        if i.kind == "llm"
                    }
                )
                self._send_json(
                    200,
                    {"object": "list", "data": [{"id": m, "object": "model"} for m in models]},
                )
                return
            if path == "/__replaykit/state":
                self._send_json(200, server.summary())
                return
            if path in {"/healthz", "/health", "/"}:
                self._send_json(200, {"ok": True, "replaykit": True})
                return
            self._send_json(404, {"error": f"replaykit: 未实现的路由 GET {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/__replaykit/events":
                self._handle_local_events()
                return
            if path == "/__replaykit/shutdown":
                self._send_json(200, {"ok": True})
                threading.Thread(target=server.stop, daemon=True).start()
                return
            body = self._read_json()
            provider = self._provider()
            interaction, fingerprint, exact = server.lookup(provider, body)
            wants_stream = bool(body.get("stream")) or provider == "anthropic" and bool(
                body.get("stream")
            )

            if interaction is None:
                status = 409 if server.strict else 404
                payload = {
                    "error": {
                        "type": "replaykit_no_recorded_response",
                        "message": (
                            "replaykit: cassette 里没有这条请求的录制响应"
                            + ("（严格模式）" if server.strict else "")
                        ),
                        "fingerprint": fingerprint,
                        "hint": "请求指纹不匹配 = prompt/模型/工具 schema 变了；"
                                "用 replaykit diff 对比，或用 --relax model 允许换模型",
                    }
                }
                server.record(
                    path=path,
                    provider=provider,
                    body=body,
                    interaction=None,
                    status=status,
                    response_body=payload,
                )
                self._send_json(status, payload)
                return

            response = interaction.response or {}
            status = int(response.get("status", 200) or 200)
            resp_body = response.get("body") if isinstance(response.get("body"), dict) else {}
            recorded_chunks = [
                c for c in (response.get("chunks") or []) if isinstance(c, dict)
            ]

            if wants_stream:
                # 先落 egress 再吐流：保证「服务器已响应」的事件顺序早于 agent 的下一步
                server.record(
                    path=path,
                    provider=provider,
                    body=body,
                    interaction=interaction,
                    status=200,
                    response_body=resp_body,
                    chunks=recorded_chunks,
                )
                self._send_sse_start({"X-Replaykit-Seq": str(interaction.seq)})
                if provider == "anthropic":
                    events = recorded_chunks or anthropic_chunks(resp_body, str(
                        interaction.request.get("model") or ""
                    ))
                    for event in events:
                        self._write_sse(f"event: {event.get('type', 'message')}\ndata: "
                                        + json.dumps(event, ensure_ascii=False))
                else:
                    chunks = recorded_chunks or synthesize_chunks(
                        resp_body, str(interaction.request.get("model") or "")
                    )
                    for chunk in chunks:
                        self._write_sse("data: " + json.dumps(chunk, ensure_ascii=False))
                    self._write_sse("data: [DONE]")
                return

            server.record(
                path=path,
                provider=provider,
                body=body,
                interaction=interaction,
                status=status,
                response_body=resp_body,
                chunks=recorded_chunks,
            )
            if status >= 400:
                self._send_json(status, resp_body)
                return
            self._send_json(status, resp_body, {"X-Replaykit-Seq": str(interaction.seq)})

    return Handler


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def write_egress(path: str | Path, events: Sequence[Mapping[str, Any]]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
    return path
