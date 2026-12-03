"""cassette v2 —— 一次失败运行的可提交、可校验、可 diff 的自包含 fixture。

为什么是纯 JSON 而不是 SQLite / 二进制：
  * 能进 git、能被 code review、能被 PR 评论引用；
  * `git diff` 天然就是「行为变更的 changelog」；
  * 加载阶段就能做完整性校验（OrcaReplay #139 的教训：录制成功、回放炸在 load）。

格式（`replaykit/cassette@2`）::

    {
      "schema": "replaykit/cassette@2",
      "id": "cass_a1b2c3d4e5f6",
      "created_at": "2026-12-03T10:00:00Z",
      "tool": {"name": "replaykit", "version": "0.1.0"},
      "source": {"importer": "native", "path": "traces/fail.jsonl", "trace_id": "..."},
      "goal": "修复 flaky 的 upload 测试",
      "env": {"repo_sha": "...", "platform": "Windows", "python": "3.13.8"},
      "match": {"mode": "fingerprint", "relax": []},
      "redactions": [{"rule": "openai_key", "hits": 2}],
      "interactions": [
        {"seq": 1, "kind": "llm", "provider": "openai", "stream": true,
         "request": {"fingerprint": "sha256:...", "model": "...", "messages": [...], "raw": {...}},
         "response": {"status": 200, "body": {...}, "chunks": [...]},
         "meta": {"tokens": {...}, "cost_usd": 0.0},
         "integrity": "sha256:..."}
      ],
      "digest": "sha256:..."
    }

`integrity` 覆盖单条 interaction，`digest` 覆盖全部 integrity —— 任何一个字节被手改都会
在 `load` 阶段被抓出来，并指出是第几条 interaction 被动了。
"""
from __future__ import annotations

import hashlib
import json
import platform
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import __version__
from .schema import (
    CASSETTE_SCHEMA,
    E_FILE,
    E_HTTP,
    E_LLM,
    E_TOOL,
    EXTERNAL_EVENTS,
    canonical,
    request_fingerprint,
    short_hash,
)

#: messages 压缩引用的标记键：`{"$prefix_of": seq, "tail": [...]}`
PREFIX_KEY = "$prefix_of"

# --------------------------------------------------------------------------- #
# 脱敏
# --------------------------------------------------------------------------- #
SECRET_KEY_PATTERN = re.compile(
    r"(^|_)(api[_-]?key|apikey|authorization|auth|token|secret|password|passwd|"
    r"cookie|set[_-]?cookie|session[_-]?id|access[_-]?key|private[_-]?key|"
    r"client[_-]?secret|x[_-]?api[_-]?key)($|_)",
    re.IGNORECASE,
)

#: 值级规则：命中即替换为稳定占位符（同一明文 → 同一占位符，回放时仍然一致）
VALUE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk-key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{12,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]{2,}\b")),
    ("phone-cn", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("long-hex", re.compile(r"\b[0-9a-f]{32,}\b", re.IGNORECASE)),
)


def _placeholder(kind: str, value: str) -> str:
    """稳定占位符：同一明文永远映射到同一 token，不同明文不会撞车。"""
    token = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return f"<rk:{kind}:{token}>"


def redact_payload(obj: Any, hits: dict[str, int] | None = None) -> Any:
    """结构感知脱敏：改值不改结构，绝不破坏 JSON 形状（OrcaReplay #139 的反面）。"""
    hits = hits if hits is not None else {}

    def walk(node: Any, key_hint: str = "") -> Any:
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for key, value in node.items():
                if SECRET_KEY_PATTERN.search(str(key)) and isinstance(value, (str, int)):
                    hits["secret-key"] = hits.get("secret-key", 0) + 1
                    out[key] = _placeholder("key", f"{key}={value}")
                else:
                    out[key] = walk(value, str(key))
            return out
        if isinstance(node, list):
            return [walk(v, key_hint) for v in node]
        if isinstance(node, str):
            text = node
            for rule_name, pattern in VALUE_RULES:
                if pattern.search(text):
                    def repl(match: re.Match[str], _name: str = rule_name) -> str:
                        hits[_name] = hits.get(_name, 0) + 1
                        return _placeholder(_name, match.group(0))

                    text = pattern.sub(repl, text)
            return text
        return node

    return walk(obj)


