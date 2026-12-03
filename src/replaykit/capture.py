"""capture —— 录制代理：把「真实跑一次」变成 cassette，语言无关。

在此之前，replaykit 的第一个命令是 `record --trace <别人导出的文件>`：用户得先装
Langfuse / 配 OTel / 从某个平台导出。这个摩擦点足够劝退 90% 的人。

`capture` 把这一步变成一句话：

    replaykit capture --out cassettes/prod-fail.json -- python agent.py

它起一个本地代理，把 `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` 指过去，字节流原样
转发给真正的 provider，同时把每个请求/响应（含 SSE chunk）记下来。于是：

  * **任何语言**都能录（Node / Go / Rust / Java / 甚至 curl），因为它只认 HTTP；
  * 不需要改 agent 一行代码（只要它的 base_url 可配）；
  * 录完立刻能用 `replaykit run` 离线重放，指纹与录制时逐字节一致。

录到的只有请求体与响应体，不含 Authorization 之类的头；写盘前还会过一遍
结构感知脱敏。
"""
from __future__ import annotations

import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from .cassette import build_cassette, redact_payload, save_cassette
from .cassette import Cassette
from .schema import E_LLM, canonical

DEFAULT_UPSTREAM = "https://api.openai.com"
HOP_BY_HOP = {
    "host", "content-length", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
    "accept-encoding",  # 强制 identity，否则拿不到可解析的 SSE / JSON
}


def provider_of(path: str) -> str:
    path = path.split("?")[0]
    if "/messages" in path:
        return "anthropic"
    if "/completions" in path or "/responses" in path or "/embeddings" in path:
        return "openai"
    return "openai"


def assemble_openai_chunks(chunks: Sequence[Mapping[str, Any]], model: str) -> dict[str, Any]:
    """把录到的 SSE chunk 拼回一个等价的非流式响应体。

    回放时两种客户端都要能服务：流式的拿 chunk，非流式的拿 body；语义 diff 也
    只看 body，所以必须拼得回来。
    """
    text_parts: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    finish = ""
    for chunk in chunks:
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                text_parts.append(delta["content"])
            for call in delta.get("tool_calls") or []:
                index = int(call.get("index", 0))
                slot = calls.setdefault(
                    index, {"id": "", "type": "function",
                            "function": {"name": "", "arguments": ""}}
                )
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += str(fn["arguments"])
            if choice.get("finish_reason"):
                finish = str(choice["finish_reason"])
    message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    return {
        "id": "chatcmpl-captured",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish or ("tool_calls" if calls else "stop")}],
    }


