"""Renderers: PR-comment markdown, SARIF, JUnit, JSON and a terminal report.

Every renderer is a pure function over ``(plandiff, verdict)`` so the formats
can be unit tested without touching the CLI.
"""

from __future__ import annotations

import json
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
from xml.etree import ElementTree

from . import VERDICT_SCHEMA, __version__
from .policy import RULE_DOCS, Verdict, Violation

__all__ = [
    "FORMATS",
    "render_markdown",
    "render_json",
    "render_sarif",
    "render_junit",
    "render_report",
    "render_check",
    "write_output",
    "colorize",
]

FORMATS: tuple[str, ...] = ("markdown", "json", "sarif", "junit")

_ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[36m",
    "magenta": "\033[35m",
}

_ICONS = {"fail": "❌", "warn": "⚠️", "pass": "✅"}


def colorize(text: str, color: "str | None", enabled: bool = True) -> str:
    """Wrap *text* in an ANSI colour when *enabled*."""
    if not enabled or not color or color not in _ANSI:
        return text
    return f"{_ANSI[color]}{text}{_ANSI['reset']}"


def _cell(value: Any) -> str:
    text = str(value if value is not None else "")
    return text.replace("|", "\\|").replace("\n", " ")


def _plural(count: int, singular: str, plural: str = "") -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _runs_summary(plandiff: Dict[str, Any]) -> str:
    run = plandiff.get("run") or {}
    parts = []
    if run.get("id"):
        parts.append(f"run `{run['id']}`")
    if run.get("exit_code") is not None:
        parts.append(f"agent exit `{run['exit_code']}`")
    if run.get("duration_s") is not None:
        parts.append(f"{float(run['duration_s']):.2f}s")
    if run.get("workdir_mode"):
        parts.append(f"workdir `{run['workdir_mode']}`")
    return " · ".join(parts)


