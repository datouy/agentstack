"""事件模型：归一化、请求指纹、语义视图、状态哈希、深度 delta。

整个 replaykit 只认一种事件（每行一个 JSON 对象，JSONL）：

    session.start   {"event": "session.start", "goal": "..."}
    llm.call        {"event": "llm.call", "provider": "openai",
                     "request": {"model": "...", "messages": [...], "tools": [...], "raw": {...}},
                     "response": {"status": 200, "body": {...}, "chunks": [...]}}
    tool.call       {"event": "tool.call", "name": "write_file",
                     "arguments": {...}, "result": {...}, "ok": true}
    http.call       {"event": "http.call", "method": "GET", "url": "...", "status": 200}
    file.write      {"event": "file.write", "path": "src/a.py", "sha": "..."}
    session.end     {"event": "session.end", "status": "ok"}

「语义字段」= 去掉一切天然波动的字段（时间、token、成本、span id、commit sha）之后剩下的东西。
diff / gate / bisect 只比较语义字段，所以一次 commit 里无关的延迟抖动不会伪造回归。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 2
CASSETTE_SCHEMA = "replaykit/cassette@2"
RUN_SCHEMA = "replaykit/run@1"

E_SESSION_START = "session.start"
E_SESSION_END = "session.end"
E_LLM = "llm.call"
E_TOOL = "tool.call"
E_HTTP = "http.call"
E_FILE = "file.write"

#: 会被 cassette 记录、回放、比较的「外部交互」事件
EXTERNAL_EVENTS = frozenset({E_LLM, E_TOOL, E_HTTP, E_FILE})
ALL_EVENTS = EXTERNAL_EVENTS | {E_SESSION_START, E_SESSION_END}

#: 语义比较时丢弃的字段。加新条目要谨慎：丢太多会漏掉真回归，丢太少会天天假阳性。
VOLATILE_FIELDS = frozenset(
    {
        # 时间
        "ts", "timestamp", "time", "created", "created_at", "start_time", "end_time",
        "started_at", "finished_at", "elapsed_ms", "latency_ms", "duration_ms", "wall_ms",
        # 计费与用量
        "usage", "tokens", "token_counts", "cost_usd", "cost", "prompt_tokens",
        "completion_tokens", "total_tokens",
        # 追踪上下文
        "trace_id", "span_id", "request_id", "parent_span_id", "run_id", "session_id",
        "id", "tool_call_id",
        # 版本与环境
        "repo_sha", "sha", "commit", "replayed", "served_from", "pid", "host_pid",
    }
)

#: 超长字符串截断阈值：diff 不需要看完 1MB 的日志，但需要知道它变了
TRUNCATE_AT = 4000

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BLANKS = re.compile(r"[ \t]+")
_MULTI_NL = re.compile(r"\n{3,}")


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def canonical(obj: Any) -> str:
    """稳定序列化：键排序 + 紧凑分隔符。所有哈希都基于它。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def short_hash(obj: Any, n: int = 16) -> str:
    return sha256_hex(canonical(obj))[:n]