def assemble_anthropic_events(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    text = []
    blocks: list[dict[str, Any]] = []
    model = ""
    stop = ""
    for event in events:
        etype = event.get("type")
        if etype == "message_start":
            model = str((event.get("message") or {}).get("model") or model)
        elif etype == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                text.append(str(delta.get("text", "")))
        elif etype == "message_delta":
            stop = str(((event.get("delta") or {}).get("stop_reason")) or stop)
    if text:
        blocks.append({"type": "text", "text": "".join(text)})
    return {"id": "msg_captured", "type": "message", "role": "assistant",
            "model": model, "content": blocks, "stop_reason": stop or "end_turn"}


@dataclass
class CaptureResult:
    cassette: Cassette
    out: Path
    interactions: int
    bytes_in: int
    bytes_out: int
    upstream: str
    duration_ms: float
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    errors: list[str] = field(default_factory=list)

    def render_text(self) -> str:
        size_kb = self.out.stat().st_size / 1024 if self.out.exists() else 0.0
        lines = [
            f"[capture] upstream={self.upstream}",
            f"[capture] interactions={self.interactions} "
            f"request={self.bytes_in / 1024:.1f}KB response={self.bytes_out / 1024:.1f}KB "
            f"cassette={size_kb:.1f}KB dur={self.duration_ms:.0f}ms",
            f"[capture] cassette -> {self.out}",
        ]
        if self.errors:
            lines.append(f"[capture] 警告 {len(self.errors)} 条：{self.errors[0][:160]}")
        return "\n".join(lines)


class _Recorder:
    """线程安全的录制容器：请求进来记请求，响应回来补响应。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.bytes_in = 0
        self.bytes_out = 0
        self.errors: list[str] = []
        self._lock = threading.Lock()

    def add(self, event: dict[str, Any], size_in: int = 0, size_out: int = 0) -> None:
        with self._lock:
            self.events.append(event)
            self.bytes_in += size_in
            self.bytes_out += size_out

    def fail(self, message: str) -> None:
        with self._lock:
            self.errors.append(message)


def _join_upstream(upstream: urlsplit, path: str) -> str:
    base_path = upstream.path.rstrip("/")
    target = path.split("?")[0] if False else path
    if base_path and target.startswith(base_path):
        return target
    if base_path:
        return base_path + "/" + target.lstrip("/")
    return target


class CaptureProxy:
    """把请求原样转发给真 provider，同时录成 cassette 事件。"""

    def __init__(self, upstream: str = DEFAULT_UPSTREAM, host: str = "127.0.0.1",
                 timeout: float = 120.0) -> None:
        self.upstream_raw = upstream.rstrip("/")
        self.upstream = urlsplit(self.upstream_raw)
        self.host = host
        self.timeout = timeout
        self.recorder = _Recorder()
        self.port = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        if self.upstream.scheme not in {"http", "https"}:
            raise ValueError(f"upstream 必须是 http(s)://…，拿到 {upstream!r}")

    # -- 生命周期 ---------------------------------------------------------- #
    def start(self) -> "CaptureProxy":
        handler = _make_handler(self)
        self._httpd = ThreadingHTTPServer((self.host, 0), handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="replaykit-capture", daemon=True)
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

    def __enter__(self) -> "CaptureProxy":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- 环境 --------------------------------------------------------------- #
    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def env(self) -> dict[str, str]:
        base = self.base_url
        return {
            "OPENAI_BASE_URL": f"{base}/v1",
            "OPENAI_API_BASE": f"{base}/v1",
            "ANTHROPIC_BASE_URL": base,
            "OPENROUTER_BASE_URL": f"{base}/v1",
            "LITELLM_API_BASE": f"{base}/v1",
            "OLLAMA_HOST": base,
            "REPLAYKIT_CAPTURE_URL": base,
            "REPLAYKIT_BASE_URL": base,  # 与回放侧同名，agent 侧代码不用分情况
        }

    # -- 转发 --------------------------------------------------------------- #
    def forward(self, method: str, path: str, body: bytes,
                headers: Mapping[str, str]) -> tuple[int, dict[str, str], bytes,
                                                     list[dict[str, Any]], list[dict[str, Any]]]:
        """返回 (status, headers, body, chunks, anthropic_events)。"""
        conn_cls = (http.client.HTTPSConnection if self.upstream.scheme == "https"
                    else http.client.HTTPConnection)
        kwargs: dict[str, Any] = {"timeout": self.timeout}
        if self.upstream.scheme == "https":
            kwargs["context"] = ssl.create_default_context()
        conn = conn_cls(self.upstream.hostname or "localhost",
                        self.upstream.port, **kwargs)
        target = _join_upstream(self.upstream, path)
        clean_headers = {k: v for k, v in headers.items() if k.lower() not in HOP_BY_HOP}
        clean_headers["Accept-Encoding"] = "identity"
        try:
            conn.request(method, target, body=body or None, headers=clean_headers)
            response = conn.getresponse()
            status = response.status
            out_headers = {k: v for k, v in response.getheaders()
                           if k.lower() not in HOP_BY_HOP}
            ctype = response.getheader("Content-Type", "") or ""
            if "text/event-stream" in ctype:
                return status, out_headers, b"", [], self._drain_sse(response)
            data = response.read()
            return status, out_headers, data, [], []
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _drain_sse(response: Any) -> list[dict[str, Any]]:
        return []  # 由 handler 在转发时顺带解析（见 _stream_and_record）


def _make_handler(proxy: CaptureProxy) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"
        server_version = "replaykit-capture/0.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return

        # -- 转发 ---------------------------------------------------------- #
        def _upstream_call(self, method: str, body: bytes):
            conn_cls = (http.client.HTTPSConnection
                        if proxy.upstream.scheme == "https" else http.client.HTTPConnection)
            kwargs: dict[str, Any] = {"timeout": proxy.timeout}
            if proxy.upstream.scheme == "https":
                kwargs["context"] = ssl.create_default_context()
            conn = conn_cls(proxy.upstream.hostname or "localhost",
                            proxy.upstream.port, **kwargs)
            target = _join_upstream(proxy.upstream, self.path)
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP_BY_HOP}
            headers["Accept-Encoding"] = "identity"
            conn.request(method, target, body=body or None, headers=headers)
            return conn, conn.getresponse()

        def _record_local_events(self) -> None:
            """非 Python agent 上报的工具事件：录制阶段也收，且不转发给上游。"""
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = {}
            items = body.get("events") if isinstance(body.get("events"), list) else [body]
            accepted = 0
            for event in items:
                if not isinstance(event, dict) or not event.get("event"):
                    continue
                event.setdefault("reported_by", "agent")
                proxy.recorder.add(event)
                accepted += 1
            payload = json.dumps({"ok": True, "accepted": accepted}).encode()
            self._relay_headers(202, {"Content-Type": "application/json"},
                                {"Content-Length": str(len(payload))})
            self.wfile.write(payload)

        def _relay_headers(self, status: int, headers: Mapping[str, str],
                           extra: Mapping[str, str] | None = None) -> None:
            self.send_response(status)
            for key, value in headers.items():
                if key.lower() in HOP_BY_HOP:
                    continue
                self.send_header(key, value)
            self.send_header("Connection", "close")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/__replaykit/events":
                self._record_local_events()
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                request_body = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                request_body = {}
            provider = provider_of(self.path)
            try:
                conn, response = self._upstream_call("POST", raw)
            except Exception as exc:  # noqa: BLE001 - 上游失败必须原样告诉 agent
                proxy.recorder.fail(f"upstream error {self.path}: {exc}")
                payload = json.dumps({"error": {"message": f"replaykit capture: {exc}"}}).encode()
                self._relay_headers(502, {"Content-Type": "application/json"})
                self.wfile.write(payload)
                return

            try:
                status = response.status
                out_headers = {k: v for k, v in response.getheaders()}
                ctype = (response.getheader("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    self._stream(response, provider, self.path, request_body, status,
                                 out_headers)
                    return
                data = response.read()
                self._relay_headers(status, out_headers,
                                    {"Content-Length": str(len(data))})
                self.wfile.write(data)
                self._record(provider, self.path, request_body, status, data, [])
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        # -- SSE：边转发边解析 --------------------------------------------- #
        def _stream(self, response: Any, provider: str, path: str,
                    request_body: Mapping[str, Any], status: int,
                    headers: Mapping[str, str]) -> None:
            self._relay_headers(status, headers)
            chunks: list[dict[str, Any]] = []
            events: list[dict[str, Any]] = []
            buffer = b""
            while True:
                line = response.readline()
                if not line:
                    break
                self.wfile.write(line)
                self.wfile.flush()
                buffer += line
                while b"\n\n" in buffer:
                    block, buffer = buffer.split(b"\n\n", 1)
                    text = block.decode("utf-8", "replace")
                    payload_text = ""
                    for row in text.splitlines():
                        if row.startswith("data:"):
                            payload_text += row[5:].strip()
                    if not payload_text or payload_text == "[DONE]":
                        continue
                    try:
                        parsed = json.loads(payload_text)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict):
                        if parsed.get("type"):
                            events.append(parsed)
                        else:
                            chunks.append(parsed)
            if provider == "anthropic" and events:
                body = assemble_anthropic_events(events)
            else:
                body = assemble_openai_chunks(
                    chunks, str(request_body.get("model") or "")
                )
            payload = json.dumps(body, ensure_ascii=False).encode()
            self._record(provider, path, request_body, status, payload, chunks or events)

        def _record(self, provider: str, path: str, request_body: Mapping[str, Any],
                    status: int, response_body: bytes, chunks: Sequence[dict[str, Any]]) -> None:
            try:
                body = json.loads(response_body.decode("utf-8")) if response_body else {}
            except ValueError:
                body = {"__raw__": response_body.decode("utf-8", "replace")}
            event = {
                "event": E_LLM,
                "provider": provider,
                "captured": {"path": path, "status": status},
                "request": {
                    "model": str(request_body.get("model") or ""),
                    "messages": request_body.get("messages") or [],
                    "tools": request_body.get("tools") or [],
                    "stream": bool(request_body.get("stream")),
                    "raw": dict(request_body),
                },
                "response": {"status": status, "body": body, "chunks": list(chunks)},
            }
            proxy.recorder.add(
                event,
                size_in=len(json.dumps(request_body, ensure_ascii=False).encode()),
                size_out=len(response_body),
            )
            n = len(proxy.recorder.events)
            if sys.stderr.isatty():  # 管道/CI 里别刷进度条，免得污染日志
                sys.stderr.write(
                    f"\r[capture] 已录 {n} 次请求 · {provider} {path[:48]:<48}"
                )
                sys.stderr.flush()

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?")[0] in {"/healthz", "/"}:
                self._relay_headers(200, {"Content-Type": "application/json"},
                                    {"Content-Length": "26"})
                self.wfile.write(b'{"ok": true, "capture": 1}')
                return
            try:
                conn, response = self._upstream_call("GET", b"")
            except Exception as exc:  # noqa: BLE001
                proxy.recorder.fail(f"upstream GET {self.path}: {exc}")
                self._relay_headers(502, {"Content-Type": "application/json"})
                self.wfile.write(b'{"error": {"message": "replaykit capture: upstream failed"}}')
                return
            try:
                data = response.read()
                self._relay_headers(response.status,
                                    {k: v for k, v in response.getheaders()},
                                    {"Content-Length": str(len(data))})
                self.wfile.write(data)
            finally:
                conn.close()

    return Handler


def capture(
    command: Sequence[str] | None,
    out: str | Path,
    *,
    upstream: str = DEFAULT_UPSTREAM,
    goal: str = "",
    cwd: str | Path | None = None,
    timeout: float = 900.0,
    compact: bool = True,
    settle: float = 0.2,
) -> CaptureResult:
    """跑一次真实命令并录制，产出 cassette。`command=None` 时服务到 Ctrl+C。"""
    started = time.time()
    proxy = CaptureProxy(upstream).start()
    env = dict(os.environ)
    env.update(proxy.env())
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    exit_code = 0
    stdout = ""
    stderr = ""
    try:
        if command:
            completed = subprocess.run(
                list(command),
                cwd=str(Path(cwd) if cwd else Path.cwd()),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            exit_code = int(completed.returncode)
            stdout, stderr = completed.stdout or "", completed.stderr or ""
        else:
            sys.stderr.write(
                f"[capture] 代理已就绪: {proxy.base_url}\n"
                f"[capture] 把 agent 的 base_url 指过来，然后 Ctrl+C 结束录制\n"
            )
            try:
                while True:
                    time.sleep(0.2)
            except KeyboardInterrupt:
                pass
        if settle:
            time.sleep(settle)  # 让最后几个请求落盘
    finally:
        proxy.stop()

    events = list(proxy.recorder.events)
    path = Path(out)
    if not events:
        raise RuntimeError(
            "没有录到任何请求。检查：agent 是否真的用了 OPENAI_BASE_URL / ANTHROPIC_BASE_URL；"
            "SDK 是否把它写死在代码里"
        )
    cassette = build_cassette(
        events, source_path=path, importer="capture", goal=goal,
        compact=compact,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    save_cassette(cassette, path)
    return CaptureResult(
        cassette=cassette,
        out=path,
        interactions=len(cassette.interactions),
        bytes_in=proxy.recorder.bytes_in,
        bytes_out=proxy.recorder.bytes_out,
        upstream=upstream,
        duration_ms=(time.time() - started) * 1000.0,
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        errors=list(proxy.recorder.errors),
    )
