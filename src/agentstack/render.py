"""渲染：终端摘要（人读）+ ``summary.md``（进 PR / artifact）。

原则：先给结论，再给数字，最后给"这次不能信什么"（warnings）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from .session import Session

MARKS = {"ok": "ok  ", "pass": "PASS", "fail": "FAIL", "drift": "DRIFT", "skipped": "skip",
         "conflicts": "CONF", "coverage": "COVER"}


def _mark(status: Any) -> str:
    return MARKS.get(str(status), str(status))


def _stage_line(name: str, stage: Mapping[str, Any]) -> str:
    status = _mark(stage.get("status", "?"))
    if stage.get("status") == "skipped":
        return f"  {name:8s} {status:5s} {stage.get('reason', '')}"
    if name == "context":
        detail = (
            f"entries={stage.get('entries')} tokens~{stage.get('tokens_est')}"
            f" conflicts={stage.get('errors')}E/{stage.get('warnings')}W"
        )
    elif name == "replay":
        detail = (
            f"matched={stage.get('matched')}/{stage.get('served')}"
            f" unmatched={stage.get('unmatched')} exit={stage.get('exit_code')}"
        )
    elif name == "observe":
        detail = (
            f"files=+{stage.get('files_added')}~{stage.get('files_modified')}-{stage.get('files_deleted')}"
            f" commands={stage.get('commands')} network={stage.get('network')}"
            f" tools={stage.get('tools')}"
        )
        if stage.get("network_verified") is False:
            detail += " (network unverified)"
    elif name == "gate":
        detail = f"{stage.get('errors')} error / {stage.get('warnings')} warning"
        if stage.get("codes"):
            detail += "  codes=" + ",".join(stage["codes"][:8])
    else:
        detail = ""
    return f"  {name:8s} {status:5s} {detail}"


def render_summary(session: Session, *, color: bool = False) -> str:
    """终端里的一屏摘要。"""
    lines: List[str] = []
    git = session.git or {}
    where = f"{git.get('branch') or '-'}@{git.get('short') or '-'}"
    if git.get("dirty"):
        where += " (dirty)"
    verdict = session.verdict or {}
    lines.append(f"agentstack run {session.id}")
    lines.append(f"  workspace  {session.workspace}")
    lines.append(f"  command    {' '.join(session.command) or '-'}")
    lines.append(f"  git        {where}")
    lines.append("")
    for name in ("context", "replay", "observe", "gate"):
        stage = session.stages.get(name)
        if stage:
            lines.append(_stage_line(name, stage))
    lines.append("")
    lines.append(f"  verdict    {verdict.get('status', '?')} (exit={verdict.get('exit_code', '?')})")
    executions = (session.execution or {}).get("agent_invocations")
    lines.append(f"  artifacts  {session.directory}")
    if executions is not None:
        single = (session.execution or {}).get("mode") == "single-run"
        detail = {0: "没有任何阶段真正跑 agent",
                  1: "1 次执行：同时完成回放与观测" if single else "1 次执行：只跑了回放或只跑了观测",
                  2: "2 次执行：回放一次 + 观测一次"}.get(executions, "")
        suffix = f"  （{detail}）" if detail else ""
        lines.append(f"  agent runs {executions}{suffix}")
    if session.warnings:
        lines.append("")
        lines.append(f"  warnings   {len(session.warnings)} 条（session.json → consistency.warnings）")
        for item in session.warnings[:4]:
            lines.append(f"    - {item}")
        if len(session.warnings) > 4:
            lines.append(f"    - …还有 {len(session.warnings) - 4} 条")
    return "\n".join(lines)


def render_markdown(session: Session) -> str:
    """``summary.md``：贴进 PR 的那一版。"""
    git = session.git or {}
    verdict = session.verdict or {}
    stages = session.stages or {}
    lines: List[str] = []
    lines.append(f"<!-- agentstack:run {session.id} -->")
    lines.append("# agentstack · 一次任务，三份证据")
    lines.append("")
    lines.append(f"- run: `{session.id}`")
    lines.append(f"- workspace: `{session.workspace}`")
    lines.append(f"- command: `{' '.join(session.command) or '-'}`")
    lines.append(f"- git: `{git.get('branch') or '-'}@{git.get('short') or '-'}`"
                 + ("（有未提交改动）" if git.get("dirty") else ""))
    versions = ", ".join(f"{k} {v}" for k, v in (session.versions or {}).items() if v)
    if versions:
        lines.append(f"- versions: {versions}")
    lines.append(f"- 结论: **{verdict.get('status', '?')}**")
    lines.append("")
    lines.append("| 阶段 | 结论 | 关键数字 |")
    lines.append("|---|---|---|")
    for name in ("context", "replay", "observe", "gate"):
        stage = stages.get(name)
        if not stage:
            continue
        detail = _stage_line(name, stage).split(None, 2)
        lines.append(f"| {name} | {_mark(stage.get('status'))} | {detail[2] if len(detail) > 2 else ''} |")
    lines.append("")

    artifacts = session.artifacts or {}
    if artifacts:
        lines.append("## 产物")
        lines.append("")
        for key in sorted(artifacts):
            lines.append(f"- `{key}` → `{artifacts[key]}`")
        lines.append("")

    if session.warnings:
        lines.append("## 这次不能信什么")
        lines.append("")
        for item in session.warnings:
            lines.append(f"- {item}")
        lines.append("")

    context = stages.get("context") or {}
    if context.get("by_code"):
        lines.append("## 上下文规则问题分布")
        lines.append("")
        lines.append("`" + "`, `".join(f"{k}={v}" for k, v in sorted(context["by_code"].items())) + "`")
        lines.append("")

    lines.append("---")
    lines.append(
        "<sub>由 agentstack 生成；四个阶段分别调用 ctxplane / replaykit / drygate，"
        "每个包都可以单独使用。</sub>"
    )
    return "\n".join(lines) + "\n"
