"""四个阶段：``context`` → ``replay`` → ``observe`` → ``gate``。

每个阶段都是"外部命令 + 解析产物 + 记一行结论"，编排层不重写任何算法。
失败处理分两类：**环境坏了**（缺工具、缺策略）直接抛 StageError 退出码 2；
**结论不好**（回放漂移、门禁不过）如实记录，用退出码 1 表达。
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .session import Session
from .tools import LocatedTool, run_tool


class StageError(RuntimeError):
    """环境/用法问题：某个阶段无法执行。"""

    def __init__(self, stage: str, message: str, *, detail: str = "") -> None:
        super().__init__(f"{stage}: {message}")
        self.stage = stage
        self.detail = detail


@dataclass
class RunOptions:
    """``as run`` 的全部输入。"""

    workspace: Path
    command: List[str] = field(default_factory=list)
    goal: str = ""
    policy: Optional[Path] = None
    cassette: Optional[Path] = None
    out_root: Path = Path(".agentstack")
    baseline: Optional[Path] = None
    keep_workdir: bool = False
    strict_context: bool = False
    do_context: bool = True
    do_replay: bool = True
    do_observe: bool = True
    do_gate: bool = True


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


# --------------------------------------------------------------------- context
def stage_context(tool: LocatedTool, session: Session, opts: RunOptions) -> Dict[str, Any]:
    """编译上下文清单 + 语义冲突 lint。**不阻断**：冲突是信息，不是错误。"""
    manifest_path = session.path("context.manifest.json")
    build = run_tool(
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
        manifest = {}
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    lint = run_tool(
        tool,
        ["lint", "--dir", str(opts.workspace), "--manifest", str(manifest_path), "--format", "json"],
        cwd=opts.workspace,
    )
    _save_log(session, "ctx.lint", lint)
    # ctx lint 在有 error 时退出码 1：那是结论，不是失败
    lint_payload: Dict[str, Any] = {}
    if lint.stdout.strip():
        try:
            lint_payload = _load_json(lint.stdout, stage="context")
        except StageError:
            lint_payload = {}

    findings = lint_payload.get("findings") or []
    counts = Counter(str(item.get("severity", "error")) for item in findings)
    _write_conflicts(session, findings)

    session.artifact("context_manifest", manifest_path)
    session.artifact("conflicts", session.path("conflicts.txt"))
    stats = manifest.get("stats") or {}
    payload = {
        "status": "ok",
        "entries": stats.get("entries"),
        "tokens_est": stats.get("total_tokens_est"),
        "budget_tokens": (manifest.get("budget") or {}).get("max_context_tokens"),
        "errors": counts.get("error", 0),
        "warnings": counts.get("warning", 0),
        "info": counts.get("info", 0),
        "by_code": lint_payload.get("by_code") or {},
        "tool": tool.source,
    }
    if opts.strict_context and payload["errors"]:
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
    proc = run_tool(tool, args, cwd=opts.workspace, timeout=1800)
    _save_log(session, "replaykit.run", proc)
    run_json_path = run_dir / "run.json"
    if not run_json_path.is_file():
        raise StageError(
            "replay", "回放没有产出 run.json",
            detail=(proc.stderr or proc.stdout)[-1200:],
        )
    data = json.loads(run_json_path.read_text(encoding="utf-8"))
    server = data.get("server") or {}
    unmatched = int(server.get("unmatched") or 0)
    payload = {
        "status": "drift" if unmatched else "ok",
        "matched": int(server.get("matched") or 0),
        "served": int(server.get("served") or 0),
        "unmatched": unmatched,
        "exit_code": data.get("exit_code"),
        "blocked_egress": len(data.get("blocked_egress") or []),
        "isolate": True,
        "duration_ms": data.get("duration_ms"),
        "cassette": str(Path(opts.cassette).resolve()),
        "tool": tool.source,
    }
    session.raw["replay_run"] = data
    session.artifact("replay_run", run_json_path)
    egress = run_dir / "egress.jsonl"
    if egress.is_file():
        session.artifact("egress", egress)
    return payload


# --------------------------------------------------------------------- observe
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
    proc = run_tool(tool, args, cwd=opts.workspace, timeout=1800)
    _save_log(session, "drygate.run", proc)
    if not plandiff_path.is_file():
        raise StageError("observe", "观测没有产出 plandiff.json", detail=(proc.stderr or proc.stdout)[-1200:])

    document = json.loads(plandiff_path.read_text(encoding="utf-8"))
    cost = document.get("cost") or {}
    files = document.get("files") or {}
    coverage = (document.get("observations") or {}).get("coverage") or {}
    payload = {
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
        "plandiff_run_id": (document.get("run") or {}).get("id"),
        "tool": tool.source,
    }
    session.artifact("plandiff", plandiff_path)
    session.raw["plandiff"] = document
    return payload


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

    verdict_proc = run_tool(tool, ["check", *common, "--format", "json"])
    _save_log(session, "drygate.check", verdict_proc)
    verdict: Dict[str, Any] = {}
    if verdict_proc.stdout.strip():
        try:
            verdict = _load_json(verdict_proc.stdout, stage="gate")
        except StageError:
            verdict = {}
    violations = verdict.get("violations") or []
    counts = Counter(str(item.get("severity", "error")) for item in violations)

    gate_md = session.path("gate.md")
    gate_sarif = session.path("gate.sarif")
    run_tool(tool, ["check", *common, "--format", "markdown", "--out", str(gate_md)])
    run_tool(tool, ["check", *common, "--format", "sarif", "--out", str(gate_sarif)])

    session.artifact("gate_md", gate_md)
    session.artifact("gate_sarif", gate_sarif)
    session.artifact("verdict", session.path("drygate.check.log"))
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
def decide_exit_code(session: Session, *, strict_context: bool = False) -> tuple[str, int]:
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
    if gate and gate.get("status") == "fail":
        return "fail", 1
    if replay and replay.get("status") == "drift":
        return "drift", 1
    return "pass", 0


def _validate(opts: RunOptions) -> None:
    """开跑之前的硬性检查：坏消息要在跑任何东西之前给。"""
    if not opts.command:
        raise StageError("run", '缺少 agent 命令，例如：as run --cassette c.json -- python agent.py')
    if not Path(opts.workspace).is_dir():
        raise StageError("run", f"工作区不存在: {opts.workspace}")
    if opts.do_observe and (opts.policy is None or not Path(opts.policy).is_file()):
        raise StageError(
            "run",
            f"策略文件不存在: {opts.policy or 'drygate.policy.json'}",
            detail="先跑 `as init` 生成策略模板与 .drygateignore；或显式给 --policy <文件>。",
        )
    if opts.do_replay and (opts.cassette is None or not Path(opts.cassette).is_file()):
        raise StageError(
            "replay",
            f"cassette 不存在: {opts.cassette}",
            detail="先跑 `as capture -- python <你的 agent 命令>` 录一次，或去掉 --cassette 只做观测。",
        )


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
        if opts.do_context:
            say("[1/4] context  ctxplane build + lint")
            session.record("context", **stage_context(tools["ctx"], session, opts))
        else:
            session.record("context", status="skipped", reason="--no-context")
        if opts.do_replay:
            say("[2/4] replay   replaykit run（断网回放）")
            session.record("replay", **stage_replay(tools["replaykit"], session, opts))
        else:
            reason = "--no-replay" if opts.cassette is not None else "没有给 --cassette"
            session.record("replay", status="skipped", reason=reason)
        if opts.do_observe:
            say("[3/4] observe  drygate run（有网观测）")
            session.record("observe", **stage_observe(tools["drygate"], session, opts))
        else:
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
        status, code = decide_exit_code(session, strict_context=opts.strict_context)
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