# --------------------------------------------------------------------------- #
# 数据类
# --------------------------------------------------------------------------- #
@dataclass
class Interaction:
    seq: int
    kind: str
    provider: str
    stream: bool
    request: dict[str, Any]
    response: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)
    integrity: str = ""

    @property
    def fingerprint(self) -> str:
        return str(self.request.get("fingerprint", ""))

    def recompute_integrity(self) -> str:
        material = {
            "seq": self.seq,
            "kind": self.kind,
            "provider": self.provider,
            "stream": self.stream,
            "request": self.request,
            "response": self.response,
            "meta": self.meta,
        }
        return "sha256:" + short_hash(material, 32)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "provider": self.provider,
            "stream": self.stream,
            "request": self.request,
            "response": self.response,
            "meta": self.meta,
            "integrity": self.integrity,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Interaction":
        return cls(
            seq=int(data.get("seq", 0)),
            kind=str(data.get("kind", "llm")),
            provider=str(data.get("provider", "openai")),
            stream=bool(data.get("stream", False)),
            request=dict(data.get("request") or {}),
            response=dict(data.get("response") or {}),
            meta=dict(data.get("meta") or {}),
            integrity=str(data.get("integrity", "")),
        )


class CassetteError(ValueError):
    """cassette 结构 / 完整性错误。加载期就该炸，不要等到回放中途。"""


@dataclass
class Cassette:
    data: dict[str, Any]
    interactions: list[Interaction] = field(default_factory=list)
    path: Path | None = None

    # -- 读 ---------------------------------------------------------------- #
    @classmethod
    def from_dict(cls, data: Mapping[str, Any], path: Path | None = None) -> "Cassette":
        if data.get("schema") != CASSETTE_SCHEMA:
            raise CassetteError(
                f"未知 cassette schema: {data.get('schema')!r}，期望 {CASSETTE_SCHEMA!r}"
            )
        inter = [Interaction.from_dict(x) for x in data.get("interactions") or []]
        if not inter:
            raise CassetteError("cassette 里没有任何 interaction（是不是录错了 trace？）")
        # 顺序即真相：seq 必须单调递增，否则回放顺序不可靠
        seqs = [i.seq for i in inter]
        if seqs != sorted(seqs):
            raise CassetteError(f"interaction seq 未按递增顺序排列: {seqs}")
        return cls(data=dict(data), interactions=inter, path=path)

    # -- 校验 -------------------------------------------------------------- #
    def validate(self) -> list[str]:
        """返回问题列表，空列表 == 完好。"""
        problems: list[str] = []
        integrities: list[str] = []
        for item in self.interactions:
            if not item.fingerprint.startswith("sha256:"):
                problems.append(f"interaction seq={item.seq} 缺少 request.fingerprint")
            expected = item.recompute_integrity()
            if item.integrity and item.integrity != expected:
                problems.append(
                    f"interaction seq={item.seq} 完整性校验失败（文件被手改过？）"
                )
            integrities.append(item.integrity or expected)
            if item.kind == E_LLM and not isinstance(item.response.get("body"), dict) and not item.response.get("chunks"):
                problems.append(f"interaction seq={item.seq} 既没有 response.body 也没有 chunks")
        digest = "sha256:" + hashlib.sha256("".join(integrities).encode("utf-8")).hexdigest()[:32]
        recorded = str(self.data.get("digest", ""))
        if recorded and recorded != digest:
            problems.append("cassette.digest 与 interactions 不一致（中间被删/改过 interaction）")
        return problems

    def sealed(self) -> "Cassette":
        """重新封签：重算每条 integrity 与总 digest。修改 cassette 后必须调用。"""
        integrities = []
        for item in self.interactions:
            item.integrity = item.recompute_integrity()
            integrities.append(item.integrity)
        self.data["interactions"] = [i.to_dict() for i in self.interactions]
        self.data["digest"] = "sha256:" + hashlib.sha256(
            "".join(integrities).encode("utf-8")
        ).hexdigest()[:32]
        return self

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.data)
        data["interactions"] = [i.to_dict() for i in self.interactions]
        return data

    # -- 消息前缀压缩 -------------------------------------------------------- #
    def expanded_messages(self, interaction: Interaction | int) -> list[dict[str, Any]]:
        """取回完整的 messages（可能被 `$prefix_of` 引用压缩过）。"""
        item = interaction if isinstance(interaction, Interaction) else self.by_seq(interaction)
        if item is None:
            return []
        messages = item.request.get("messages")
        if isinstance(messages, dict) and PREFIX_KEY in messages:
            base = self.by_seq(int(messages[PREFIX_KEY]))
            return list(self.expanded_messages(base) if base else []) + list(
                messages.get("tail") or []
            )
        return list(messages) if isinstance(messages, list) else []

    def by_seq(self, seq: int) -> Interaction | None:
        for item in self.interactions:
            if item.seq == int(seq):
                return item
        return None

    def compact(self) -> int:
        """把「上一轮的消息是这一轮的前缀」的情况折掉，只留新增的 tail。

        长任务里 messages 是 O(n²) 增长的：30 步、每步 1~2KB 就能到 1MB+。
        折叠后整体回到 O(n)。`request.raw.messages` 是同一份数据的副本，一起折。
        返回节省的字节数（近似）。
        """
        saved = 0
        previous: Interaction | None = None
        for item in self.interactions:
            if item.kind != "llm":
                continue
            messages = item.request.get("messages")
            raw = item.request.get("raw")
            if not isinstance(messages, list):
                previous = item
                continue
            if previous is not None:
                base = self.expanded_messages(previous)
                if (
                    len(base) >= 2
                    and len(messages) > len(base)
                    and messages[: len(base)] == base
                ):
                    tail = messages[len(base) :]
                    ref = {PREFIX_KEY: previous.seq, "tail": tail, "count": len(messages)}
                    before = len(canonical(messages))
                    item.request["messages"] = ref
                    if (
                        isinstance(raw, dict)
                        and isinstance(raw.get("messages"), list)
                        and raw["messages"] == messages
                    ):
                        raw["messages"] = dict(ref)
                    saved += before - len(canonical(tail))
            previous = item
        return saved

    def raw_body(self, interaction: Interaction | int) -> dict[str, Any]:
        """还原真正发出去的请求体（`raw.messages` 可能被压缩引用过）。"""
        item = interaction if isinstance(interaction, Interaction) else self.by_seq(interaction)
        if item is None:
            return {}
        raw = dict(item.request.get("raw") or {})
        if isinstance(raw.get("messages"), dict):
            raw["messages"] = self.expanded_messages(item)
        return raw

    def metrics(self) -> dict[str, Any]:
        """体积画像：给「这个 cassette 能不能进 git」一个明确答案。"""
        compacted = sum(
            1 for item in self.interactions
            if isinstance(item.request.get("messages"), dict)
        )
        payload = len(json.dumps(self.to_dict(), ensure_ascii=False).encode("utf-8"))
        return {
            "interactions": len(self.interactions),
            "llm": sum(1 for i in self.interactions if i.kind == "llm"),
            "tool": sum(1 for i in self.interactions if i.kind == "tool"),
            "streaming": sum(1 for i in self.interactions if i.stream),
            "compacted": compacted,
            "bytes": payload,
            "kb": round(payload / 1024, 1),
        }

    # -- 查询 -------------------------------------------------------------- #
    @property
    def relax(self) -> list[str]:
        return list((self.data.get("match") or {}).get("relax") or [])

    @property
    def goal(self) -> str:
        return str(self.data.get("goal") or "")

    @property
    def total_cost(self) -> float:
        return sum(float(i.meta.get("cost_usd", 0) or 0) for i in self.interactions)

    @property
    def tool_calls(self) -> list[str]:
        return [
            str(i.request.get("name") or i.response.get("name") or "")
            for i in self.interactions
            if i.kind == E_TOOL
        ]

    def index(self, relax: Sequence[str] | None = None) -> dict[tuple[str, str], Interaction]:
        """(provider, fingerprint) → interaction。严格模式与「宽匹配」各建一份。"""
        relax = self.relax if relax is None else relax
        table: dict[tuple[str, str], Interaction] = {}
        for item in self.interactions:
            key = (item.provider, item.fingerprint)
            table.setdefault(key, item)
            if relax:
                raw = self.raw_body(item)
                relaxed = request_fingerprint(item.provider, raw, relax) if raw else None
                if relaxed:
                    table.setdefault((item.provider, relaxed), item)
        return table


