"""四个阶段：``context`` → ``replay`` → ``observe`` → ``gate``。

每个阶段都是"外部命令 + 解析产物 + 记一行结论"，编排层不重写任何算法。
失败处理分两类：**环境坏了**（缺工具、缺策略）直接抛 StageError 退出码 2；
**结论不好**（回放漂移、门禁不过）如实记录，用退出码 1 表达。
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from . import context_cache
from .session import Session
from .tools import LocatedTool, run_tool


class StageError(RuntimeError):
    """环境/用法问题：某个阶段无法执行。"""

    def __init__(self, stage: str, message: str, *, detail: str = "") -> None:
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.detail = detail


def _run_stage_tool(
    stage: str,
    tool: LocatedTool,
    args: Sequence[str],
    **kwargs: Any,
) -> Any:
    """Preserve the stage identity when a helper cannot start or times out."""
    try:
        return run_tool(tool, args, **kwargs)
    except subprocess.TimeoutExpired as exc:
        timeout = kwargs.get("timeout")
        raise StageError(
            stage,
            f"{tool.spec.cli} 执行超时",
            detail=f"timeout={timeout}s" if timeout is not None else "timeout",
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise StageError(
            stage,
            f"{tool.spec.cli} 启动或执行失败",
            detail=str(exc),
        ) from exc


@dataclass
class RunOptions:
    """``agentstack run`` 的全部输入。"""

    workspace: Path
    command: List[str] = field(default_factory=list)
    goal: str = ""
    policy: Optional[Path] = None
    cassette: Optional[Path] = None
    assertions: Optional[Path] = None
    context_transcript: Optional[Path] = None
    out_root: Path = Path(".agentstack")
    baseline: Optional[Path] = None
    keep_workdir: bool = False
    copy_mode: str = "auto"
    strict_context: bool = False
    strict_coverage: bool = False
    context_cache: bool = True
    do_context: bool = True
    do_replay: bool = True
    do_observe: bool = True
    do_gate: bool = True
    allow_exit_codes: List[int] = field(default_factory=lambda: [0])
    allow_exit_codes_explicit: bool = False


def _save_log(session: Session, name: str, proc: Any) -> None:
    """把一次外部命令的 stdout/stderr 落盘，出问题时能回溯。"""
    body = []
    if proc.stdout:
        body.append(proc.stdout.rstrip("\n"))
    if proc.stderr:
        body.append("[stderr]\n" + proc.stderr.rstrip("\n"))
    session.path(f"{name}.log").write_text(
        "\n".join(body) + "\n", encoding="utf-8", newline="\n"
    )


def _load_json(text: str, *, stage: str) -> Dict[str, Any]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StageError(stage, "工具输出不是合法 JSON", detail=f"{exc}\n{text[:800]}") from exc
    if not isinstance(payload, dict):
        raise StageError(stage, "工具输出不是 JSON 对象", detail=text[:800])
    return payload


def _read_json(path: Path, *, stage: str) -> Dict[str, Any]:
    try:
        return _load_json(path.read_text(encoding="utf-8"), stage=stage)
    except OSError as exc:
        raise StageError(stage, f"读不到产物 {path}", detail=str(exc)) from exc


def _has_markdown_heading(text: str) -> bool:
    """接受报告生成器写在标题前的 HTML 标记，但拒绝空文档或纯文本。"""
    remainder = text.lstrip("\ufeff \t\r\n")
    while remainder.startswith("<!--"):
        end = remainder.find("-->")
        if end < 0:
            return False
        remainder = remainder[end + 3 :].lstrip("\ufeff \t\r\n")
    if not remainder.startswith("#"):
        return False
    first_line = remainder.splitlines()[0]
    return bool(first_line.lstrip("#").strip())


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _validate_replay_run(data: Mapping[str, Any], *, stage: str) -> None:
    if data.get("schema") != "replaykit/run@1":
        raise StageError(stage, "replaykit run 返回了未知 schema", detail=str(data.get("schema")))
    if not isinstance(data.get("exit_code"), int):
        raise StageError(stage, "replaykit run 缺少整数 exit_code")
    server = data.get("server")
    if not isinstance(server, Mapping):
        raise StageError(stage, "replaykit run 的 server 字段无效")
    try:
        served = int(server["served"])
        matched = int(server["matched"])
        unmatched = int(server["unmatched"])
    except (KeyError, TypeError, ValueError) as exc:
        raise StageError(stage, "replaykit run 的请求计数无效") from exc
    if min(served, matched, unmatched) < 0 or served != matched + unmatched:
        raise StageError(stage, "replaykit run 的请求计数不一致")
    if not isinstance(data.get("blocked_egress") or [], list):
        raise StageError(stage, "replaykit run 的 blocked_egress 字段无效")


def _validate_plandiff(data: Mapping[str, Any], *, stage: str) -> None:
    if data.get("schema") != "drygate/plandiff@1":
        raise StageError(stage, "drygate run 返回了未知 schema", detail=str(data.get("schema")))
    run = data.get("run")
    if not isinstance(run, Mapping):
        raise StageError(stage, "drygate plandiff 缺少 run 对象")
    if run.get("exit_code") is not None and not isinstance(run.get("exit_code"), int):
        raise StageError(stage, "drygate plandiff 的 run.exit_code 无效")
    for key in ("files", "cost", "observations"):
        if not isinstance(data.get(key), Mapping):
            raise StageError(stage, f"drygate plandiff 的 {key} 字段无效")


def _combined_pythonpath(*tools: LocatedTool) -> str:
    """Keep both nested tools importable after drygate prepends its own path."""
    parts: List[str] = []
    for tool in tools:
        if tool.pythonpath and tool.pythonpath not in parts:
            parts.append(tool.pythonpath)
    existing = os.environ.get("PYTHONPATH", "")
    if existing and existing not in parts:
        parts.append(existing)
    return os.pathsep.join(parts)


def _replay_network_events(replay_run: Mapping[str, Any], egress: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize replaykit's local guard events into drygate's network schema."""
    events: List[Dict[str, Any]] = []
    for raw in replay_run.get("blocked_egress") or []:
        if not isinstance(raw, Mapping):
            continue
        source_kind = str(raw.get("kind") or "blocked")
        host = str(raw.get("host") or "")
        if not host:
            continue
        kind = "dns" if source_kind.endswith("dns") else "connect"
        event: Dict[str, Any] = {
            "source": "replaykit",
            "kind": kind,
            "host": host,
            "decision": "deny",
            "offline": True,
        }
        if raw.get("port") is not None:
            event["port"] = raw.get("port")
        if raw.get("runtime"):
            event["runtime"] = raw.get("runtime")
        if raw.get("pid") is not None:
            event["pid"] = raw.get("pid")
        events.append(event)

    for raw in egress:
        if raw.get("event") != "http.call":
            continue
        host = str(urlsplit(str(raw.get("url") or "")).hostname or "")
        if not host:
            continue
        events.append({
            "source": "replaykit",
            "kind": "http",
            "host": host,
            "url": str(raw.get("url") or ""),
            "decision": "record",
            "offline": True,
        })
    return events