def render_markdown(plandiff: Dict[str, Any], verdict: Verdict) -> str:
    """Render a PR-comment shaped markdown report."""
    summary = verdict.summary
    conclusion = verdict.conclusion
    icon = _ICONS.get(conclusion, "❔")
    headline = {
        "fail": f"门禁未通过：{summary.get('errors', 0)} 项越权/超限",
        "warn": f"门禁通过但有 {summary.get('warnings', 0)} 项提示",
        "pass": "门禁通过：本次 agent 变更未越权",
    }.get(conclusion, conclusion)

    lines: List[str] = []
    lines.append("<!-- drygate:check -->")
    lines.append(f"## {icon} drygate · {headline}")
    lines.append("")
    lines.append(f"**策略** `{summary.get('policy', '-')}` · 模式 `{summary.get('mode', '-')}`")
    lines.append("")
    runs = _runs_summary(plandiff)
    if runs:
        lines.append(f"{runs}")
        lines.append("")

    changed = summary.get("files_changed", 0)
    lines.append(
        "| 指标 | 值 |\n|---|---|\n"
        f"| 文件变更 | {changed}（+{summary.get('files_added', 0)} ~{summary.get('files_modified', 0)} "
        f"-{summary.get('files_deleted', 0)}） |\n"
        f"| diff 行数 | {summary.get('diff_lines', 0)} |\n"
        f"| 命令 | {summary.get('commands', 0)} |\n"
        f"| 网络调用 | {summary.get('network_calls', 0)} |\n"
        f"| 工具调用 | {summary.get('tool_calls', 0)} |"
    )
    lines.append("")

    if verdict.violations:
        lines.append("### 违规清单")
        lines.append("")
        lines.append("| # | 级别 | code | 对象 | 说明 | 建议 |")
        lines.append("|---|------|------|------|------|------|")
        for index, violation in enumerate(verdict.violations, start=1):
            badge = "🔴 error" if violation.severity == "error" else "🟡 warning"
            lines.append(
                f"| {index} | {badge} | `{violation.code}` | `{_cell(violation.subject)}` | "
                f"{_cell(violation.message)} | {_cell(violation.suggestion)} |"
            )
        lines.append("")
        details = [v for v in verdict.violations if v.evidence]
        if details:
            lines.append("<details><summary>证据明细（点击展开）</summary>")
            lines.append("")
            lines.append("```text")
            for violation in details:
                lines.append(f"[{violation.code}] {violation.subject}: {violation.evidence}")
            lines.append("```")
            lines.append("")
            lines.append("</details>")
            lines.append("")
    else:
        lines.append("### 违规清单")
        lines.append("")
        lines.append("无。所有写路径、出网目标、命令与工具参数均在策略范围内。")
        lines.append("")

    modified = [
        entry
        for entry in (plandiff.get("files") or {}).get("modified", [])
        if entry.get("diff")
    ]
    if modified:
        lines.append("### 文件 diff")
        lines.append("")
        for entry in modified[:10]:
            path = entry.get("path", "?")
            title = (
                f"{path}（+{entry.get('lines_added', 0)} / -{entry.get('lines_removed', 0)}"
                + ("，截断" if entry.get("truncated") else "")
                + "）"
            )
            lines.append(f"<details><summary>{_cell(title)}</summary>")
            lines.append("")
            lines.append("```diff")
            lines.append(str(entry.get("diff", "")).rstrip("\n"))
            lines.append("```")
            lines.append("")
            lines.append("</details>")
            lines.append("")
        if len(modified) > 10:
            lines.append(f"_还有 {len(modified) - 10} 个改动文件的 diff 省略（见 plandiff.json）。_")
            lines.append("")

    added = (plandiff.get("files") or {}).get("added", [])
    deleted = (plandiff.get("files") or {}).get("deleted", [])
    if added or deleted:
        lines.append("### 增删文件")
        lines.append("")
        for entry in added:
            lines.append(f"- `A` `{entry.get('path')}` ({entry.get('size')} B)")
        for entry in deleted:
            lines.append(f"- `D` `{entry.get('path')}` ({entry.get('size')} B)")
        lines.append("")

    lines.append("---")
    lines.append(
        f"<sub>drygate {__version__} · 观测为 best-effort（PATH shim + socket 钩子 + 收录代理 + 文件快照），"
        f"不是内核级隔离。详见 docs/architecture.md</sub>"
    )
    return "\n".join(lines) + "\n"


def render_json(plandiff: Dict[str, Any], verdict: Verdict) -> str:
    """Machine-readable verdict (``drygate/verdict@1``)."""
    payload = verdict.to_dict()
    payload["plandiff"] = {
        "schema": plandiff.get("schema"),
        "run_id": (plandiff.get("run") or {}).get("id"),
        "cost": plandiff.get("cost", {}),
    }
    payload["schema"] = VERDICT_SCHEMA
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _sarif_level(severity: str) -> str:
    return "error" if severity == "error" else "warning"


