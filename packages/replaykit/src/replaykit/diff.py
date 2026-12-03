"""事件级语义 diff —— 定位「第几步、哪个字段」第一次分歧。

和 `difflib` 逐行比字符串的区别：

  1. 先对齐**语义键**（事件类型 + 模型/工具名），再比较字段。于是「agent 多读了
     一个文件」不会让后面 20 步全部标红，只有真正多出来的那一步会被单独指出。
  2. 比较前剔除波动字段（延迟、token、span id），于是同一份代码的两次运行
     diff 结果是空 —— 这一点是 gate 能当 CI 门禁用的前提。
  3. 输出带 `state_hash`：两个 run 在同一步是否处于同一个语义状态，一眼可判。
"""
from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .schema import (
    canonical,
    load_jsonl,
    semantic_key,
    semantic_stream,
    state_hash,
)

MAX_PAIRWISE = 2_000_000  # LCS 的 DP 上限，超过就退化成 SequenceMatcher


@dataclass
class Delta:
    path: str
    a: Any
    b: Any

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "a": self.a, "b": self.b}


@dataclass
class Divergence:
    index: int  # 1-based，方便人读「第 3 步」
    kind: str
    name: str
    reason: str  # field_delta | replaced | missing_in_b | extra_in_b
    deltas: list[Delta] = field(default_factory=list)
    state_hash_a: str = ""
    state_hash_b: str = ""
    a_event: dict[str, Any] = field(default_factory=dict)
    b_event: dict[str, Any] = field(default_factory=dict)
    llm_step: int = 0  # 该事件之前已经发生的 LLM 调用次数（人话就是「模型第几步之后」）

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "llm_step": self.llm_step,
            "kind": self.kind,
            "name": self.name,
            "reason": self.reason,
            "state_hash_a": self.state_hash_a,
            "state_hash_b": self.state_hash_b,
            "deltas": [d.to_dict() for d in self.deltas],
            "a": self.a_event,
            "b": self.b_event,
        }

    def headline(self) -> str:
        reason_text = {
            "field_delta": "同一事件的语义字段变化",
            "replaced": "同位置事件被替换",
            "missing_in_b": "基线有、新 run 没有这一步",
            "extra_in_b": "新 run 多出这一步",
        }.get(self.reason, self.reason)
        where = f"第 {self.index} 个事件"
        if self.llm_step:
            where += f"（模型第 {self.llm_step} 步之后）"
        return f"{where} {self.kind}:{self.name} —— {reason_text}"


@dataclass
class DiffResult:
    a_len: int
    b_len: int
    first: Divergence | None
    divergences: list[Divergence] = field(default_factory=list)
    ignored_fields: Sequence[str] = ()

    @property
    def identical(self) -> bool:
        return self.first is None

    @property
    def exit_code(self) -> int:
        return 0 if self.identical else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "identical": self.identical,
            "a_len": self.a_len,
            "b_len": self.b_len,
            "divergence_count": len(self.divergences),
            "first_divergence": self.first.to_dict() if self.first else None,
            "divergences": [d.to_dict() for d in self.divergences[:20]],
            "ignored_fields": list(self.ignored_fields),
        }

    # -- 渲染 --------------------------------------------------------------- #
    def render_text(self) -> str:
        if self.identical:
            return (
                f"[diff] semantic identical: {self.a_len} 个外部事件，0 分歧\n"
                f"[diff] 结论：两次运行在语义上等价（延迟/token/span id 已被忽略）"
            )
        assert self.first is not None
        lines = [
            f"[diff] first divergence at seq={self.first.index} "
            f"kind={self.first.kind} name={self.first.name} reason={self.first.reason}",
            f"[diff] baseline  events={self.a_len}  candidate events={self.b_len}",
            f"[diff] state_hash  a={self.first.state_hash_a}  b={self.first.state_hash_b}",
        ]
        if self.first.deltas:
            lines.append("[diff] changed semantic fields:")
            for delta in self.first.deltas[:12]:
                lines.append(
                    f"  - {delta.path}: {_short(delta.a)}  ->  {_short(delta.b)}"
                )
            if len(self.first.deltas) > 12:
                lines.append(f"  ... 还有 {len(self.first.deltas) - 12} 处差异")
        lines.append("[diff] --- baseline event ---")
        lines.append("  " + _short(canonical(self.first.a_event), 600))
        lines.append("[diff] --- candidate event ---")
        lines.append("  " + _short(canonical(self.first.b_event), 600))
        if len(self.divergences) > 1:
            lines.append(f"[diff] 另外还有 {len(self.divergences) - 1} 处分歧（--json 看全量）")
        return "\n".join(lines)

    def render_markdown(self, title: str = "replaykit diff") -> str:
        if self.identical:
            return f"### ✅ {title}\n\n语义等价：{self.a_len} 个外部事件，0 分歧。\n"
        assert self.first is not None
        rows = [
            "| 位置 | 事件 | 类型 | 语义字段 |",
            "|---|---|---|---|",
        ]
        for delta in self.first.deltas[:10]:
            rows.append(
                f"| `{delta.path}` | `{self.first.kind}:{self.first.name}` | "
                f"`{self.first.reason}` | `{_md(_short(delta.a, 80))}` → `{_md(_short(delta.b, 80))}` |"
            )
        body = "\n".join(rows) if self.first.deltas else "_该事件整步被替换/增删_"
        return (
            f"### ❌ {title}\n\n"
            f"**首个分歧**：{self.first.headline()}\n\n"
            f"- state_hash：`{self.first.state_hash_a}` → `{self.first.state_hash_b}`\n"
            f"- 事件数：{self.a_len} → {self.b_len}\n\n"
            f"{body}\n\n"
            f"<details><summary>基线事件</summary>\n\n```json\n"
            f"{json.dumps(self.first.a_event, ensure_ascii=False, indent=2)[:2000]}\n```\n</details>\n"
        )


