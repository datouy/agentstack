"""本地可视化查看器 —— 一次 `serve()` 一个进程、只读、零依赖。

为什么需要它：cassette 与 egress.jsonl 都是「人类可读的 JSON」，但定位分歧时
反复 `cat` + 手数第几个事件仍然是体力活。`replaykit view` 把同一份数据渲染成
「左侧时间线 + 右侧详情」的单页：

    GET /             单文件 HTML（内联 CSS/JS，无 CDN、无外部字体）
    GET /api/summary  顶部栏 + 模式判定
    GET /api/events   时间线数据（cassette 模式下 messages 已还原）
    GET /api/diff     DiffResult.to_dict()（diff 模式）
    GET /api/raw      按需取单条原始事件

三条设计红线：

1. 只监听 ``127.0.0.1``，只读不写盘 —— 查看器不产生新状态，关掉即消失；
2. 端点返回的东西就是磁盘上 JSON 里的东西，不做二次加工，避免「UI 骗人」；
3. 压缩引用（``{"$prefix_of": seq, "tail": [...]}``）必须在服务端展开，
   前端永远看到还原后的 messages。
"""
from __future__ import annotations

import json
import threading
import webbrowser
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, urlparse

from .cassette import Cassette, load_cassette
from .diff import DiffResult, diff_events
from .schema import (
    E_FILE,
    E_HTTP,
    E_LLM,
    E_TOOL,
    EXTERNAL_EVENTS,
    load_jsonl,
    semanticize,
)

#: kind → 时间线徽章分组（前端按这个上色：llm 蓝 / tool 紫 / file 绿 / http 橙）
KIND_GROUPS: dict[str, str] = {
    E_LLM: "llm",
    E_TOOL: "tool",
    E_HTTP: "http",
    E_FILE: "file",
}

#: 子命令 help 里引用的用法串（错误信息与空状态提示共用）
USAGE_HINT = (
    "replaykit view --cassette <file>  "
    "或 --egress <file>  "
    "或 --a <base.egress.jsonl> --b <head.egress.jsonl>"
)