def normalize_text(value: Any) -> str:
    """归一化自由文本：去 ANSI 颜色、压掉 reflow 造成的空格差异、统一换行。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        value = canonical(value)
    value = _ANSI.sub("", value.replace("\r\n", "\n").replace("\r", "\n"))
    value = _BLANKS.sub(" ", value)
    value = _MULTI_NL.sub("\n\n", value)
    return value.strip()


def truncate(value: Any, limit: int = TRUNCATE_AT) -> Any:
    """结构感知截断：字符串超长才截，且带上不可忽略的标记。"""
    if isinstance(value, str) and len(value) > limit:
        head = value[:limit]
        return f"{head}…<truncated {len(value) - limit} chars>"
    if isinstance(value, list):
        return [truncate(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: truncate(v, limit) for k, v in value.items()}
    return value


def strip_volatile(obj: Any, extra: Iterable[str] = ()) -> Any:
    """递归剔除波动字段。用于构造语义视图与 hash。"""
    drop = VOLATILE_FIELDS | frozenset(extra)
    if isinstance(obj, dict):
        return {k: strip_volatile(v, drop) for k, v in obj.items() if k not in drop}
    if isinstance(obj, list):
        return [strip_volatile(v, drop) for v in obj]
    return obj


# --------------------------------------------------------------------------- #
# 消息 / 工具 / 输出的归一化（跨 provider）
# --------------------------------------------------------------------------- #
def _flatten_content(content: Any) -> str:
    """把 OpenAI/Anthropic 的多模态 content 压成文本；非文本块保留类型标记。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = block.get("type") or ("text" if "text" in block else "unknown")
                if btype == "text" or "text" in block:
                    parts.append(str(block.get("text", "")))
                elif btype in {"tool_use", "function"}:
                    name = block.get("name") or (block.get("function") or {}).get("name")
                    args = block.get("input", block.get("arguments", {}))
                    parts.append(f"[tool_use {name} {canonical(args)}]")
                elif btype in {"tool_result", "function_response"}:
                    parts.append(f"[tool_result {_flatten_content(block.get('content'))}]")
                elif btype.startswith("image"):
                    parts.append("[image]")
                else:
                    parts.append(f"[{btype}]")
        return "".join(parts)
    if isinstance(content, dict):
        return _flatten_content(content.get("text", content.get("content", canonical(content))))
    return str(content)


def normalize_message(msg: Mapping[str, Any]) -> dict[str, Any]:
    """一条消息的语义视图：role + 文本 + 它发起的工具调用。"""
    role = str(msg.get("role") or msg.get("type") or "user")
    text = _flatten_content(msg.get("content"))
    calls: list[dict[str, Any]] = []
    raw_calls = msg.get("tool_calls") or []
    if isinstance(raw_calls, list):
        for call in raw_calls:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict):
                calls.append(
                    {
                        "name": fn.get("name", ""),
                        "arguments": _parse_args(fn.get("arguments")),
                    }
                )
    if msg.get("function_call"):
        fc = msg["function_call"]
        calls.append({"name": fc.get("name", ""), "arguments": _parse_args(fc.get("arguments"))})
    out: dict[str, Any] = {"role": role, "text": normalize_text(text)}
    if calls:
        out["tool_calls"] = calls
    # 刻意不收 tool_call_id：它是 provider 生成的指针，不是语义。带上它会让
    # 「换个 SDK / 重新生成一次 id」被误判成行为变化（fingerprint 与 diff 都会假阳性）。
    return out


def _parse_args(raw: Any) -> Any:
    """工具参数在协议里是 JSON 字符串，语义上应该是对象。"""
    if isinstance(raw, str):
        try:
            return truncate(json.loads(raw))
        except (ValueError, TypeError):
            return truncate(raw)
    return truncate(raw) if raw is not None else {}


def normalize_tools(tools: Any) -> list[dict[str, Any]]:
    """工具的语义视图：名字 + 参数名集合（描述文案波动大，不计入）。"""
    out: list[dict[str, Any]] = []
    if not isinstance(tools, list):
        return out
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name") or fn.get("type") or ""
        params: list[str] = []
        schema = fn.get("parameters") or fn.get("input_schema") or {}
        if isinstance(schema, dict):
            props = schema.get("properties")
            if isinstance(props, dict):
                params = sorted(str(k) for k in props)
            required = schema.get("required")
            if isinstance(required, list):
                params = sorted(set(params) | {f"{r}!" for r in required if isinstance(r, str)})
        out.append({"name": str(name), "params": params})
    return sorted(out, key=lambda t: t["name"])