def _short(value: Any, limit: int = 160) -> str:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False)
    text = text.replace("\n", "\\n")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("`", "'")


# --------------------------------------------------------------------------- #
# 深度 delta
# --------------------------------------------------------------------------- #
def flatten_deltas(a: Any, b: Any, path: str = "$", limit: int = 200) -> list[Delta]:
    """递归比较两个语义对象，返回 JSON-path 级别的差异列表。"""
    out: list[Delta] = []

    def walk(left: Any, right: Any, here: str) -> None:
        if len(out) >= limit:
            return
        if type(left) is not type(right) and not (
            isinstance(left, (int, float)) and isinstance(right, (int, float))
        ):
            out.append(Delta(here, left, right))
            return
        if isinstance(left, dict):
            for key in sorted(set(left) | set(right)):
                child = f"{here}.{key}"
                if key not in left:
                    out.append(Delta(child, "<absent>", right[key]))
                elif key not in right:
                    out.append(Delta(child, left[key], "<absent>"))
                else:
                    walk(left[key], right[key], child)
            return
        if isinstance(left, list):
            for i in range(max(len(left), len(right))):
                child = f"{here}[{i}]"
                if i >= len(left):
                    out.append(Delta(child, "<absent>", right[i]))
                elif i >= len(right):
                    out.append(Delta(child, left[i], "<absent>"))
                else:
                    walk(left[i], right[i], child)
            return
        if left != right:
            out.append(Delta(here, left, right))

    walk(a, b, path)
    return out


# --------------------------------------------------------------------------- #
# 对齐
# --------------------------------------------------------------------------- #
def _align(keys_a: Sequence[tuple[str, str]], keys_b: Sequence[tuple[str, str]]):
    """返回 difflib 风格的 opcode 列表。小规模用 LCS（更精确），大规模退化。"""
    n, m = len(keys_a), len(keys_b)
    if n * m <= MAX_PAIRWISE:
        dp = [[0] * (m + 1) for _ in range(n + 1)]
        for i in range(n - 1, -1, -1):
            row, nxt = dp[i], dp[i + 1]
            for j in range(m - 1, -1, -1):
                if keys_a[i] == keys_b[j]:
                    row[j] = nxt[j + 1] + 1
                else:
                    row[j] = max(nxt[j], row[j + 1])
        i = j = 0
        matches: list[tuple[int, int]] = []
        while i < n and j < m:
            if keys_a[i] == keys_b[j]:
                matches.append((i, j))
                i += 1
                j += 1
            elif dp[i + 1][j] >= dp[i][j + 1]:
                i += 1
            else:
                j += 1
        return _opcodes_from_matches(matches, n, m)
    matcher = difflib.SequenceMatcher(a=list(keys_a), b=list(keys_b), autojunk=False)
    return [
        (tag, i1, i2, j1, j2) for tag, i1, i2, j1, j2 in matcher.get_opcodes()
    ]


def _opcodes_from_matches(
    matches: Sequence[tuple[int, int]], n: int, m: int
) -> list[tuple[str, int, int, int, int]]:
    ops: list[tuple[str, int, int, int, int]] = []
    i = j = 0
    for mi, mj in matches:
        if i < mi and j < mj:
            ops.append(("replace", i, mi, j, mj))
        elif i < mi:
            ops.append(("delete", i, mi, j, j))
        elif j < mj:
            ops.append(("insert", i, i, j, mj))
        ops.append(("equal", mi, mi + 1, mj, mj + 1))
        i, j = mi + 1, mj + 1
    if i < n and j < m:
        ops.append(("replace", i, n, j, m))
    elif i < n:
        ops.append(("delete", i, n, j, j))
    elif j < m:
        ops.append(("insert", i, i, j, m))
    return ops