def load_cassette(path: str | Path, verify: bool = True) -> Cassette:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise CassetteError(f"{path} 不是合法 JSON: {exc}") from exc
    cassette = Cassette.from_dict(data, path=path)
    if verify:
        problems = cassette.validate()
        if problems:
            raise CassetteError(
                f"{path} 校验失败:\n  - " + "\n  - ".join(problems)
            )
    return cassette


def save_cassette(cassette: Cassette, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cassette.sealed()
    text = json.dumps(cassette.to_dict(), ensure_ascii=False, indent=2, sort_keys=False)
    path.write_text(text + "\n", encoding="utf-8", newline="\n")
    return path


# --------------------------------------------------------------------------- #
# 构建
# --------------------------------------------------------------------------- #
def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_head(cwd: Path | None = None) -> str:
    try:
        import subprocess

        out = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(cwd or Path.cwd()),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, ValueError):
        return ""


def _interaction_from_event(event: Mapping[str, Any], seq: int) -> Interaction:
    kind = str(event.get("event") or "")
    if kind == E_LLM:
        provider = str(event.get("provider") or "openai")
        raw_request = event.get("request") if isinstance(event.get("request"), dict) else {}
        body = raw_request.get("raw") if isinstance(raw_request.get("raw"), dict) else raw_request
        raw_body = redact_payload(body or {})
        messages = raw_body.get("messages") if isinstance(raw_body.get("messages"), list) else None
        request = {
            "fingerprint": request_fingerprint(provider, raw_body),
            "model": str(raw_body.get("model") or raw_request.get("model") or ""),
            "messages": messages or [],
            "tools": raw_body.get("tools") or [],
            "stream": bool(event.get("stream") or raw_request.get("stream")),
            "raw": raw_body,
        }
        response = {
            "status": int((event.get("response") or {}).get("status", 200) or 200),
            "body": redact_payload((event.get("response") or {}).get("body") or {}),
            "chunks": redact_payload((event.get("response") or {}).get("chunks") or []),
        }
        meta = dict(event.get("meta") or {})
        return Interaction(
            seq=seq,
            kind="llm",
            provider=provider,
            stream=bool(request["stream"]),
            request=request,
            response=response,
            meta=meta,
        )
    if kind == E_TOOL:
        payload = redact_payload(event)
        name = str(payload.get("name") or payload.get("tool") or "tool")
        args = payload.get("arguments", payload.get("args", {}))
        return Interaction(
            seq=seq,
            kind="tool",
            provider="local",
            stream=False,
            request={"fingerprint": "sha256:" + short_hash({"tool": name, "args": args}, 32),
                     "name": name, "arguments": args},
            response={"status": 200,
                      "body": {"result": payload.get("result"), "ok": payload.get("ok", True)}},
            meta=dict(payload.get("meta") or {}),
        )
    if kind in {E_HTTP, E_FILE}:
        # http / file 不进回放（没有可回放的外部响应），但必须能进 cassette：
        # 否则「egress → record」的 snapshot 化路径会在带文件事件时直接炸。
        payload = redact_payload(event)
        name = str(payload.get("url") or payload.get("path") or kind)
        return Interaction(
            seq=seq,
            kind="http" if kind == E_HTTP else "file",
            provider="local",
            stream=False,
            request={"fingerprint": "sha256:" + short_hash(payload, 32), "name": name},
            response={"status": int(payload.get("status") or 200), "body": {}},
            meta=dict(payload.get("meta") or {}),
        )
    raise CassetteError(f"不支持的事件类型: {kind!r}")