def render_sarif(plandiff: Dict[str, Any], verdict: Verdict) -> str:
    """SARIF 2.1.0 document understood by GitHub code scanning."""
    used_codes = sorted({v.code for v in verdict.violations}) or ["W001"]
    rules = []
    for code in used_codes:
        title, severity = RULE_DOCS.get(code, (code, "error"))
        rules.append(
            {
                "id": code,
                "name": title.replace("-", "_"),
                "shortDescription": {"text": title},
                "defaultConfiguration": {"level": _sarif_level(severity)},
                "helpUri": "https://github.com/drygate/drygate/blob/main/docs/policy-format.md",
            }
        )
    results = []
    for violation in verdict.violations:
        results.append(
            {
                "ruleId": violation.code,
                "level": _sarif_level(violation.severity),
                "message": {"text": violation.message},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": violation.subject.replace("\\", "/")}
                        }
                    }
                ],
                "partialFingerprints": {
                    "drygateSubject": f"{violation.code}:{violation.subject}"
                },
                "properties": {
                    "evidence": violation.evidence,
                    "suggestion": violation.suggestion,
                },
            }
        )
    document = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "drygate",
                        "version": __version__,
                        "informationUri": "https://github.com/drygate/drygate",
                        "rules": rules,
                    }
                },
                "results": results,
                "invocations": [
                    {
                        "executionSuccessful": verdict.exit_code() == 0,
                        "startTimeUtc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "workingDirectory": {
                            "uri": str((plandiff.get("run") or {}).get("cwd", ".")).replace("\\", "/")
                        },
                    }
                ],
                "properties": {
                    "drygateConclusion": verdict.conclusion,
                    "drygateRunId": (plandiff.get("run") or {}).get("id"),
                },
            }
        ],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def render_junit(plandiff: Dict[str, Any], verdict: Verdict) -> str:
    """JUnit XML so any CI test reporter can display the gate result."""
    failures = [v for v in verdict.violations if v.severity == "error"]
    warnings = [v for v in verdict.violations if v.severity != "error"]
    duration = float((plandiff.get("run") or {}).get("duration_s") or 0.0)

    suites = ElementTree.Element("testsuites")
    suites.set("name", "drygate")
    suite = ElementTree.SubElement(suites, "testsuite")

    cases: List[ElementTree.Element] = []
    for violation in failures:
        case = ElementTree.SubElement(suite, "testcase")
        case.set("classname", f"drygate.{violation.code}")
        case.set("name", f"{violation.code} {violation.subject}")
        failure = ElementTree.SubElement(case, "failure")
        failure.set("type", violation.code)
        failure.set("message", violation.message)
        failure.text = violation.evidence or violation.message
        cases.append(case)
    for violation in warnings:
        case = ElementTree.SubElement(suite, "testcase")
        case.set("classname", f"drygate.{violation.code}")
        case.set("name", f"{violation.code} {violation.subject}")
        output = ElementTree.SubElement(case, "system-out")
        output.text = f"warning: {violation.message} ({violation.evidence})"
        cases.append(case)
    if not cases:
        case = ElementTree.SubElement(suite, "testcase")
        case.set("classname", "drygate.policy")
        case.set("name", "policy-adherence")
        cases.append(case)

    suite.set("tests", str(len(cases)))
    suite.set("failures", str(len(failures)))
    suite.set("errors", "0")
    suite.set("skipped", "0")
    suite.set("time", f"{duration:.3f}")
    suites.set("tests", str(len(cases)))
    suites.set("failures", str(len(failures)))
    suites.set("errors", "0")

    body = ElementTree.tostring(suites, encoding="unicode")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + body + "\n"


def _format_bytes(count: Any) -> str:
    try:
        value = int(count)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} GB"