def _merge_single_run(session: Session, replay_run: Dict[str, Any], replay_dir: Path) -> Dict[str, Any]:
    """Attach replay evidence and tools to the one plandiff produced by drygate."""
    plandiff_path = session.path("plandiff.json")
    document = _read_json(plandiff_path, stage="observe")
    egress = _read_jsonl(replay_dir / "egress.jsonl")

    tools = list(document.get("tools") or [])
    known_tools = {
        (str(item.get("tool", "")), json.dumps(item.get("args") or {}, sort_keys=True))
        for item in tools if isinstance(item, Mapping)
    }
    for event in egress:
        if event.get("event") != "tool.call":
            continue
        name = str(event.get("name") or "")
        arguments = event.get("arguments") if isinstance(event.get("arguments"), Mapping) else {}
        identity = (name, json.dumps(arguments, sort_keys=True))
        if identity in known_tools:
            continue
        tools.append({
            "tool": name,
            "args": dict(arguments),
            "result": event.get("result"),
            "ok": event.get("ok"),
            "source": "replaykit",
        })
        known_tools.add(identity)

    network = list(document.get("network") or [])
    # Merge as one-to-one multisets.  A set would collapse two requests to the
    # same host or even two different URLs and under-report network_calls.
    known_network = Counter(
        (str(item.get("kind", "")), str(item.get("host", "")), item.get("port"))
        for item in network if isinstance(item, Mapping)
    )
    for event in _replay_network_events(replay_run, egress):
        identity = (str(event.get("kind", "")), str(event.get("host", "")), event.get("port"))
        if known_network[identity]:
            known_network[identity] -= 1
        else:
            network.append(event)
    network.sort(key=lambda item: (str(item.get("ts", "")), str(item.get("host", ""))))

    document["tools"] = tools
    document["network"] = network
    cost = dict(document.get("cost") or {})
    cost["tool_calls"] = len(tools)
    cost["network_calls"] = sum(
        1 for event in network
        if isinstance(event, Mapping)
        and event.get("host")
        and not (event.get("kind") == "dns" and event.get("decision") != "deny")
    )
    document["cost"] = cost

    observations = dict(document.get("observations") or {})
    coverage = dict(observations.get("coverage") or {})
    guards = [str(item) for item in (replay_run.get("guards") or [])]
    unobserved = [str(item) for item in (coverage.get("unobserved_runtimes") or [])]
    node_guarded = any(item.startswith("node:") for item in guards)
    runtimes = [dict(item) for item in (coverage.get("runtimes") or []) if isinstance(item, Mapping)]
    if node_guarded:
        unobserved = [item for item in unobserved if item.lower() not in {"node", "node.exe"}]
        for item in runtimes:
            runtime = str(item.get("runtime") or "").lower()
            if runtime in {"node", "node.exe"}:
                item["observed"] = "node-guard+offline-proxy"
    sources = sorted(set(map(str, coverage.get("network_sources") or [])) | {"replaykit"})
    coverage.update({
        "runtimes": runtimes,
        "unobserved_runtimes": unobserved,
        "network_sources": sources,
        "network_verified": not unobserved,
        "note": (
            "存在未挂钩的运行时（" + ", ".join(sorted(unobserved)) + "）："
            "它们的出网不会出现在 network 里，不要把 network 为空当成没有出网。"
            if unobserved else
            "被观测到的运行时都有对应钩子；原生二进制、raw syscall 和子进程自己起的运行时"
            "仍可能不在视野内。"
        ),
    })
    observations["coverage"] = coverage
    observations["execution"] = {
        "mode": "single-run",
        "agent_invocations": 1,
        "network_transport": "cassette-loopback + offline recording proxy",
    }
    observations["replay"] = {
        "cassette": replay_run.get("cassette") or {},
        "server": replay_run.get("server") or {},
        "guards": guards,
        "blocked_egress": len(replay_run.get("blocked_egress") or []),
        "exit_code": replay_run.get("exit_code"),
    }
    document["observations"] = observations
    plandiff_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return document


