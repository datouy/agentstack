"""importer：把已有平台的 trace 变成 replaykit 认的 native 事件流。

「不抢平台的采集，只做平台不做的那一公里」——所以这里的每个 importer 都是
只读适配器，输入是导出文件，输出是 native JSONL 事件。

支持：
  native          replaykit 自己的 JSONL（`event` 字段为 llm.call/tool.call/...）
  otel-genai      OTLP/JSON spans，`gen_ai.*` 属性（OpenTelemetry GenAI semconv）
  openinference   OpenInference span 属性（`llm.input_messages.0.message.role` …）
  langfuse        Langfuse 导出 ndjson（observation type=GENERATION/SPAN）
  langsmith       LangSmith run 导出（run_type=llm/tool，inputs/outputs）

设计要点：全部宽松解析 —— 字段缺失不崩、不认识的事件静默跳过。平台会改 schema，
适配器的健壮性比完整性重要。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .schema import E_HTTP, E_LLM, E_SESSION_START, E_TOOL, canonical, parse_jsonl


class ImportError_(ValueError):
    """importer 无法处理给定文件。"""


# --------------------------------------------------------------------------- #
# native
# --------------------------------------------------------------------------- #
def _as_native_events(data: Mapping[str, Any] | list[Any]) -> Iterable[dict[str, Any]]:
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                yield item
        return
    if isinstance(data, dict):
        if "events" in data and isinstance(data["events"], list):
            for item in data["events"]:
                if isinstance(item, dict):
                    yield item
        elif "event" in data:
            yield data


def import_native(text: str) -> list[dict[str, Any]]:
    events = parse_jsonl(text)
    if events:
        return events
    # 可能是 JSON 数组
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ImportError_(f"既不是 JSONL 也不是 JSON: {exc}") from exc
    return list(_as_native_events(data))


# --------------------------------------------------------------------------- #
# OTel GenAI（OTLP JSON）
# --------------------------------------------------------------------------- #
def _attr_map(attributes: Any) -> dict[str, Any]:
    """OTLP 属性有两种形态：{"key":..,"value":{"stringValue":..}} 或扁平 dict。"""
    out: dict[str, Any] = {}
    if isinstance(attributes, list):
        for item in attributes:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            value = item.get("value")
            if key is None:
                continue
            out[str(key)] = _otel_value(value)
    elif isinstance(attributes, dict):
        out = {str(k): _otel_value(v) for k, v in attributes.items()}
    return out


def _otel_value(value: Any) -> Any:
    if isinstance(value, dict):
        for tag in ("stringValue", "intValue", "doubleValue", "boolValue"):
            if tag in value:
                raw = value[tag]
                if tag == "intValue":
                    try:
                        return int(raw)
                    except (TypeError, ValueError):
                        return raw
                if tag == "doubleValue":
                    try:
                        return float(raw)
                    except (TypeError, ValueError):
                        return raw
                return raw
        if "arrayValue" in value:
            inner = value["arrayValue"]
            if isinstance(inner, dict) and isinstance(inner.get("values"), list):
                return [_otel_value(v) for v in inner["values"]]
        if "kvlistValue" in value:
            inner = value["kvlistValue"]
            if isinstance(inner, dict) and isinstance(inner.get("values"), list):
                return _attr_map(inner["values"])
    return value


def _iter_spans(node: Any) -> Iterable[dict[str, Any]]:
    """在任意 OTLP 形态里找 span（scopeSpans / instrumentationLibrarySpans 都认）。"""
    if isinstance(node, dict):
        if "spans" in node or "scopeSpans" in node or "instrumentationLibrarySpans" in node:
            for key in ("spans", "scopeSpans", "instrumentationLibrarySpans"):
                for child in node.get(key) or []:
                    yield from _iter_spans(child)
            return
        name = node.get("name") if isinstance(node.get("name"), str) else ""
        if name and ("attributes" in node or "spanId" in node or "span_id" in node):
            yield node
            return
        for value in node.values():
            yield from _iter_spans(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_spans(item)


def import_otel(text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ImportError_(f"OTLP 需要 JSON（OTLP/JSON），拿到的是 {exc}") from exc
    events: list[dict[str, Any]] = []
    for span in _iter_spans(data):
        attrs = _attr_map(span.get("attributes"))
        name = str(span.get("name") or "")
        model = attrs.get("gen_ai.request.model") or attrs.get("gen_ai.response.model") or ""
        is_llm = "gen_ai" in name or bool(model) or any(
            str(k).startswith("gen_ai.") for k in attrs
        )
        if is_llm:
            messages = _otel_messages(attrs, "gen_ai.prompt")
            out_messages = _otel_messages(attrs, "gen_ai.completion")
            body = {
                "model": model,
                "messages": messages or ([{"role": "user", "content": ""}] if not messages else []),
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": m.get("content", ""),
                        },
                        "finish_reason": attrs.get("gen_ai.response.finish_reasons") or "",
                    }
                    for m in (out_messages or [{"content": ""}])
                ],
            }
            events.append(
                {
                    "event": E_LLM,
                    "provider": str(attrs.get("gen_ai.system") or "openai"),
                    "request": {"model": model, "messages": messages, "raw": {"model": model,
                                                                            "messages": messages}},
                    "response": {"status": 200, "body": body},
                    "meta": {
                        "tokens": {
                            "in": attrs.get("gen_ai.usage.input_tokens"),
                            "out": attrs.get("gen_ai.usage.output_tokens"),
                        }
                    },
                }
            )
            continue
        tool_name = attrs.get("tool.name") or attrs.get("gen_ai.tool.name")
        if tool_name:
            events.append(
                {
                    "event": E_TOOL,
                    "name": str(tool_name),
                    "arguments": attrs.get("tool.arguments") or {},
                    "result": attrs.get("tool.result"),
                    "ok": str(attrs.get("tool.status", "ok")) != "error",
                }
            )
            continue
        if span.get("kind") == 3 or name.lower().startswith(("http", "fetch", "request")):
            events.append(
                {
                    "event": E_HTTP,
                    "method": str(attrs.get("http.method") or "GET"),
                    "url": str(attrs.get("url.full") or attrs.get("http.url") or name),
                    "status": attrs.get("http.status_code"),
                }
            )
    return events


def _otel_messages(attrs: Mapping[str, Any], prefix: str) -> list[dict[str, Any]]:
    """`gen_ai.prompt.0.role` / `gen_ai.prompt.0.content` 这种索引属性。"""
    buckets: dict[int, dict[str, Any]] = {}
    for key, value in attrs.items():
        if not str(key).startswith(prefix + "."):
            continue
        rest = str(key)[len(prefix) + 1 :]
        parts = rest.split(".", 2)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        idx, field = int(parts[0]), parts[1]
        buckets.setdefault(idx, {})[field] = value
    if not buckets:
        # 也接受整体 JSON 字符串
        joined = attrs.get(prefix)
        if isinstance(joined, str) and joined.strip().startswith("["):
            try:
                parsed = json.loads(joined)
                if isinstance(parsed, list):
                    return [m for m in parsed if isinstance(m, dict)]
            except ValueError:
                return []
        return []
    out = []
    for idx in sorted(buckets):
        item = buckets[idx]
        out.append(
            {
                "role": item.get("role", "user"),
                "content": item.get("content", ""),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# OpenInference
# --------------------------------------------------------------------------- #
def import_openinference(text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ImportError_(f"OpenInference 导出需要 JSON: {exc}") from exc
    events: list[dict[str, Any]] = []
    for span in _iter_spans(data):
        attrs = _attr_map(span.get("attributes"))
        if not any(k.startswith("llm.") for k in attrs):
            continue
        messages = _indexed_messages(attrs, "llm.input_messages")
        output = _indexed_messages(attrs, "llm.output_messages")
        model = attrs.get("llm.model_name") or attrs.get("llm.model") or ""
        events.append(
            {
                "event": E_LLM,
                "provider": str(attrs.get("llm.provider") or "openai"),
                "request": {
                    "model": model,
                    "messages": messages,
                    "raw": {"model": model, "messages": messages},
                },
                "response": {
                    "status": 200,
                    "body": {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": m.get("content", ""),
                                },
                                "finish_reason": attrs.get("llm.finish_reason") or "",
                            }
                            for m in (output or [{"content": ""}])
                        ]
                    },
                },
            }
        )
    return events


def _indexed_messages(attrs: Mapping[str, Any], prefix: str) -> list[dict[str, Any]]:
    buckets: dict[int, dict[str, Any]] = {}
    for key, value in attrs.items():
        key = str(key)
        if not key.startswith(prefix + "."):
            continue
        parts = key[len(prefix) + 1 :].split(".")
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        field = parts[-1]
        buckets.setdefault(int(parts[0]), {})[field] = value
    return [
        {"role": buckets[i].get("role", "user"), "content": buckets[i].get("content", "")}
        for i in sorted(buckets)
    ]


# --------------------------------------------------------------------------- #
# Langfuse / LangSmith
# --------------------------------------------------------------------------- #
def import_langfuse(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for obs in parse_jsonl(text):
        obs_type = str(obs.get("type") or obs.get("observationType") or "").upper()
        payload_in = obs.get("input")
        payload_out = obs.get("output")
        if obs_type in {"GENERATION", "EVENT"} or "model" in obs:
            model = str(obs.get("model") or obs.get("modelName") or "")
            messages = payload_in.get("messages") if isinstance(payload_in, dict) else None
            if not isinstance(messages, list):
                messages = [{"role": "user", "content": payload_in if isinstance(payload_in, str) else canonical(payload_in)}]
            text_out = payload_out
            if isinstance(payload_out, dict):
                text_out = payload_out.get("content") or payload_out.get("text") or canonical(payload_out)
            events.append(
                {
                    "event": E_LLM,
                    "provider": _guess_provider(model),
                    "request": {
                        "model": model,
                        "messages": messages,
                        "raw": {"model": model, "messages": messages},
                    },
                    "response": {
                        "status": 200,
                        "body": {
                            "choices": [{"message": {"role": "assistant", "content": text_out or ""},
                                         "finish_reason": ""}]
                        },
                    },
                    "meta": obs.get("usage") or {},
                }
            )
        elif obs.get("name") and isinstance(obs.get("output"), dict):
            events.append(
                {
                    "event": E_TOOL,
                    "name": str(obs.get("name")),
                    "arguments": obs.get("input") or {},
                    "result": obs.get("output"),
                }
            )
    return events


def import_langsmith(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for run in parse_jsonl(text):
        run_type = str(run.get("run_type") or run.get("runType") or "").lower()
        if run_type in {"llm", "chat"}:
            model = ""
            extra = run.get("extra")
            if isinstance(extra, dict):
                model = str((extra.get("metadata") or {}).get("ls_model_name") or "")
            inputs = run.get("inputs") or {}
            outputs = run.get("outputs") or {}
            messages = inputs.get("messages") if isinstance(inputs, dict) else None
            if not isinstance(messages, list):
                messages = [{"role": "user", "content": canonical(inputs)}]
            content = outputs.get("content") if isinstance(outputs, dict) else outputs
            if isinstance(content, list) and content and isinstance(content[0], dict):
                content = content[0].get("text", canonical(content))
            events.append(
                {
                    "event": E_LLM,
                    "provider": _guess_provider(model),
                    "request": {"model": model, "messages": messages,
                                "raw": {"model": model, "messages": messages}},
                    "response": {
                        "status": 200,
                        "body": {"choices": [{"message": {"role": "assistant",
                                                          "content": content if isinstance(content, str) else canonical(content)},
                                              "finish_reason": ""}]},
                    },
                }
            )
        elif run_type == "tool":
            events.append(
                {
                    "event": E_TOOL,
                    "name": str(run.get("name") or "tool"),
                    "arguments": run.get("inputs") or {},
                    "result": run.get("outputs"),
                }
            )
    return events


def _guess_provider(model: str) -> str:
    lowered = model.lower()
    if "claude" in lowered or "anthropic" in lowered:
        return "anthropic"
    if "gemini" in lowered or "google" in lowered:
        return "google"
    return "openai"


# --------------------------------------------------------------------------- #
# 自动探测
# --------------------------------------------------------------------------- #
IMPORTERS: dict[str, Callable[[str], list[dict[str, Any]]]] = {
    "native": import_native,
    "otel": import_otel,
    "otel-genai": import_otel,
    "openinference": import_openinference,
    "langfuse": import_langfuse,
    "langsmith": import_langsmith,
}


def detect(text: str) -> str:
    """按内容猜 importer。宁可猜错让你用 `--importer` 覆盖，也不要求先读文档。"""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        head = stripped[:4000]
        if "resourceSpans" in head or "scopeSpans" in head:
            return "otel"
        if "gen_ai." in head:
            return "otel"
        if "llm.input_messages" in head:
            return "openinference"
    lowered = text[:8000]
    if "gen_ai.prompt" in lowered or "gen_ai.request.model" in lowered:
        return "otel"
    if "llm.input_messages" in lowered:
        return "openinference"
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    if first_line.startswith("{"):
        try:
            obj = json.loads(first_line)
        except ValueError:
            obj = {}
        if isinstance(obj, dict):
            if "observationType" in obj or "type" in obj and "model" in obj:
                return "langfuse"
            if "run_type" in obj or "runType" in obj:
                return "langsmith"
            if "event" in obj:
                return "native"
    return "native"


def import_trace(path: str | Path, importer: str = "auto") -> tuple[list[dict[str, Any]], str]:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if importer in {"", "auto"}:
        importer = detect(text)
    func = IMPORTERS.get(importer)
    if func is None:
        raise ImportError_(f"未知 importer {importer!r}，可用: {', '.join(sorted(IMPORTERS))}")
    events = list(func(text))
    if not events:
        raise ImportError_(
            f"{path} 用 importer={importer} 解析出 0 个事件；"
            f"试试 --importer native|otel|openinference|langfuse|langsmith"
        )
    if not any(e.get("event") == E_SESSION_START for e in events):
        events.insert(0, {"event": E_SESSION_START, "goal": path.stem})
    return events, importer
