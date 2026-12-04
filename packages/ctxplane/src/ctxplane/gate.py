"""The CI gate: lint errors + budget overrun + per-agent transcript overrun.

``ctx gate`` is the one command a CI workflow needs.  It produces

* ``markdown`` - a PR comment (tables, repro commands, collapsed details)
* ``sarif``    - SARIF 2.1.0 for GitHub code scanning
* ``junit``    - JUnit XML for any CI test reporter
* ``json``     - everything, for your own tooling

Exit codes: ``0`` pass, ``1`` violation, ``2`` usage error.  No accounts, no
backend, no network.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import __version__
from .budget import BUDGET_NAME, Budget, load_budget
from .lint import Finding, LintReport, build_sarif, run_lint
from .manifest import MANIFEST_NAME
from .trace import Transcript, check_limits, parse_transcript
from .util import percent, truncate

FORMATS = ("markdown", "sarif", "junit", "json")


@dataclass
class GateCheck:
    """One gate check row."""

    name: str
    status: str  # pass | warn | fail
    summary: str
    details: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "summary": self.summary,
            "details": list(self.details),
        }


@dataclass
class GateResult:
    """Aggregated gate outcome."""

    checks: List[GateCheck] = field(default_factory=list)
    lint: Optional[LintReport] = None
    transcript: Optional[Transcript] = None
    transcript_limits: List[Dict[str, Any]] = field(default_factory=list)
    budget_usage: Dict[str, Any] = field(default_factory=dict)
    stats: Dict[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return any(check.status == "fail" for check in self.checks)

    @property
    def warned(self) -> bool:
        return any(check.status == "warn" for check in self.checks)

    @property
    def status(self) -> str:
        if self.failed:
            return "fail"
        if self.warned:
            return "warn"
        return "pass"

    def exit_code(self, strict: bool = False) -> int:
        if self.failed:
            return 1
        if strict and self.warned:
            return 1
        return 0

    def as_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "schema": "ctxplane/gate/v1",
            "tool": {"name": "ctxplane", "version": __version__},
            "status": self.status,
            "checks": [check.as_dict() for check in self.checks],
            "budget": self.budget_usage,
            "transcript_limits": self.transcript_limits,
            "stats": self.stats,
        }
        if self.lint is not None:
            payload["lint"] = {
                "counts": self.lint.counts(),
                "by_code": self.lint.by_code(),
                "findings": [item.as_dict() for item in self.lint.sorted_findings()],
            }
        if self.transcript is not None:
            payload["transcript"] = self.transcript.as_dict()
        return payload


def _status_from_severities(findings: Sequence[Finding], strict: bool = False) -> str:
    if any(item.severity == "error" for item in findings):
        return "fail"
    if any(item.severity == "warning" for item in findings):
        return "warn" if not strict else "fail"
    return "pass"


def run_gate(
    root: Path,
    budget_path: Optional[Path] = None,
    manifest_path: Optional[Path] = None,
    transcript_path: Optional[Path] = None,
    per_agent_limit: Optional[int] = None,
    strict: bool = False,
) -> GateResult:
    """Run every gate check and return a :class:`GateResult`."""
    root = Path(root)
    budget_path = Path(budget_path) if budget_path else root / BUDGET_NAME
    manifest_path = Path(manifest_path) if manifest_path else root / MANIFEST_NAME
    budget: Budget = load_budget(budget_path)
    report = run_lint(root, budget_path=budget_path, manifest_path=manifest_path)
    result = GateResult(lint=report)
    result.stats = {
        "entries": report.stats.get("entries", 0),
        "total_tokens_est": report.stats.get("total_tokens_est", 0),
        "max_context_tokens": report.stats.get("max_context_tokens", 0),
        "usage_pct": report.stats.get("usage_pct", 0.0),
        "budget_source": str(budget_path),
    }

    # 1) lint ------------------------------------------------------------- #
    lint_status = _status_from_severities(report.findings, strict=strict)
    counts = report.counts()
    result.checks.append(
        GateCheck(
            name="lint",
            status=lint_status,
            summary=(
                f"{counts['error']} error(s), {counts['warning']} warning(s), "
                f"{counts['info']} info across {report.stats.get('entries', 0)} source(s)"
            ),
            details=[
                f"{item.path}:{item.line} {item.severity.upper()} {item.code}: "
                f"{truncate(item.message, 160)}"
                for item in report.sorted_findings()
                if item.severity in ("error", "warning")
            ],
        )
    )

    # 2) budget ----------------------------------------------------------- #
    total = int(report.stats.get("total_tokens_est", 0) or 0)
    limit = int(budget.max_context_tokens or 0)
    usage_pct = percent(total, limit) if limit else 0.0
    result.budget_usage = {
        "total_tokens_est": total,
        "max_context_tokens": limit,
        "per_file_tokens": budget.per_file_tokens,
        "usage_pct": usage_pct,
        "warn_pct": budget.warn_at_pct,
        "on_exceed": budget.on_exceed,
    }
    if limit and total > limit:
        budget_status = "fail"
        budget_summary = f"{total} tokens~ > max_context_tokens {limit} ({usage_pct}%)"
    elif limit and usage_pct >= budget.warn_at_pct:
        budget_status = "warn" if not strict else "fail"
        budget_summary = f"{total} tokens~ at {usage_pct}% of {limit} (warn_at_pct={budget.warn_at_pct})"
    else:
        budget_status = "pass"
        budget_summary = f"{total} tokens~ of {limit} budget ({usage_pct}%)"
    result.checks.append(
        GateCheck(
            name="budget",
            status=budget_status,
            summary=budget_summary,
            details=[
                f"{item.path}:{item.line} {item.message}"
                for item in sorted(
                    (f for f in report.findings if f.code == "BUDGET_EXCEEDED"),
                    key=lambda f: f.path,
                )
            ],
        )
    )

    # 3) transcript ------------------------------------------------------- #
    if transcript_path:
        transcript_path = Path(transcript_path)
        transcript = parse_transcript(transcript_path)
        result.transcript = transcript
        limits = check_limits(transcript, budget, per_agent_limit=per_agent_limit)
        result.transcript_limits = limits
        fatal = [item for item in limits if item["severity"] == "error"]
        warned = [item for item in limits if item["severity"] == "warning"]
        if fatal:
            trace_status = "fail"
        elif warned:
            trace_status = "warn" if not strict else "fail"
        else:
            trace_status = "pass"
        result.checks.append(
            GateCheck(
                name="trace",
                status=trace_status,
                summary=(
                    f"{len(transcript.agents)} agent(s), {transcript.total_tokens} tokens, "
                    f"{transcript.total_steps} step(s), {len(fatal)} over limit"
                ),
                details=[
                    f"{item['agent']}: {item['total_tokens']} / {item['limit']} "
                    f"({item['usage_pct']}%)"
                    for item in limits
                ],
            )
        )
    else:
        result.checks.append(
            GateCheck(
                name="trace",
                status="pass",
                summary="skipped (no --transcript given)",
                details=[],
            )
        )
    return result


# --------------------------------------------------------------------------- #
# renderers
# --------------------------------------------------------------------------- #
_ICON = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}


def render_markdown(result: GateResult, root: Path, strict: bool = False) -> str:
    """Render a PR-comment style markdown report."""
    root = Path(root)
    counts = result.lint.counts() if result.lint else {"error": 0, "warning": 0, "info": 0}
    head = (
        f"## ctxplane gate - **{result.status.upper()}**\n\n"
        f"`{counts['error']} error(s)` | `{counts['warning']} warning(s)` | "
        f"`{counts['info']} info` | context plane "
        f"`~{result.budget_usage.get('total_tokens_est', 0)} / "
        f"{result.budget_usage.get('max_context_tokens', 0)} tokens` "
        f"({result.budget_usage.get('usage_pct', 0)}%)\n"
    )
    lines: List[str] = [head]
    lines.append("| check | status | detail |")
    lines.append("|---|---|---|")
    for check in result.checks:
        lines.append(
            f"| {check.name} | {_ICON[check.status]} | {truncate(check.summary, 120)} |"
        )
    lines.append("")

    for check in result.checks:
        if not check.details:
            continue
        lines.append(
            f"<details><summary>{_ICON[check.status]} {check.name} - "
            f"{len(check.details)} item(s)</summary>\n"
        )
        lines.append("```")
        for detail in check.details[:200]:
            lines.append(detail)
        if len(check.details) > 200:
            lines.append(f"... {len(check.details) - 200} more, see ctxplane lint --format json")
        lines.append("```")
        lines.append("</details>\n")

    if result.lint and result.lint.by_code():
        codes = " | ".join(f"`{code}`x{count}" for code, count in result.lint.by_code().items())
        lines.append(f"findings by code: {codes}\n")

    rel = root.name or str(root)
    lines.append("### reproduce locally\n")
    lines.append("```bash")
    lines.append(f"cd {rel} && ctx build && ctx lint --strict")
    if result.transcript is not None:
        lines.append(f"ctx gate --transcript {result.transcript.path} --strict")
    lines.append("```")
    return "\n".join(lines)


def render_sarif(result: GateResult) -> Dict[str, Any]:
    """SARIF 2.1.0 including synthetic budget/trace findings."""
    findings: List[Finding] = list(result.lint.sorted_findings()) if result.lint else []
    for check in result.checks:
        if check.name == "lint":
            continue
        if check.status == "fail":
            findings.append(
                Finding(
                    code="BUDGET_EXCEEDED" if check.name == "budget" else "TOKEN_OVER_BUDGET",
                    severity="error",
                    path=MANIFEST_NAME if check.name == "budget" else (result.transcript.path if result.transcript else "transcript"),
                    line=1,
                    message=check.summary,
                    evidence=check.summary,
                    suggestion="See `ctx gate --format markdown` for details.",
                )
            )
    return build_sarif(findings, tool_version=__version__)


def render_junit(result: GateResult) -> str:
    """JUnit XML with one testcase per check."""
    suite = ET.Element("testsuite")
    suite.set("name", "ctxplane.gate")
    suite.set("tests", str(len(result.checks)))
    suite.set("failures", str(sum(1 for check in result.checks if check.status == "fail")))
    suite.set("errors", "0")
    suite.set("skipped", "0")
    suite.set("time", "0")
    properties = ET.SubElement(suite, "properties")
    for key, value in (
        ("tool", "ctxplane"),
        ("version", __version__),
        ("status", result.status),
        ("tokens_est", str(result.budget_usage.get("total_tokens_est", 0))),
        ("budget", str(result.budget_usage.get("max_context_tokens", 0))),
    ):
        prop = ET.SubElement(properties, "property")
        prop.set("name", key)
        prop.set("value", value)

    for check in result.checks:
        case = ET.SubElement(suite, "testcase")
        case.set("classname", "ctxplane.gate")
        case.set("name", check.name)
        case.set("time", "0")
        if check.status == "fail":
            failure = ET.SubElement(case, "failure")
            failure.set("message", check.summary)
            failure.set("type", "ctxplane.gate")
            failure.text = "\n".join(check.details) or check.summary
        elif check.status == "warn":
            system_out = ET.SubElement(case, "system-out")
            system_out.text = "WARN " + check.summary
            if check.details:
                system_out.text += "\n" + "\n".join(check.details)
        else:
            system_out = ET.SubElement(case, "system-out")
            system_out.text = "PASS " + check.summary

    rough = ET.tostring(suite, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + rough + "\n"


def render_gate(result: GateResult, fmt: str, root: Path, strict: bool = False) -> str:
    """Render the gate result in ``fmt`` (``markdown|sarif|junit|json``)."""
    if fmt == "markdown":
        return render_markdown(result, root, strict=strict)
    if fmt == "sarif":
        return json.dumps(render_sarif(result), indent=2, ensure_ascii=False)
    if fmt == "junit":
        return render_junit(result)
    if fmt == "json":
        return json.dumps(result.as_dict(), indent=2, ensure_ascii=False)
    raise ValueError(f"unsupported gate format: {fmt!r} (choose from {', '.join(FORMATS)})")
