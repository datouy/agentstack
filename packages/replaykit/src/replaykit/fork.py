"""fork —— 反事实实验：只改一个变量，其余全部来自真实录制。

三个真实场景：

  replaykit fork --from prod-fail.json --out gpt5.json --model gpt-5
      换成更强的模型，看同一条失败 trace 会不会在第 3 步做出不同决策。

  replaykit fork --from prod-fail.json --out fixed.json --patch-step 3 --patch-file fix.json
      手动改写第 3 步的模型输出（"如果当时模型选对了文件会怎样"），
      用来证明「后面的 8 步失败确实是这一步引起的」，而不是别的原因。

  replaykit fork --from prod-fail.json --out v2.json --drop-step 2
      去掉某个多余步骤，验证它对最终结果是否必要。

fork 之后 cassette 会重新封签（integrity + digest），所以它仍然是一个可以
进 git、可以被 gate 校验的合法 cassette。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cassette import Cassette, Interaction, load_cassette, save_cassette
from .schema import canonical, request_fingerprint, short_hash


def _deep_merge(base: Any, patch: Any) -> Any:
    if isinstance(base, dict) and isinstance(patch, dict):
        out = dict(base)
        for key, value in patch.items():
            out[key] = _deep_merge(base.get(key), value)
        return out
    return copy.deepcopy(patch)


def _rename_model(interaction: Interaction, model: str) -> None:
    raw = interaction.request.get("raw")
    if isinstance(raw, dict):
        raw["model"] = model
    interaction.request["model"] = model


def _expand_raw(cassette: Cassette, interaction: Interaction) -> dict[str, Any]:
    """fork 需要改写请求体，先把被压缩的 messages 还原成完整列表。"""
    raw = cassette.raw_body(interaction)
    if raw:
        interaction.request["raw"] = raw
        interaction.request["messages"] = raw.get("messages") or interaction.request.get("messages")
    return raw


def _set_system_prompt(interaction: Interaction, prompt: str) -> None:
    raw = interaction.request.get("raw")
    if not isinstance(raw, dict):
        return
    messages = raw.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "system":
                message["content"] = prompt
                break
        else:
            messages.insert(0, {"role": "system", "content": prompt})
    if raw.get("system") is not None:
        raw["system"] = prompt


def _resign(interaction: Interaction) -> None:
    """请求体变了，指纹必须跟着变，否则回放匹配不到。"""
    raw = interaction.request.get("raw")
    if isinstance(raw, dict) and raw:
        interaction.request["fingerprint"] = request_fingerprint(interaction.provider, raw)
        interaction.request["messages"] = raw.get("messages", interaction.request.get("messages"))
        interaction.request["tools"] = raw.get("tools", interaction.request.get("tools"))
    interaction.integrity = interaction.recompute_integrity()


def fork_cassette(
    cassette: Cassette,
    *,
    model: str | None = None,
    system_prompt: str | None = None,
    drop_steps: Sequence[int] = (),
    patches: Mapping[int, Mapping[str, Any]] | None = None,
    note: str = "",
) -> Cassette:
    """返回一个新的、已重新封签的 Cassette；原 cassette 不被修改。"""
    cloned = Cassette.from_dict(copy.deepcopy(cassette.to_dict()), path=cassette.path)
    patches = dict(patches or {})
    kept: list[Interaction] = []
    for interaction in cloned.interactions:
        if interaction.seq in set(drop_steps):
            continue
        if interaction.kind == "llm":
            # 压缩过的 messages 先还原，否则改写的是引用而不是内容
            _expand_raw(cloned, interaction)
        if model and interaction.kind == "llm":
            _rename_model(interaction, model)
        if system_prompt and interaction.kind == "llm":
            _set_system_prompt(interaction, system_prompt)
        if interaction.seq in patches:
            interaction.response["body"] = _deep_merge(
                interaction.response.get("body") or {}, patches[interaction.seq]
            )
            # 改了响应，录制 chunk 就不再可信 —— 让服务器按新 body 重新切流
            interaction.response["chunks"] = []
        _resign(interaction)
        kept.append(interaction)

    if drop_steps:
        for new_seq, interaction in enumerate(kept, start=1):
            interaction.seq = new_seq
            interaction.integrity = interaction.recompute_integrity()
    if not kept:
        raise ValueError("fork 之后没有任何 interaction 了（是不是把所有步都 drop 了？）")

    cloned.interactions = kept
    if model:
        relax = set(cloned.relax) | {"model"}
        cloned.data["match"] = {"mode": "fingerprint", "relax": sorted(relax)}
    cloned.data["forked_from"] = {
        "id": cassette.data.get("id", ""),
        "digest": cassette.data.get("digest", ""),
        "model": model or "",
        "system_prompt_changed": bool(system_prompt),
        "dropped_steps": list(drop_steps),
        "patched_steps": sorted(patches),
        "note": note,
    }
    cloned.data["id"] = "cass_fork_" + short_hash(
        {"from": cassette.data.get("id", ""), "model": model, "drop": list(drop_steps),
         "patch": sorted(patches), "note": note},
        10,
    )
    saved = cloned.compact()
    if saved:
        cloned.data["compaction"] = {"mode": "messages-prefix", "saved_bytes": saved}
    return cloned.sealed()


def fork_file(
    src: str | Path,
    dest: str | Path,
    *,
    model: str | None = None,
    system_prompt: str | None = None,
    drop_steps: Sequence[int] = (),
    patches: Mapping[int, Mapping[str, Any]] | None = None,
    note: str = "",
) -> Path:
    cassette = load_cassette(src)
    forked = fork_cassette(
        cassette,
        model=model,
        system_prompt=system_prompt,
        drop_steps=drop_steps,
        patches=patches,
        note=note,
    )
    return save_cassette(forked, dest)


def load_patch(path: str | Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: patch 必须是 JSON 对象")
    return data


def describe_fork(cassette: Cassette) -> str:
    info = cassette.data.get("forked_from") or {}
    if not info:
        return ""
    bits = []
    if info.get("model"):
        bits.append(f"model={info['model']}")
    if info.get("system_prompt_changed"):
        bits.append("system_prompt=changed")
    if info.get("dropped_steps"):
        bits.append(f"dropped={info['dropped_steps']}")
    if info.get("patched_steps"):
        bits.append(f"patched={info['patched_steps']}")
    if info.get("note"):
        bits.append(f"note={info['note']}")
    return "fork of " + str(info.get("id", "")) + (" (" + ", ".join(bits) + ")" if bits else "")