def diff_events(
    events_a: Iterable[Mapping[str, Any]],
    events_b: Iterable[Mapping[str, Any]],
    *,
    limit: int = 20,
) -> DiffResult:
    """比较两条事件流（原生 trace 或 egress.jsonl 都行）。"""
    stream_a = semantic_stream(events_a)
    stream_b = semantic_stream(events_b)
    keys_a = [semantic_key(s) for s in stream_a]
    keys_b = [semantic_key(s) for s in stream_b]
    ops = _align(keys_a, keys_b)

    divergences: list[Divergence] = []
    for tag, i1, i2, j1, j2 in ops:
        if len(divergences) >= limit:
            break
        if tag == "equal":
            # 键相同不代表内容相同：真正变了字段的事件就藏在这里
            for offset in range(i2 - i1):
                idx_a, idx_b = i1 + offset, j1 + offset
                if len(divergences) >= limit:
                    break
                deltas = flatten_deltas(stream_a[idx_a], stream_b[idx_b])
                if not deltas:
                    continue
                divergences.append(
                    Divergence(
                        index=idx_a + 1,
                        kind=str(stream_a[idx_a].get("kind", "")),
                        name=str(stream_a[idx_a].get("name", "")),
                        reason="field_delta",
                        deltas=deltas,
                        state_hash_a=state_hash(stream_a, idx_a),
                        state_hash_b=state_hash(stream_b, idx_b),
                        a_event=stream_a[idx_a],
                        b_event=stream_b[idx_b],
                    )
                )
            continue
        if tag == "replace":
            for offset in range(min(i2 - i1, j2 - j1)):
                sem_a = stream_a[i1 + offset]
                sem_b = stream_b[j1 + offset]
                deltas = flatten_deltas(sem_a, sem_b)
                if not deltas:
                    continue
                divergences.append(
                    Divergence(
                        index=i1 + offset + 1,
                        kind=str(sem_a.get("kind", "")),
                        name=str(sem_a.get("name", "")),
                        reason="field_delta" if keys_a[i1 + offset] == keys_b[j1 + offset]
                        else "replaced",
                        deltas=deltas,
                        state_hash_a=state_hash(stream_a, i1 + offset),
                        state_hash_b=state_hash(stream_b, j1 + offset),
                        a_event=sem_a,
                        b_event=sem_b,
                    )
                )
            extra_a = (i2 - i1) - (j2 - j1)
            if extra_a > 0:
                idx = i1 + min(i2 - i1, j2 - j1)
                sem_a = stream_a[idx]
                divergences.append(
                    Divergence(
                        index=idx + 1,
                        kind=str(sem_a.get("kind", "")),
                        name=str(sem_a.get("name", "")),
                        reason="missing_in_b",
                        state_hash_a=state_hash(stream_a, idx),
                        state_hash_b=state_hash(stream_b, j2),
                        a_event=sem_a,
                    )
                )
            elif extra_a < 0:
                idx = j1 + min(i2 - i1, j2 - j1)
                sem_b = stream_b[idx]
                divergences.append(
                    Divergence(
                        index=idx + 1,
                        kind=str(sem_b.get("kind", "")),
                        name=str(sem_b.get("name", "")),
                        reason="extra_in_b",
                        state_hash_a=state_hash(stream_a, i2),
                        state_hash_b=state_hash(stream_b, idx),
                        b_event=sem_b,
                    )
                )
        elif tag == "delete":
            sem_a = stream_a[i1]
            divergences.append(
                Divergence(
                    index=i1 + 1,
                    kind=str(sem_a.get("kind", "")),
                    name=str(sem_a.get("name", "")),
                    reason="missing_in_b",
                    state_hash_a=state_hash(stream_a, i1),
                    state_hash_b=state_hash(stream_b, j1),
                    a_event=sem_a,
                )
            )
        elif tag == "insert":
            sem_b = stream_b[j1]
            divergences.append(
                Divergence(
                    index=j1 + 1,
                    kind=str(sem_b.get("kind", "")),
                    name=str(sem_b.get("name", "")),
                    reason="extra_in_b",
                    state_hash_a=state_hash(stream_a, i1),
                    state_hash_b=state_hash(stream_b, j1),
                    b_event=sem_b,
                )
            )

    divergences.sort(key=lambda d: d.index)
    llm_prefix = [0]
    for sem in stream_a:
        llm_prefix.append(llm_prefix[-1] + (1 if sem.get("kind") == "llm.call" else 0))
    for item in divergences:
        pos = max(0, min(item.index - 1, len(llm_prefix) - 1))
        item.llm_step = llm_prefix[pos]
    first = divergences[0] if divergences else None
    return DiffResult(
        a_len=len(stream_a),
        b_len=len(stream_b),
        first=first,
        divergences=divergences,
        ignored_fields=(),
    )


def diff_runs(a: str | Path, b: str | Path) -> DiffResult:
    return diff_events(load_jsonl(a), load_jsonl(b))


def diff_suites(a_dir: str | Path, b_dir: str | Path) -> dict[str, DiffResult]:
    """按文件名配对两个 egress 目录（CI 里跑 cassette 套件时用）。"""
    a_dir, b_dir = Path(a_dir), Path(b_dir)
    out: dict[str, DiffResult] = {}
    for path in sorted(a_dir.glob("*.jsonl")):
        other = b_dir / path.name
        if other.exists():
            out[path.name] = diff_runs(path, other)
    return out