def _extract_output(provider: str, body: Any) -> tuple[str, list[dict[str, Any]], str]:
    """从各家响应体里抽出 (文本, 工具调用, finish_reason)。"""
    text, calls, finish = "", [], ""
    if not isinstance(body, dict):
        return normalize_text(body), calls, finish

    if provider == "anthropic" or ("content" in body and "choices" not in body):
        blocks = body.get("content")
        if isinstance(blocks, list):
            texts, tmp = [], []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" or "text" in block:
                    texts.append(str(block.get("text", "")))
                elif btype == "tool_use":
                    tmp.append({"name": block.get("name", ""), "arguments": block.get("input", {})})
            text, calls = "".join(texts), tmp
        finish = str(body.get("stop_reason") or "")

    choices = body.get("choices")
    if isinstance(choices, list) and choices:
        choice = choices[0] if isinstance(choices[0], dict) else {}
        msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        text = _flatten_content(msg.get("content", choice.get("text", "")))
        for call in msg.get("tool_calls") or []:
            fn = (call or {}).get("function") or {}
            calls.append({"name": fn.get("name", ""), "arguments": _parse_args(fn.get("arguments"))})
        if isinstance(msg.get("function_call"), dict):
            fc = msg["function_call"]
            calls.append({"name": fc.get("name", ""), "arguments": _parse_args(fc.get("arguments"))})
        finish = str(choice.get("finish_reason") or "")

    if not text and not calls and body.get("error"):
        text = canonical(body["error"])
        finish = "error"
    return normalize_text(text), calls, finish


# --------------------------------------------------------------------------- #
# 语义视图
# --------------------------------------------------------------------------- #
def semanticize(event: Mapping[str, Any]) -> dict[str, Any]:
    """把一条原始事件压成「可比较的语义对象」。

    这是 replaykit 与字节级 trace diff 的分水岭：同一个 agent 决定，哪怕模型
    换了措辞里的换行、token 计数变了、span id 变了，语义视图仍然相等。
    """
    kind = str(event.get("event") or event.get("kind") or "unknown")
    if kind == E_LLM:
        return _semantic_llm(event)
    if kind == E_TOOL:
        return _semantic_tool(event)
    if kind == E_HTTP:
        return _semantic_http(event)
    if kind == E_FILE:
        return _semantic_file(event)
    if kind in {E_SESSION_START, E_SESSION_END}:
        return {"kind": kind, "name": kind, "status": str(event.get("status", ""))}
    return {"kind": kind, "name": kind, "payload": strip_volatile(dict(event))}


def _semantic_llm(event: Mapping[str, Any]) -> dict[str, Any]:
    req = event.get("request") if isinstance(event.get("request"), dict) else {}
    resp = event.get("response") if isinstance(event.get("response"), dict) else {}
    provider = str(event.get("provider") or req.get("provider") or "generic")
    model = str(req.get("model") or "")
    messages = req.get("messages")
    if not isinstance(messages, list):
        body = req.get("raw") if isinstance(req.get("raw"), dict) else req.get("body")
        body = body if isinstance(body, dict) else {}
        messages = body.get("messages") or body.get("input") or []
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
    tools = req.get("tools")
    if tools is None:
        body = req.get("raw") if isinstance(req.get("raw"), dict) else req.get("body")
        body = body if isinstance(body, dict) else {}
        tools = body.get("tools")
    body = resp.get("body") if isinstance(resp.get("body"), dict) else resp
    text, calls, finish = _extract_output(provider, body)
    return {
        "kind": E_LLM,
        "name": f"{provider}:{model}" if model else provider,
        "provider": provider,
        "model": model,
        "request": {
            "messages": [normalize_message(m) for m in messages if isinstance(m, dict)],
            "tools": normalize_tools(tools),
        },
        "response": {
            "text": text,
            "tool_calls": [{"name": c["name"], "arguments": c["arguments"]} for c in calls],
            "finish": finish,
            "status": resp.get("status"),
        },
    }


def _semantic_tool(event: Mapping[str, Any]) -> dict[str, Any]:
    name = str(event.get("name") or event.get("tool") or "tool")
    args = event.get("arguments", event.get("args", {}))
    result = event.get("result")
    return {
        "kind": E_TOOL,
        "name": name,
        "arguments": truncate(strip_volatile(args)),
        "result": truncate(strip_volatile(result)) if result is not None else None,
        "ok": event.get("ok", True),
    }