_INDEX_CACHE: str | None = None


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _clip(text: Any, limit: int = 96) -> str:
    """压成一行：换行折叠成空格，超长用省略号（时间线只放得下一行）。"""
    flat = " ".join(str(text if text is not None else "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _kind_group(kind: Any) -> str:
    """把 `llm.call` 之类的 kind 收成徽章分组；未知类型原样返回。"""
    text = str(kind or "")
    return KIND_GROUPS.get(text, text.split(".")[0] or "other")


def _primary_arg(arguments: Any) -> str:
    """工具调用里最能说明问题的那一个参数（path > cmd > 第一个非空标量）。"""
    if not isinstance(arguments, Mapping):
        return ""
    for key in ("path", "file", "cmd", "command", "url", "query", "name"):
        value = arguments.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            return _clip(value, 48)
    for value in arguments.values():
        if isinstance(value, (str, int, float)) and str(value).strip():
            return _clip(value, 48)
    return ""


# --------------------------------------------------------------------------- #
# cassette → 事件（还原压缩引用）
# --------------------------------------------------------------------------- #
def _interaction_event(cassette: Cassette, item: Any) -> dict[str, Any]:
    """把一条 `Interaction` 还原成 trace 形状的事件（前端与 `semanticize()` 共用）。"""
    kind = str(getattr(item, "kind", "") or "")
    request = dict(getattr(item, "request", None) or {})
    response = dict(getattr(item, "response", None) or {})
    meta = dict(getattr(item, "meta", None) or {})
    seq = int(getattr(item, "seq", 0) or 0)

    if kind in ("llm", E_LLM):
        # messages / raw.messages 都可能是 `$prefix_of` 压缩引用，必须还原
        raw = cassette.raw_body(item)
        return {
            "event": E_LLM,
            "seq": seq,
            "provider": str(getattr(item, "provider", "") or "openai"),
            "stream": bool(getattr(item, "stream", False)),
            "request": {
                "model": str(request.get("model") or raw.get("model") or ""),
                "messages": cassette.expanded_messages(item),
                "tools": request.get("tools") or raw.get("tools") or [],
                "stream": bool(getattr(item, "stream", False)),
                "fingerprint": str(request.get("fingerprint") or ""),
                "raw": raw,
            },
            "response": {
                "status": int(response.get("status", 200) or 200),
                "body": response.get("body") or {},
                "chunks": response.get("chunks") or [],
            },
            "meta": meta,
        }

    if kind in ("tool", E_TOOL):
        body = response.get("body") if isinstance(response.get("body"), dict) else {}
        name = str(request.get("name") or response.get("name") or "tool")
        return {
            "event": E_TOOL,
            "seq": seq,
            "name": name,
            "arguments": request.get("arguments", request.get("args", {})),
            "result": body.get("result", response.get("result")),
            "ok": bool(body.get("ok", response.get("ok", True))),
            "meta": meta,
        }

    if kind in ("http", E_HTTP):
        return {
            "event": E_HTTP,
            "seq": seq,
            "method": str(request.get("method") or "GET").upper(),
            "url": str(request.get("url") or request.get("path") or ""),
            "status": response.get("status", request.get("status")),
            "meta": meta,
        }

    if kind in ("file", E_FILE):
        return {
            "event": E_FILE,
            "seq": seq,
            "path": str(request.get("path") or response.get("path") or ""),
            "op": str(request.get("op") or response.get("op") or "write"),
            "sha": str(request.get("sha") or response.get("sha") or ""),
            "meta": meta,
        }

    return {
        "event": kind or "unknown",
        "seq": seq,
        "request": request,
        "response": response,
        "meta": meta,
    }


# --------------------------------------------------------------------------- #
# 标签与摘要（时间线的一行字）
# --------------------------------------------------------------------------- #
def _label(event: Mapping[str, Any], sem: Mapping[str, Any]) -> str:
    """时间线上那一行短文本，例如 `openai:gpt-4o-mini → tool_calls[write_file]`。"""
    kind = str(event.get("event") or "")
    name = str(sem.get("name") or "")

    if kind == E_LLM:
        response = sem.get("response") if isinstance(sem.get("response"), dict) else {}
        calls = [
            str(c.get("name") or "")
            for c in (response.get("tool_calls") or [])
            if isinstance(c, Mapping)
        ]
        provider_model = name or str(event.get("provider") or "llm")
        if calls:
            return f"{provider_model} → tool_calls[{', '.join(calls)}]"
        text = str(response.get("text") or "").strip()
        if text:
            return f'{provider_model} → "{_clip(text, 56)}"'
        return f"{provider_model} → (空响应)"

    if kind == E_TOOL:
        return f"{name}({_primary_arg(event.get('arguments'))})"

    if kind == E_FILE:
        op = str(sem.get("op") or "write")
        return f"{name} · {op}"

    if kind == E_HTTP:
        status = sem.get("status")
        suffix = f" → {status}" if status is not None else ""
        return f"{name}{suffix}"

    return name or kind or "event"


def _summary(event: Mapping[str, Any], sem: Mapping[str, Any]) -> str:
    """列表第二行：一句话说清这条事件发生了什么（可空）。"""
    kind = str(event.get("event") or "")

    if kind == E_LLM:
        response = sem.get("response") if isinstance(sem.get("response"), dict) else {}
        finish = str(response.get("finish") or "-")
        status = response.get("status")
        text = _clip(response.get("text") or "", 72)
        head = f"finish={finish} status={status if status is not None else '-'}"
        return f"{head} · {text}" if text else head

    if kind == E_TOOL:
        ok = "ok" if event.get("ok", True) else "failed"
        result = event.get("result")
        detail = ""
        if isinstance(result, Mapping):
            detail = _clip(json.dumps(result, ensure_ascii=False), 80)
        elif result is not None:
            detail = _clip(result, 80)
        return f"{ok} · {detail}" if detail else ok

    if kind == E_FILE:
        sha = str(sem.get("sha") or "")
        return f"sha={sha}" if sha else f"op={sem.get('op') or 'write'}"

    if kind == E_HTTP:
        return f"status={sem.get('status')}"

    return _clip(sem.get("name") or kind, 80)


# --------------------------------------------------------------------------- #
# 端点数据
# --------------------------------------------------------------------------- #
def _entries(
    events: Sequence[Mapping[str, Any]], side: str = ""
) -> list[dict[str, Any]]:
    """构造 `/api/events` 的条目；`side` 只在 diff 模式下填 a / b。"""
    out: list[dict[str, Any]] = []
    for position, event in enumerate(events, 1):
        sem = semanticize(event)
        entry: dict[str, Any] = {
            "index": position,
            "kind": str(event.get("event") or sem.get("kind") or ""),
            "name": str(sem.get("name") or ""),
            "label": _label(event, sem),
            "summary": _summary(event, sem),
            "semantic": sem,
            "raw": dict(event),
        }
        if side:
            entry["side"] = side
            entry["side_index"] = position
        out.append(entry)
    return out


def _counts(entries: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """四类外部交互各有多少条 —— 顶部栏的计数与空状态都用它。"""
    counts = {"llm": 0, "tool": 0, "http": 0, "file": 0}
    for entry in entries:
        group = _kind_group(entry.get("kind"))
        if group in counts:
            counts[group] += 1
    return counts


def _external(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """只留下外部交互事件：和 `semantic_stream()` 的口径一致，index 才能对齐。"""
    out: list[dict[str, Any]] = []
    for event in events:
        if str(event.get("event") or "") in EXTERNAL_EVENTS:
            out.append(dict(event))
    return out


def _session_goal(events: Sequence[Mapping[str, Any]]) -> str:
    """从 session.start 里捞 goal（egress / diff 模式没有 cassette.goal 可用）。"""
    for event in events:
        if str(event.get("event") or "") == "session.start":
            goal = str(event.get("goal") or "").strip()
            if goal:
                return goal
    return ""


def _file_bytes(path: Any) -> int:
    """源文件体积；取不到就当 0 —— 顶部栏的体积不该让服务起不来。"""
    try:
        return int(Path(path).stat().st_size)
    except (OSError, TypeError, ValueError):
        return 0


def _metrics(entries: Sequence[Mapping[str, Any]], total_bytes: int) -> dict[str, Any]:
    """egress / diff 模式的体积画像（cassette 模式直接用 `Cassette.metrics()`）。"""
    counts = _counts(entries)
    return {
        "interactions": len(entries),
        "llm": counts["llm"],
        "tool": counts["tool"],
        "http": counts["http"],
        "file": counts["file"],
        "streaming": sum(
            1 for entry in entries if bool((entry.get("raw") or {}).get("stream"))
        ),
        "compacted": 0,
        "bytes": total_bytes,
        "kb": round(total_bytes / 1024, 1),
    }


@dataclass
class ViewerState:
    """一次 `serve()` 的只读视图状态：不写盘、不缓存到磁盘、关掉即消失。"""

    mode: str
    source: str = ""
    goal: str = ""
    cassette_id: str = ""
    digest: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    diff: dict[str, Any] | None = None

    def summary(self) -> dict[str, Any]:
        """`/api/summary` 的载荷：顶部栏与模式判定的唯一来源。"""
        first: dict[str, Any] | None = None
        if self.diff and self.diff.get("first_divergence"):
            raw = dict(self.diff["first_divergence"])
            first = {
                "index": raw.get("index"),
                "llm_step": raw.get("llm_step"),
                "kind": raw.get("kind"),
                "name": raw.get("name"),
                "reason": raw.get("reason"),
                "delta_count": len(raw.get("deltas") or []),
                "state_hash_a": raw.get("state_hash_a"),
                "state_hash_b": raw.get("state_hash_b"),
            }
        return {
            "mode": self.mode,
            "source": self.source,
            "goal": self.goal,
            "id": self.cassette_id,
            "digest": self.digest,
            "metrics": self.metrics,
            "counts": self.counts,
            "first_divergence": first,
        }

    def raw_at(self, index: int) -> dict[str, Any] | None:
        """按 `/api/events` 的 index（1-based）取单条原始事件，越界返回 None。"""
        if 1 <= int(index) <= len(self.events):
            return dict(self.events[int(index) - 1].get("raw") or {})
        return None


def _cassette_state(source: Any) -> ViewerState:
    """cassette 模式：interactions → 事件（messages 已从 `$prefix_of` 还原）。"""
    cassette = source if isinstance(source, Cassette) else load_cassette(source)
    entries = _entries([_interaction_event(cassette, item) for item in cassette.interactions])
    metrics = dict(cassette.metrics())
    counts = _counts(entries)
    for key in ("http", "file"):
        metrics.setdefault(key, counts[key])
    metrics["file_bytes"] = _file_bytes(cassette.path) if cassette.path else 0
    return ViewerState(
        mode="cassette",
        source=str(cassette.path) if cassette.path else "(内存中的 cassette)",
        goal=cassette.goal,
        cassette_id=str(cassette.data.get("id") or ""),
        digest=str(cassette.data.get("digest") or ""),
        metrics=metrics,
        events=entries,
        counts=counts,
    )


def _egress_state(source: Any) -> ViewerState:
    """egress 模式：一份 egress.jsonl，行即事件（session.* 不计入时间线）。"""
    path = Path(source)
    events = load_jsonl(path)
    if not events:
        raise ValueError(f"{path} 里没有任何事件（期望每行一个 JSON 对象）")
    entries = _entries(_external(events))
    return ViewerState(
        mode="egress",
        source=str(path),
        goal=_session_goal(events),
        metrics=_metrics(entries, _file_bytes(path)),
        events=entries,
        counts=_counts(entries),
    )


def _diff_state(a_source: Any, b_source: Any) -> ViewerState:
    """diff 模式：两侧事件同时列出，首个分歧在 UI 里高亮。"""
    path_a, path_b = Path(a_source), Path(b_source)
    raw_a, raw_b = load_jsonl(path_a), load_jsonl(path_b)
    # goal 只能从 session.start 里拿，所以要在过滤成外部事件之前先取
    goal = _session_goal(raw_a) or _session_goal(raw_b)
    events_a, events_b = _external(raw_a), _external(raw_b)
    if not events_a and not events_b:
        raise ValueError(f"{path_a} 与 {path_b} 都没有外部交互事件，无法对比")
    result: DiffResult = diff_events(events_a, events_b)
    entries = _entries(events_a, "a") + _entries(events_b, "b")
    for position, entry in enumerate(entries, 1):
        entry["index"] = position
    payload = result.to_dict()
    payload["available"] = True
    payload["headline"] = result.first.headline() if result.first else ""
    return ViewerState(
        mode="diff",
        source=f"{path_a}  vs  {path_b}",
        goal=goal,
        metrics=_metrics(entries, _file_bytes(path_a) + _file_bytes(path_b)),
        events=entries,
        counts=_counts(entries),
        diff=payload,
    )


def build_state(
    cassette: Any = None,
    egress: Any = None,
    a: Any = None,
    b: Any = None,
) -> ViewerState:
    """按优先级构造只读视图状态：`a`+`b` → diff，其次 cassette，最后 egress。

    三者都没给时抛 `ValueError`，错误信息里带完整用法。
    """
    if a and b:
        return _diff_state(a, b)
    if a or b:
        raise ValueError(f"diff 模式需要同时给 --a 与 --b；用法：{USAGE_HINT}")
    if cassette:
        return _cassette_state(cassette)
    if egress:
        return _egress_state(egress)
    raise ValueError(f"没有可展示的数据；用法：{USAGE_HINT}")


# --------------------------------------------------------------------------- #
# 包内资源
# --------------------------------------------------------------------------- #
def index_html() -> str:
    """读取包内的单文件前端；未安装（`python run.py`）时回退到源码目录。"""
    global _INDEX_CACHE
    if _INDEX_CACHE is not None:
        return _INDEX_CACHE
    try:  # 已安装：走 importlib.resources，zip 安装也能读
        from importlib.resources import files

        text = (files("replaykit.web") / "index.html").read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 - 资源读取失败一律回退到源码路径
        text = (Path(__file__).parent / "web" / "index.html").read_text(encoding="utf-8")
    _INDEX_CACHE = text
    return text


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class _ViewHandler(BaseHTTPRequestHandler):
    """查看器的请求处理器。`state` 由 `serve()` 以子类方式注入。"""

    server_version = "replaykit-view"
    sys_version = ""
    state: ViewerState = ViewerState(mode="")

    #: 静音：本地查看器不该把终端刷满访问日志
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        parsed = urlparse(self.path)
        # 归一化：容忍 `//api/summary`、`/api/summary/` 这两种手打 URL
        path = "/" + (parsed.path or "").strip("/")
        query = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                self._send_html(index_html())
            elif path == "/api/summary":
                self._send_json(self.state.summary())
            elif path == "/api/events":
                self._send_json(self.state.events)
            elif path == "/api/diff":
                self._send_json(
                    self.state.diff
                    if self.state.diff is not None
                    else {"identical": True, "available": False}
                )
            elif path == "/api/raw":
                self._handle_raw(query)
            else:
                self._send_json({"error": f"未知路径: {path}", "endpoints": _ENDPOINTS}, 404)
        except (BrokenPipeError, ConnectionResetError):  # 浏览器提前断开，不算错误
            return
        except Exception as exc:  # noqa: BLE001 - 单条请求失败不能拖垮服务
            self._send_json({"error": f"服务内部错误: {exc}"}, 500)

    def _handle_raw(self, query: Mapping[str, list[str]]) -> None:
        """`/api/raw?index=N`：按需取单条原始事件（大对象不必整页重载）。"""
        raw_index = (query.get("index") or [""])[0].strip()
        if not raw_index:
            self._send_json({"error": "缺少 index 参数：/api/raw?index=1"}, 400)
            return
        try:
            index = int(raw_index)
        except ValueError:
            self._send_json({"error": f"index 必须是整数，收到 {raw_index!r}"}, 400)
            return
        event = self.state.raw_at(index)
        if event is None:
            self._send_json({"error": f"没有第 {index} 个事件（共 {len(self.state.events)} 个）"}, 404)
            return
        self._send_json(event)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, text: str) -> None:
        data = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


_ENDPOINTS: tuple[str, ...] = ("/", "/api/summary", "/api/events", "/api/diff", "/api/raw?index=N")


def serve(
    cassette: Any = None,
    egress: Any = None,
    a: Any = None,
    b: Any = None,
    host: str = "127.0.0.1",
    port: int = 0,
    auto_open: bool = False,
) -> tuple[str, threading.Event]:
    """起一个只监听本机的查看器服务，返回 `(url, stop_event)`。

    服务在后台线程里 `serve_forever()`，所以测试可以先 `serve()` 再请求，
    最后 `stop_event.set()` 收摊。`port=0` 由内核分配空闲端口。

    抛 `ValueError`：没给任何输入（见 `build_state`）；抛 `OSError`：端口不可用。
    """
    state = build_state(cassette=cassette, egress=egress, a=a, b=b)
    handler = type("ReplaykitViewHandler", (_ViewHandler,), {"state": state})
    try:
        httpd = ThreadingHTTPServer((host, int(port)), handler)
    except (OSError, OverflowError) as exc:
        raise OSError(f"无法在 {host}:{port} 启动本地服务：{exc}") from exc
    httpd.daemon_threads = True

    stop = threading.Event()
    worker = threading.Thread(target=httpd.serve_forever, name="replaykit-view", daemon=True)
    worker.start()
    bound_port = int(httpd.server_address[1])
    url = f"http://{host}:{bound_port}/"

    def _wait_and_stop() -> None:
        stop.wait()
        try:
            httpd.shutdown()
        finally:
            httpd.server_close()
        worker.join(1.0)

    threading.Thread(target=_wait_and_stop, name="replaykit-view-stop", daemon=True).start()
    if auto_open:
        webbrowser.open(url)
    return url, stop


def cmd_view(args: Any) -> int:
    """`replaykit view` 的实现：起服务、打印 URL、阻塞到 Ctrl+C（或 stop_event）。"""
    try:
        url, stop = serve(
            cassette=getattr(args, "cassette", "") or None,
            egress=getattr(args, "egress", "") or None,
            a=getattr(args, "a", "") or None,
            b=getattr(args, "b", "") or None,
            host=getattr(args, "host", "127.0.0.1") or "127.0.0.1",
            port=int(getattr(args, "port", 0) or 0),
            auto_open=bool(getattr(args, "open", False)),
        )
    except ValueError as exc:
        print(f"[view] {exc}", flush=True)
        return 2
    except OSError as exc:
        print(f"[view] {exc}", flush=True)
        return 2

    print(f"[view] 本地查看器：{url}", flush=True)
    print("[view] 只监听本机 · 只读 · 一次性进程（Ctrl+C 停止，不落盘）", flush=True)
    try:
        while not stop.is_set():
            stop.wait(0.25)
    except KeyboardInterrupt:
        print("\n[view] 已停止", flush=True)
    finally:
        stop.set()
    return 0