def build_cassette(
    events: Iterable[Mapping[str, Any]],
    *,
    source_path: str | Path | None = None,
    importer: str = "native",
    goal: str = "",
    trace_id: str = "",
    relax: Sequence[str] = (),
    redactions: Mapping[str, int] | None = None,
    compact: bool = True,
) -> Cassette:
    """把一条 trace 变成 cassette。统计噪声留在 `meta` 里，语义留在这条链上。

    `compact=True`（默认）会对 messages 做前缀折叠 —— 长任务的 messages 是 O(n²)
    增长，折叠后回到 O(n)，cassette 才有资格进 git。
    """
    interactions: list[Interaction] = []
    seq = 0
    goal = goal
    for event in events:
        kind = str(event.get("event") or "")
        if kind == "session.start" and not goal:
            goal = str(event.get("goal") or "")
        if kind not in EXTERNAL_EVENTS:
            continue
        seq += 1
        interactions.append(_interaction_from_event(event, seq))
    if not interactions:
        raise CassetteError("trace 里没有可录制的外部交互（llm.call / tool.call / http.call / file.write）")

    payload = {
        "schema": CASSETTE_SCHEMA,
        "id": "cass_" + short_hash(
            {"source": str(source_path or ""), "n": len(interactions), "goal": goal}, 12
        ),
        "created_at": _utc_now(),
        "tool": {"name": "replaykit", "version": __version__},
        "source": {
            "importer": importer,
            "path": str(source_path or ""),
            "trace_id": trace_id,
        },
        "goal": goal,
        "env": {
            "repo_sha": _git_head(),
            "platform": platform.platform(),
            "python": sys.version.split()[0],
        },
        "match": {"mode": "fingerprint", "relax": list(relax)},
        "redactions": [
            {"rule": rule, "hits": hits} for rule, hits in sorted((redactions or {}).items())
        ],
        "interactions": [],
        "digest": "",
    }
    cassette = Cassette(data=payload, interactions=interactions)
    if compact:
        saved = cassette.compact()
        if saved > 0:
            cassette.data["compaction"] = {
                "mode": "messages-prefix",
                "saved_bytes": saved,
            }
    return cassette.sealed()


def resolve_paths(paths: Sequence[str]) -> list[Path]:
    out: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            out.extend(sorted(p.rglob("*.json")))
        else:
            out.append(p)
    return out