def render_report(plandiff: Dict[str, Any], color: bool = False) -> str:
    """Human-readable summary used by ``drygate report``."""
    run = plandiff.get("run") or {}
    files = plandiff.get("files") or {}
    cost = plandiff.get("cost") or {}
    host = socket.gethostname()

    out: List[str] = []
    out.append(f"{colorize('drygate report', 'blue', color)} — run {run.get('id', '-')}")
    out.append(
        f"  host      {host} · python {run.get('python', '-')} · {run.get('platform', '-')}"
    )
    out.append(
        f"  command   {' '.join(run.get('argv') or []) or '-'}   "
        f"exit={run.get('exit_code')}  {float(run.get('duration_s') or 0):.2f}s"
    )
    out.append(f"  workdir   {run.get('workdir', '-')} ({run.get('workdir_mode', '-')})")
    out.append("")

    added = files.get("added", [])
    modified = files.get("modified", [])
    deleted = files.get("deleted", [])
    header = (
        f"{colorize('files', 'bold', color)}   "
        f"+{len(added)} ~{len(modified)} -{len(deleted)}   "
        f"diff +{cost.get('diff_lines', 0)} lines"
    )
    out.append(header)
    for entry in added:
        out.append(f"  {colorize('A', 'green', color)} {entry.get('path')}  ({_format_bytes(entry.get('size'))})")
    for entry in modified:
        flag = " (binary)" if entry.get("binary") else ""
        flag += " (truncated)" if entry.get("truncated") else ""
        out.append(
            f"  {colorize('M', 'yellow', color)} {entry.get('path')}  "
            f"+{entry.get('lines_added', 0)}/-{entry.get('lines_removed', 0)}{flag}"
        )
    for entry in deleted:
        out.append(f"  {colorize('D', 'red', color)} {entry.get('path')}  ({_format_bytes(entry.get('size'))})")
    if not (added or modified or deleted):
        out.append("  (no file changes)")

    commands = plandiff.get("commands") or []
    out.append("")
    out.append(f"{colorize('commands', 'bold', color)}   {len(commands)}")
    for command in commands[:20]:
        argv = " ".join(str(part) for part in (command.get("argv") or []))
        exit_code = command.get("exit")
        tint = "green" if exit_code == 0 else "red"
        out.append(f"  {colorize(f'exit={exit_code}', tint, color)}  {argv}")
    if len(commands) > 20:
        out.append(f"  ... {len(commands) - 20} more")
    if not commands:
        out.append("  (none recorded — shims only see PATH lookups)")

    network = plandiff.get("network") or []
    out.append("")
    out.append(f"{colorize('network', 'bold', color)}   {len(network)}")
    for event in network[:20]:
        kind = event.get("kind", "?")
        decision = str(event.get("decision", ""))
        tint = "green" if decision in ("allow", "loopback") else ("red" if decision == "deny" else "yellow")
        target = event.get("url") or f"{event.get('host', '?')}:{event.get('port', '?')}"
        out.append(
            f"  {colorize(f'{kind:8s}', tint, color)} {decision:8s} {target}"
            + (f"  status={event['status']}" if event.get("status") else "")
        )
    if len(network) > 20:
        out.append(f"  ... {len(network) - 20} more")
    coverage = (plandiff.get("observations") or {}).get("coverage") or {}
    if not network:
        if coverage.get("network_verified", True):
            out.append("  (no egress observed)")
        else:
            out.append("  (no egress observed —— 但有未挂钩的运行时，不能据此认为没出网，见下方 coverage)")

    tools = plandiff.get("tools") or []
    out.append("")
    out.append(f"{colorize('tools', 'bold', color)}   {len(tools)}")
    for tool in tools[:20]:
        out.append(f"  {tool.get('tool', '?')}  {json.dumps(tool.get('args', {}), ensure_ascii=False)[:120]}")
    if not tools:
        out.append("  (no structured tool calls recorded)")

    if coverage:
        out.append("")
        out.append(colorize("coverage", "bold", color))
        for runtime in coverage.get("runtimes") or []:
            out.append(
                f"  {str(runtime.get('runtime')):16s} "
                f"{str(runtime.get('observed')):18s} commands={runtime.get('commands', 0)}"
            )
        if coverage.get("duplicates_collapsed"):
            out.append(f"  duplicates collapsed: {coverage['duplicates_collapsed']}")
        if not coverage.get("network_verified", True):
            out.append(colorize(f"  ! {coverage.get('note', '')}", "yellow", color))

    limits = (plandiff.get("observations") or {}).get("limits") or []
    if limits:
        out.append("")
        out.append(colorize("limits", "bold", color))
        for limit in limits:
            out.append(f"  - {limit}")
    return "\n".join(out) + "\n"


def render_check(
    plandiff: Dict[str, Any],
    verdict: Verdict,
    fmt: str = "markdown",
) -> str:
    """Dispatch to the requested output format."""
    if fmt == "markdown":
        return render_markdown(plandiff, verdict)
    if fmt == "json":
        return render_json(plandiff, verdict)
    if fmt == "sarif":
        return render_sarif(plandiff, verdict)
    if fmt == "junit":
        return render_junit(plandiff, verdict)
    raise ValueError(f"unknown format {fmt!r}, expected one of {FORMATS}")


def write_output(text: str, out: "Path | str | None") -> Optional[Path]:
    """Write *text* to *out* if given, else return ``None`` (caller prints)."""
    if out is None:
        return None
    target = Path(out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target