# --------------------------------------------------------------------- context
def stage_context(tool: LocatedTool, session: Session, opts: RunOptions) -> Dict[str, Any]:
    """编译上下文清单 + 语义冲突 lint。**不阻断**：冲突是信息，不是错误。"""
    started = time.perf_counter()
    manifest_path = session.path("context.manifest.json")
    identity = context_cache.build_key(opts.workspace, tool.version)
    digest = context_cache.fingerprint(identity)
    cache_file = context_cache.cache_path(opts.out_root)
    cached = None
    cache_reason = "miss"
    if not opts.context_cache:
        cache_reason = "disabled"
    elif not tool.version:
        cache_reason = "tool-version-unavailable"
    else:
        cached = context_cache.load(cache_file, digest)
        if cached is not None:
            cache_reason = "hit"

    if cached is not None:
        manifest = context_cache.refreshed_manifest(cached["manifest"], session.created_at)
        context_cache.write_manifest(manifest, manifest_path)
        lint_payload = dict(cached["lint"])
        session.path("ctx.build.log").write_text(
            f"context cache hit ({digest})\n", encoding="utf-8", newline="\n"
        )
        session.path("ctx.lint.log").write_text(
            json.dumps(lint_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    else:
        build = _run_stage_tool(
            "context",
            tool,
            ["build", "--dir", str(opts.workspace), "--out", str(manifest_path), "--format", "json"],
            cwd=opts.workspace,
        )
        _save_log(session, "ctx.build", build)
        if build.returncode != 0:
            raise StageError("context", "ctx build 失败", detail=(build.stderr or build.stdout)[:1200])

        try:
            manifest = _load_json(build.stdout, stage="context")
        except StageError:
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise StageError("context", "ctx build 没有产出合法 manifest", detail=str(exc)) from exc

        lint = _run_stage_tool(
            "context",
            tool,
            ["lint", "--dir", str(opts.workspace), "--manifest", str(manifest_path), "--format", "json"],
            cwd=opts.workspace,
        )
        _save_log(session, "ctx.lint", lint)
        # ctx lint 在有 error 时退出码 1：那是结论，不是失败
        if lint.returncode not in (0, 1):
            raise StageError("context", "ctx lint 失败", detail=(lint.stderr or lint.stdout)[:1200])
        if not lint.stdout.strip():
            raise StageError("context", "ctx lint 没有返回 JSON 结论")
        lint_payload = _load_json(lint.stdout, stage="context")

        if opts.context_cache and tool.version:
            try:
                context_cache.save(
                    cache_file,
                    key_fingerprint=digest,
                    created_at=session.created_at,
                    manifest=manifest,
                    lint=lint_payload,
                )
            except (OSError, TypeError, ValueError):
                # Cache failures must never turn a successful context build into
                # a failed run.  The next invocation will simply recompute it.
                cache_reason = "write-failed"

    if manifest.get("schema") != "ctxplane/manifest/v1":
        raise StageError(
            "context", "ctx build 返回了未知 manifest schema",
            detail=str(manifest.get("schema")),
        )
    if lint_payload.get("schema") != "ctxplane/lint/v1":
        raise StageError(
            "context", "ctx lint 返回了未知 schema",
            detail=str(lint_payload.get("schema")),
        )
    findings = lint_payload.get("findings")
    if not isinstance(findings, list) or not all(isinstance(item, Mapping) for item in findings):
        raise StageError("context", "ctx lint 的 findings 字段无效")
    counts = Counter(str(item.get("severity", "error")) for item in findings)
    if not set(counts) <= {"error", "warning", "info"}:
        raise StageError("context", "ctx lint 返回了未知 severity")
    expected_lint_exit = 1 if counts.get("error", 0) else 0
    lint_exit = getattr(lint, "returncode", None) if "lint" in locals() else None
    if lint_exit is not None and lint_exit != expected_lint_exit:
        raise StageError("context", "ctx lint 的退出码与 findings 不一致")
    _write_conflicts(session, findings)

    runtime: Dict[str, Any] = {
        "status": "not-supplied",
        "evidence": "none",
        "note": "没有给 --context-transcript；这里只证明仓库声明了哪些上下文源，不证明运行时实际加载了它们。",
    }
    runtime_gate_path = session.path("context.gate.json")
    if opts.context_transcript is not None:
        gate_proc = _run_stage_tool(
            "context",
            tool,
            [
                "gate",
                "--dir", str(opts.workspace),
                "--manifest", str(manifest_path),
                "--transcript", str(opts.context_transcript),
                "--format", "json",
            ],
            cwd=opts.workspace,
        )
        _save_log(session, "ctx.gate", gate_proc)
        if gate_proc.returncode not in (0, 1):
            raise StageError(
                "context", "ctx gate 无法审计 transcript",
                detail=(gate_proc.stderr or gate_proc.stdout)[:1200],
            )
        gate_payload = _load_json(gate_proc.stdout, stage="context")
        if gate_payload.get("schema") != "ctxplane/gate/v1":
            raise StageError(
                "context", "ctx gate 返回了未知 schema",
                detail=str(gate_payload.get("schema")),
            )
        checks = gate_payload.get("checks")
        if not isinstance(checks, list) or not all(
            isinstance(item, Mapping)
            and isinstance(item.get("name"), str)
            and item.get("status") in {"pass", "warn", "fail"}
            and isinstance(item.get("summary"), str)
            for item in checks
        ):
            raise StageError("context", "ctx gate 的 checks 字段无效")
        expected_gate_status = (
            "fail" if any(item["status"] == "fail" for item in checks)
            else "warn" if any(item["status"] == "warn" for item in checks)
            else "pass"
        )
        if gate_payload.get("status") != expected_gate_status:
            raise StageError("context", "ctx gate 的 status 与 checks 不一致")
        expected_gate_exit = 1 if expected_gate_status == "fail" else 0
        if gate_proc.returncode != expected_gate_exit:
            raise StageError("context", "ctx gate 的退出码与报告结论不一致")
        runtime_gate_path.write_text(
            json.dumps(gate_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        runtime = {
            "status": str(gate_payload.get("status") or "unknown"),
            "evidence": "transcript",
            "transcript": str(opts.context_transcript.resolve()),
            "checks": [
                {
                    "name": str(item.get("name") or ""),
                    "status": str(item.get("status") or "unknown"),
                    "summary": str(item.get("summary") or ""),
                }
                for item in checks
            ],
            "exit_code": int(gate_proc.returncode),
        }
        session.artifact("context_gate", runtime_gate_path)

    session.artifact("context_manifest", manifest_path)
    session.artifact("conflicts", session.path("conflicts.txt"))
    stats = manifest.get("stats") or {}
    manifest_budget = manifest.get("budget")
    budget_tokens = (
        manifest_budget.get("max_context_tokens")
        if isinstance(manifest_budget, Mapping)
        else None
    )
    lint_stats = lint_payload.get("stats")
    if budget_tokens is None and isinstance(lint_stats, Mapping):
        budget_tokens = lint_stats.get("max_context_tokens")
    payload = {
        "status": "ok",
        "scope": "declared-context-sources",
        "runtime": runtime,
        "entries": stats.get("entries"),
        "tokens_est": stats.get("total_tokens_est"),
        "budget_tokens": budget_tokens,
        "errors": counts.get("error", 0),
        "warnings": counts.get("warning", 0),
        "info": counts.get("info", 0),
        "by_code": lint_payload.get("by_code") or {},
        "tool": tool.source,
        "cache": {
            "enabled": opts.context_cache,
            "hit": cached is not None,
            "reason": cache_reason,
            "rule_version": identity["rule_version"],
            "tool_version": identity["tool_version"],
            "input_files": len(identity["files"]),
            "fingerprint": digest,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
        },
    }
    if opts.strict_context and payload["errors"]:
        payload["status"] = "conflicts"
    elif opts.strict_context and runtime.get("status") == "fail":
        payload["status"] = "conflicts"
    return payload


def _write_conflicts(session: Session, findings: Sequence[Mapping[str, Any]], limit: int = 40) -> None:
    lines = ["# 上下文规则冲突（ctxplane lint）", ""]
    if not findings:
        lines.append("没有发现冲突。")
    else:
        lines.append(f"共 {len(findings)} 条，按严重度排序；完整 JSON 见 ctx.lint.log（可用 --format json 复跑）。")
        lines.append("")
        for item in findings[:limit]:
            severity = str(item.get("severity", "")).upper()
            lines.append(
                f"- [{severity}] {item.get('code')} {item.get('path')}:{item.get('line')} — "
                f"{item.get('message')}"
            )
            if item.get("suggestion"):
                lines.append(f"  - 建议：{item['suggestion']}")
        if len(findings) > limit:
            lines.append(f"- … 还有 {len(findings) - limit} 条")
    session.path("conflicts.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------- replay
def _replay_payload(data: Mapping[str, Any], cassette: Path, tool_source: str, *, single_run: bool) -> Dict[str, Any]:
    server = data.get("server") or {}
    unmatched = int(server.get("unmatched") or 0)
    return {
        "status": "drift" if unmatched else "ok",
        "matched": int(server.get("matched") or 0),
        "served": int(server.get("served") or 0),
        "unmatched": unmatched,
        "exit_code": data.get("exit_code"),
        "blocked_egress": len(data.get("blocked_egress") or []),
        "isolate": False if single_run else True,
        "single_run": single_run,
        "duration_ms": data.get("duration_ms"),
        "cassette": str(cassette.resolve()),
        "tool": tool_source,
    }


def _apply_replay_gate(
    tool: LocatedTool,
    session: Session,
    opts: RunOptions,
    run_dir: Path,
) -> Dict[str, Any]:
    """Evaluate assertions against the saved replay, without a second agent run."""
    gate_path = session.path("replay/gate.json")
    args = [
        "gate",
        "--cassette", str(Path(opts.cassette).resolve()),
        "--run-dir", str(run_dir),
        "--format", "json",
    ]
    if opts.assertions is not None:
        args += ["--assertions", str(opts.assertions)]
    if opts.allow_exit_codes_explicit:
        for code in opts.allow_exit_codes:
            args += ["--allow-exit-code", str(code)]
    proc = _run_stage_tool("replay", tool, args, cwd=opts.workspace)
    _save_log(session, "replaykit.gate", proc)
    if proc.returncode not in (0, 1):
        raise StageError(
            "replay", "replaykit gate 无法审计已保存的回放",
            detail=(proc.stderr or proc.stdout)[-1600:],
        )
    if not proc.stdout.strip():
        raise StageError("replay", "replaykit gate 没有返回 JSON 结论")
    payload = _load_json(proc.stdout, stage="replay")
    if payload.get("schema") != "replaykit/gate@1":
        raise StageError(
            "replay", "replaykit gate 返回了未知 schema",
            detail=str(payload.get("schema")),
        )
    checks = payload.get("checks")
    if not isinstance(checks, list) or not all(
        isinstance(item, Mapping)
        and isinstance(item.get("code"), str)
        and bool(item.get("code"))
        and isinstance(item.get("ok"), bool)
        and item.get("severity") in {"error", "warning", "info"}
        and isinstance(item.get("message"), str)
        and isinstance(item.get("subject"), str)
        for item in checks
    ):
        raise StageError("replay", "replaykit gate 的 checks 字段无效")
    passed = payload.get("passed")
    if not isinstance(passed, bool):
        raise StageError("replay", "replaykit gate 的 passed 字段无效")
    expected_passed = all(
        item["ok"] or item["severity"] != "error" for item in checks
    )
    if passed != expected_passed:
        raise StageError("replay", "replaykit gate 的 passed 与 checks 不一致")
    reported_exit = payload.get("exit_code")
    if not isinstance(reported_exit, int):
        raise StageError("replay", "replaykit gate 的 exit_code 字段无效")
    expected_exit = 0 if passed else 1
    if reported_exit != expected_exit or proc.returncode != expected_exit:
        raise StageError("replay", "replaykit gate 的退出码与结论不一致")
    gate_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    session.artifact("replay_gate", gate_path)
    failed = [item for item in checks if item["ok"] is False]
    assertions = payload.get("assertions") if isinstance(payload.get("assertions"), dict) else {}
    allowed = assertions.get("allow_exit_codes")
    if not isinstance(allowed, list) or not all(isinstance(item, int) for item in allowed):
        allowed = []
    return {
        "status": "pass" if passed else "fail",
        "passed": passed,
        "exit_code": proc.returncode,
        "checks": len(checks),
        "failed": len(failed),
        "failed_codes": sorted({str(item.get("code")) for item in failed}),
        "warnings": [
            str(item.get("message") or item.get("code"))
            for item in failed if item.get("severity") != "error"
        ],
        "assertions": str(opts.assertions) if opts.assertions else "defaults",
        "allow_exit_codes": allowed,
        "tool": tool.source,
    }


def stage_replay(tool: LocatedTool, session: Session, opts: RunOptions) -> Dict[str, Any]:
    """断网回放：验证「同样的输入会不会得到同样的行为」，$0。"""
    if opts.cassette is None:
        raise StageError("replay", "没有给 --cassette")
    if not Path(opts.cassette).is_file():
        raise StageError("replay", f"cassette 不存在: {opts.cassette}")
    run_dir = session.directory / "replay"
    run_dir.mkdir(parents=True, exist_ok=True)
    args = [
        "run",
        "--cassette", str(opts.cassette),
        "--out", str(run_dir),
        "--cwd", str(opts.workspace),
        "--isolate",
        "--",
        *opts.command,
    ]
    proc = _run_stage_tool(
        "replay", tool, args, cwd=opts.workspace, timeout=1800
    )
    _save_log(session, "replaykit.run", proc)
    run_json_path = run_dir / "run.json"
    if not run_json_path.is_file():
        raise StageError(
            "replay", "回放没有产出 run.json",
            detail=(proc.stderr or proc.stdout)[-1200:],
        )
    data = _read_json(run_json_path, stage="replay")
    _validate_replay_run(data, stage="replay")
    payload = _replay_payload(data, Path(opts.cassette), tool.source, single_run=False)
    session.raw["replay_run"] = data
    session.artifact("replay_run", run_json_path)
    egress = run_dir / "egress.jsonl"
    if egress.is_file():
        session.artifact("egress", egress)
    payload["assertion_gate"] = _apply_replay_gate(tool, session, opts, run_dir)
    return payload


# --------------------------------------------------------------------- observe
def _observe_payload(document: Mapping[str, Any], tool_source: str, *, single_run: bool) -> Dict[str, Any]:
    cost = document.get("cost") or {}
    files = document.get("files") or {}
    coverage = (document.get("observations") or {}).get("coverage") or {}
    return {
        "status": "ok",
        "files_added": len(files.get("added") or []),
        "files_modified": len(files.get("modified") or []),
        "files_deleted": len(files.get("deleted") or []),
        "diff_lines": cost.get("diff_lines"),
        "commands": cost.get("commands"),
        "network": cost.get("network_calls"),
        "tools": cost.get("tool_calls"),
        "network_verified": coverage.get("network_verified"),
        "unobserved_runtimes": coverage.get("unobserved_runtimes") or [],
        "exit_code": (document.get("run") or {}).get("exit_code"),
        "single_run": single_run,
        "workspace_copy": (document.get("run") or {}).get("workspace_copy") or {},
        "plandiff_run_id": (document.get("run") or {}).get("id"),
        "tool": tool_source,
    }


def stage_observe(tool: LocatedTool, session: Session, opts: RunOptions) -> Dict[str, Any]:
    """有网观测：把一次运行变成本次任务的副作用清单（plandiff）。"""
    if opts.policy is None or not Path(opts.policy).is_file():
        raise StageError(
            "observe",
            f"策略文件不存在: {opts.policy or 'drygate.policy.json'}",
            detail="先在仓库根跑 `drygate init` 生成策略模板，或显式给 --policy。",
        )
    plandiff_path = session.path("plandiff.json")
    args = [
        "run",
        "--policy", str(opts.policy),
        "--dir", str(opts.workspace),
        "--workdir", "copy",
        "--json-out", str(plandiff_path),
    ]
    if opts.keep_workdir:
        args.append("--keep-workdir")
    args += ["--", *opts.command]
    proc = _run_stage_tool(
        "observe", tool, args, cwd=opts.workspace, timeout=1800
    )
    _save_log(session, "drygate.run", proc)
    if not plandiff_path.is_file():
        raise StageError("observe", "观测没有产出 plandiff.json", detail=(proc.stderr or proc.stdout)[-1200:])

    document = _read_json(plandiff_path, stage="observe")
    _validate_plandiff(document, stage="observe")
    payload = _observe_payload(document, tool.source, single_run=False)
    session.artifact("plandiff", plandiff_path)
    session.raw["plandiff"] = document
    return payload


def stage_single_run(
    replay_tool: LocatedTool,
    observe_tool: LocatedTool,
    session: Session,
    opts: RunOptions,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Execute the agent once inside replaykit, observed by drygate.

    drygate copies the workspace once and owns file/command/proxy observation.
    Its recording proxy denies every non-loopback destination, while replaykit
    provides the cassette server and the language hook that records raw egress.
    The replay result and replaykit tool events are merged into the same
    plandiff before policy adjudication.
    """
    if opts.cassette is None or not Path(opts.cassette).is_file():
        raise StageError("single-run", "没有可用的 cassette")
    if opts.policy is None or not Path(opts.policy).is_file():
        raise StageError("single-run", f"策略文件不存在: {opts.policy or 'drygate.policy.json'}")

    replay_dir = session.directory / "replay"
    replay_dir.mkdir(parents=True, exist_ok=True)
    plandiff_path = session.path("plandiff.json")
    replay_args = [
        "run",
        "--cassette", str(Path(opts.cassette).resolve()),
        "--out", str(replay_dir),
        "--", *opts.command,
    ]
    nested = replay_tool.command(replay_args)
    observed_args = [
        "run",
        "--policy", str(opts.policy),
        "--dir", str(opts.workspace),
        "--workdir", "copy",
        "--copy-mode", opts.copy_mode,
        "--offline-proxy",
        "--json-out", str(plandiff_path),
    ]
    if opts.keep_workdir:
        observed_args.append("--keep-workdir")
    observed_args += ["--", *nested]
    proc = _run_stage_tool(
        "single-run",
        observe_tool,
        observed_args,
        cwd=opts.workspace,
        timeout=1800,
        env_extra={
            "PYTHONPATH": _combined_pythonpath(observe_tool, replay_tool),
            "REPLAYKIT_KEEP_PROXY": "1",
            "REPLAYKIT_HOOK_DRYGATE": "1",
            "NO_PROXY": "",
            "no_proxy": "",
        },
    )
    _save_log(session, "single-run", proc)

    replay_json_path = replay_dir / "run.json"
    if not replay_json_path.is_file():
        raise StageError(
            "single-run", "一次执行没有产出 replaykit run.json",
            detail=(proc.stderr or proc.stdout)[-1600:],
        )
    if not plandiff_path.is_file():
        raise StageError(
            "single-run", "一次执行没有产出 plandiff.json",
            detail=(proc.stderr or proc.stdout)[-1600:],
        )
    replay_run = _read_json(replay_json_path, stage="replay")
    _validate_replay_run(replay_run, stage="replay")
    _validate_plandiff(_read_json(plandiff_path, stage="single-run"), stage="single-run")
    document = _merge_single_run(session, replay_run, replay_dir)

    replay_payload = _replay_payload(
        replay_run, Path(opts.cassette), replay_tool.source, single_run=True
    )
    observe_payload = _observe_payload(document, observe_tool.source, single_run=True)
    session.raw["replay_run"] = replay_run
    session.raw["plandiff"] = document
    session.artifact("replay_run", replay_json_path)
    egress = replay_dir / "egress.jsonl"
    if egress.is_file():
        session.artifact("egress", egress)
    session.artifact("plandiff", plandiff_path)
    replay_payload["assertion_gate"] = _apply_replay_gate(
        replay_tool, session, opts, replay_dir
    )
    return replay_payload, observe_payload


# ------------------------------------------------------------------------ gate
def stage_gate(tool: LocatedTool, session: Session, opts: RunOptions) -> Dict[str, Any]:
    """策略裁定：一份给人看（markdown）、一份给机器看（JSON/SARIF）。"""
    if opts.policy is None or not Path(opts.policy).is_file():
        raise StageError("gate", "没有策略文件，无法裁定")
    plandiff = session.path("plandiff.json")
    if not plandiff.is_file():
        raise StageError("gate", "没有 plandiff.json，先跑 observe 阶段")

    common = [str(plandiff), "--policy", str(opts.policy)]
    if opts.baseline:
        common += ["--baseline", str(opts.baseline)]

    verdict_proc = _run_stage_tool(
        "gate", tool, ["check", *common, "--format", "json"]
    )
    _save_log(session, "drygate.check", verdict_proc)
    if verdict_proc.returncode not in (0, 1):
        raise StageError(
            "gate", "drygate check 执行失败",
            detail=(verdict_proc.stderr or verdict_proc.stdout)[:1600],
        )
    if not verdict_proc.stdout.strip():
        raise StageError("gate", "drygate check 没有返回 JSON 结论")
    verdict = _load_json(verdict_proc.stdout, stage="gate")
    if verdict.get("schema") != "drygate/verdict@1":
        raise StageError(
            "gate", "drygate check 返回了未知 schema",
            detail=str(verdict.get("schema")),
        )
    if verdict.get("conclusion") not in {"pass", "warn", "fail"}:
        raise StageError("gate", "drygate check 的 conclusion 无效")
    if not isinstance(verdict.get("summary"), Mapping):
        raise StageError("gate", "drygate check 的 summary 字段无效")
    violations = verdict.get("violations")
    if not isinstance(violations, list):
        raise StageError("gate", "drygate check 的 violations 字段必须是数组")
    for index, item in enumerate(violations):
        if not isinstance(item, Mapping):
            raise StageError("gate", f"violations[{index}] 必须是对象")
        if not isinstance(item.get("code"), str) or not item.get("code"):
            raise StageError("gate", f"violations[{index}].code 无效")
        if item.get("severity") not in {"error", "warning", "info"}:
            raise StageError("gate", f"violations[{index}].severity 无效")
        if not isinstance(item.get("subject"), str):
            raise StageError("gate", f"violations[{index}].subject 无效")
    counts = Counter(str(item.get("severity", "error")) for item in violations)
    expected_conclusion = (
        "fail" if counts.get("error", 0)
        else "warn" if counts.get("warning", 0)
        else "pass"
    )
    if verdict.get("conclusion") != expected_conclusion:
        raise StageError("gate", "drygate check 的 conclusion 与 violations 不一致")
    expected_exit = 1 if expected_conclusion == "fail" else 0
    if verdict_proc.returncode != expected_exit:
        raise StageError("gate", "drygate check 的退出码与结论不一致")

    gate_md = session.path("gate.md")
    gate_sarif = session.path("gate.sarif")
    markdown_proc = _run_stage_tool(
        "gate",
        tool, ["check", *common, "--format", "markdown", "--out", str(gate_md)]
    )
    _save_log(session, "drygate.markdown", markdown_proc)
    sarif_proc = _run_stage_tool(
        "gate",
        tool, ["check", *common, "--format", "sarif", "--out", str(gate_sarif)]
    )
    _save_log(session, "drygate.sarif", sarif_proc)
    for name, proc in (("markdown", markdown_proc), ("sarif", sarif_proc)):
        if proc.returncode not in (0, 1) or proc.returncode != verdict_proc.returncode:
            raise StageError(
                "gate", f"drygate check --format {name} 的退出码与 JSON 结论不一致",
                detail=(proc.stderr or proc.stdout)[:1200],
            )
    if not gate_md.is_file() or gate_md.stat().st_size == 0:
        raise StageError("gate", "drygate 没有产出非空 Markdown 报告")
    markdown = gate_md.read_text(encoding="utf-8", errors="replace")
    if not _has_markdown_heading(markdown):
        raise StageError("gate", "drygate Markdown 报告内容无效")
    if not gate_sarif.is_file() or gate_sarif.stat().st_size == 0:
        raise StageError("gate", "drygate 没有产出非空 SARIF 报告")
    sarif = _read_json(gate_sarif, stage="gate")
    if sarif.get("version") != "2.1.0" or not isinstance(sarif.get("runs"), list):
        raise StageError("gate", "drygate SARIF 报告不是有效的 2.1.0 文档")

    verdict_path = session.path("drygate.verdict.json")
    verdict_path.write_text(
        json.dumps(verdict, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    session.artifact("gate_md", gate_md)
    session.artifact("gate_sarif", gate_sarif)
    session.artifact("verdict", verdict_path)
    return {
        "status": "fail" if counts.get("error", 0) else "pass",
        "conclusion": verdict.get("conclusion"),
        "errors": counts.get("error", 0),
        "warnings": counts.get("warning", 0),
        "codes": sorted({str(item.get("code")) for item in violations if item.get("code")}),
        "exit_code": int(verdict_proc.returncode),
        "tool": tool.source,
    }


# ------------------------------------------------------------------- pipeline
def decide_exit_code(
    session: Session,
    *,
    strict_context: bool = False,
    strict_coverage: bool = False,
) -> tuple[str, int]:
    """把四个阶段的结论压成一个退出码：0 通过 / 1 结论不好 / 2 用法或环境问题。"""
    gate = session.stages.get("gate") or {}
    replay = session.stages.get("replay") or {}
    context = session.stages.get("context") or {}

    if session.stages.get("error"):
        return "error", 2
    # --strict-context 是显式要求：「规则自己打架」比「这次越权」更该先修，
    # 所以它排在最前面，用 2（配置问题）而不是 1（结论问题）。
    if strict_context and context.get("status") == "conflicts":
        return "conflicts", 2
    if (session.execution or {}).get("command_status") == "failed":
        return "execution", 1
    assertion_gate = replay.get("assertion_gate") or {}
    if assertion_gate.get("status") == "fail":
        return "replay_assertions", 1
    coverage = ((session.raw.get("plandiff") or {}).get("observations") or {}).get("coverage") or {}
    if strict_coverage and coverage.get("network_verified") is False:
        return "coverage", 1
    if gate and gate.get("status") == "fail":
        return "fail", 1
    if replay and replay.get("status") == "drift":
        return "drift", 1
    return "pass", 0


def _finalize_execution(session: Session, opts: RunOptions) -> None:
    """Separate process execution from cassette and policy verdicts."""
    replay = session.stages.get("replay") or {}
    observe = session.stages.get("observe") or {}
    mode = str((session.execution or {}).get("mode") or "separate-runs")
    sources: List[tuple[str, Mapping[str, Any]]] = []
    if mode == "single-run":
        if replay.get("status") not in (None, "skipped"):
            sources.append(("single-run", replay))
        elif observe.get("status") not in (None, "skipped"):
            sources.append(("single-run", observe))
    else:
        for name, stage in (("replay", replay), ("observe", observe)):
            if stage.get("status") not in (None, "skipped"):
                sources.append((name, stage))

    allowed = list(opts.allow_exit_codes)
    assertion_gate = replay.get("assertion_gate") or {}
    assertion_allowed = assertion_gate.get("allow_exit_codes") or []
    if not opts.allow_exit_codes_explicit and assertion_allowed:
        allowed = [int(item) for item in assertion_allowed]

    executions: List[Dict[str, Any]] = []
    for name, stage in sources:
        raw_code = stage.get("exit_code")
        code = int(raw_code) if isinstance(raw_code, int) else None
        executions.append(
            {
                "stage": name,
                "exit_code": code,
                "status": "ok" if code is not None and code in allowed else "failed",
            }
        )
    failed = any(item["status"] == "failed" for item in executions)
    session.execution.update(
        {
            "allowed_exit_codes": allowed,
            "command_exits": executions,
            "command_exit": executions[0]["exit_code"] if len(executions) == 1 else None,
            "command_status": "failed" if failed else ("ok" if executions else "not-run"),
        }
    )


def _validate(opts: RunOptions) -> None:
    """开跑之前的硬性检查：坏消息要在跑任何东西之前给。"""
    if not opts.command:
        raise StageError("run", '缺少 agent 命令，例如：agentstack run --cassette c.json -- python agent.py')
    if not Path(opts.workspace).is_dir():
        raise StageError("run", f"工作区不存在: {opts.workspace}")
    if opts.do_observe and (opts.policy is None or not Path(opts.policy).is_file()):
        raise StageError(
            "run",
            f"策略文件不存在: {opts.policy or 'drygate.policy.json'}",
            detail="先跑 `agentstack init` 生成策略模板与 .drygateignore；或显式给 --policy <文件>。",
        )
    if opts.do_replay and (opts.cassette is None or not Path(opts.cassette).is_file()):
        raise StageError(
            "replay",
            f"cassette 不存在: {opts.cassette}",
            detail="先跑 `agentstack capture -- python <你的 agent 命令>` 录一次，或去掉 --cassette 只做观测。",
        )
    if opts.assertions is not None and not Path(opts.assertions).is_file():
        raise StageError("replay", f"断言文件不存在: {opts.assertions}")
    if opts.context_transcript is not None and not Path(opts.context_transcript).is_file():
        raise StageError("context", f"context transcript 不存在: {opts.context_transcript}")


def run_all(
    opts: RunOptions,
    tools: Mapping[str, LocatedTool],
    *,
    progress=None,
) -> Session:
    """按 context → replay → observe → gate 跑一遍，产物全部落进同一个 run 目录。"""
    def say(message: str) -> None:
        if progress:
            progress(message)

    session = Session.create(opts.out_root, Path(opts.workspace), opts.command, opts.goal)
    session.collect_versions(tools)
    say(f"run {session.id}  → {session.directory}")

    try:
        _validate(opts)
        single_run = opts.do_replay and opts.do_observe
        if single_run:
            session.execution.update({
                "mode": "single-run",
                "note": "一次 agent 执行同时产出 cassette 回放结果和 drygate plandiff。",
            })
        if opts.do_context:
            say("[1/4] context  ctxplane build + lint")
            session.record("context", **stage_context(tools["ctx"], session, opts))
        else:
            session.record("context", status="skipped", reason="--no-context")
        if single_run:
            say("[2-3/4] replay+observe  一次执行（cassette 回放 + drygate 观测）")
            replay, observe = stage_single_run(
                tools["replaykit"], tools["drygate"], session, opts
            )
            session.record("replay", **replay)
            session.record("observe", **observe)
        elif opts.do_replay:
            say("[2/4] replay   replaykit run（断网回放）")
            session.record("replay", **stage_replay(tools["replaykit"], session, opts))
        else:
            reason = "--no-replay" if opts.cassette is not None else "没有给 --cassette"
            session.record("replay", status="skipped", reason=reason)
        if not single_run and opts.do_observe:
            say("[3/4] observe  drygate run（有网观测）")
            session.record("observe", **stage_observe(tools["drygate"], session, opts))
        elif not single_run:
            session.record("observe", status="skipped", reason="--no-observe")
        if opts.do_gate:
            if session.path("plandiff.json").is_file():
                say("[4/4] gate     drygate check（策略裁定）")
                session.record("gate", **stage_gate(tools["drygate"], session, opts))
            else:
                session.record("gate", status="skipped", reason="没有 plandiff（observe 未执行）")
        else:
            session.record("gate", status="skipped", reason="--no-gate")
    except StageError as exc:
        # 中途跑不下去也要留台账：一个空的 run 目录比一次失败的记录更难排查
        session.record(
            "error",
            failed_stage=exc.stage,
            message=str(exc),
            detail=(exc.detail or "")[:2000],
        )
        raise
    finally:
        _finalize_execution(session, opts)
        status, code = decide_exit_code(
            session,
            strict_context=opts.strict_context,
            strict_coverage=opts.strict_coverage,
        )
        gate = session.stages.get("gate") or {}
        session.finish(
            status=status,
            exit_code=code,
            violations={"errors": gate.get("errors", 0), "warnings": gate.get("warnings", 0)},
        )
        session.check_consistency(
            cassette=opts.cassette,
            plandiff=session.raw.get("plandiff"),
            replay_run=session.raw.get("replay_run"),
        )
        from .render import render_markdown  # 避免顶层循环导入

        session.path("summary.md").write_text(
            render_markdown(session), encoding="utf-8", newline="\n"
        )
        session.write()
    return session