def _semantic_http(event: Mapping[str, Any]) -> dict[str, Any]:
    url = str(event.get("url") or "")
    host, path = _split_url(url)
    return {
        "kind": E_HTTP,
        "name": f"{str(event.get('method', 'GET')).upper()} {host}{path}",
        "status": event.get("status"),
    }


def _semantic_file(event: Mapping[str, Any]) -> dict[str, Any]:
    path = str(event.get("path") or "")
    return {
        "kind": E_FILE,
        "name": path,
        "op": str(event.get("op") or "write"),
        "sha": str(event.get("sha") or ""),
    }


def _split_url(url: str) -> tuple[str, str]:
    match = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://([^/]+)(/.*)?$", url)
    if match:
        return match.group(1), match.group(2) or "/"
    return url, ""


def semantic_key(sem: Mapping[str, Any]) -> tuple[str, str]:
    """对齐用的粗粒度键：事件类型 + 主体名（模型 or 工具名）。"""
    return str(sem.get("kind", "")), str(sem.get("name", ""))


def semantic_stream(events: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [semanticize(e) for e in events if _is_external(e)]


def _is_external(event: Mapping[str, Any]) -> bool:
    return str(event.get("event") or "") in EXTERNAL_EVENTS


def state_hash(stream: Sequence[Mapping[str, Any]], upto: int) -> str:
    """前 `upto` 个语义事件滚动哈希 —— 报 bug 时能一眼对齐「同一个状态」。"""
    digest = hashlib.sha256(b"replaykit/v2")
    for item in stream[:upto]:
        digest.update(canonical(item).encode("utf-8"))
        digest.update(b"\x00")
    return digest.hexdigest()[:16]


# --------------------------------------------------------------------------- #
# 请求指纹（回放时的匹配键）
# --------------------------------------------------------------------------- #
def _messages_for_fingerprint(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    messages = body.get("messages")
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    if messages is None:
        prompt = body.get("prompt")
        if isinstance(prompt, list):
            messages = [{"role": "user", "content": "\n".join(str(p) for p in prompt)}]
        elif isinstance(prompt, str):
            messages = [{"role": "user", "content": prompt}]
        elif isinstance(body.get("input"), (str, list)):
            messages = body["input"]
            if isinstance(messages, str):
                messages = [{"role": "user", "content": messages}]
    if not isinstance(messages, list):
        messages = []
    out = [normalize_message(m) for m in messages if isinstance(m, dict)]
    if body.get("system"):
        out.insert(0, {"role": "system", "text": normalize_text(_flatten_content(body["system"]))})
    return out


def request_fingerprint(
    provider: str,
    body: Mapping[str, Any],
    relax: Sequence[str] = (),
) -> str:
    """请求指纹：同一条请求 → 同一个键 → 命中同一条录制响应。

    `relax` 里列出的维度会被排除，用于反事实重跑（例如只换模型名仍然命中
    同一条录制响应，于是「换模型」变成一个单变量实验而不是另一套 fixture）。
    """
    material = {
        "provider": provider,
        "model": str(body.get("model") or body.get("model_id") or ""),
        "messages": _messages_for_fingerprint(body),
        "tools": normalize_tools(body.get("tools")),
    }
    for key in relax:
        material.pop(key, None)
    return "sha256:" + short_hash(material, 32)


def events_to_jsonl(events: Iterable[Mapping[str, Any]]) -> str:
    return "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events)


def parse_jsonl(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip().rstrip(",")
        if not line or line in {"[", "]"}:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def load_jsonl(path: str | Any) -> list[dict[str, Any]]:
    from pathlib import Path

    return parse_jsonl(Path(path).read_text(encoding="utf-8"))


def write_jsonl(events: Iterable[Mapping[str, Any]], path: str | Any) -> int:
    from pathlib import Path

    data = events_to_jsonl(events)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(data, encoding="utf-8", newline="\n")
    return len(data.splitlines())
