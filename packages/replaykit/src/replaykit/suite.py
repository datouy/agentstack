"""suite —— 一次跑一整目录的 cassette。

真实 CI 里没人只校验一条 trace。一个 PR 会攒下几十条历史失败用例，`gate` 必须
能一次跑完、一次出报告、一个退出码。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence
from xml.sax.saxutils import escape as xml_escape

from . import __version__
from .cassette import Cassette, CassetteError, load_cassette
from .gate import Check, GateResult, evaluate, load_assertions
from .runner import RunResult, run_agent


def discover(root: str | Path) -> list[Path]:
    """按文件名排序找 cassette：`*.cassette.json` 与目录下的 `*.json`。"""
    root = Path(root)
    if root.is_file():
        return [root]
    primary = sorted(root.rglob("*.cassette.json"))
    if primary:
        return primary
    return sorted(root.rglob("*.json"))


@dataclass
class SuiteEntry:
    name: str
    cassette_path: Path
    gate: GateResult
    run: RunResult

    @property
    def passed(self) -> bool:
        return self.gate.passed

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "cassette": str(self.cassette_path),
            "passed": self.passed,
            "exit_code": self.gate.exit_code,
            "checks": [c.to_dict() for c in self.gate.checks],
        }


@dataclass
class SuiteResult:
    entries: list[SuiteEntry] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)  # 加载/运行阶段的硬错误

    @property
    def passed(self) -> bool:
        return not self.failures and all(e.passed for e in self.entries)

    @property
    def exit_code(self) -> int:
        return 0 if self.passed else 1

    @property
    def failed_entries(self) -> list[SuiteEntry]:
        return [e for e in self.entries if not e.passed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "exit_code": self.exit_code,
            "total": len(self.entries),
            "failed": len(self.failed_entries),
            "entries": [e.to_dict() for e in self.entries],
            "errors": list(self.failures),
        }

    # -- 渲染 --------------------------------------------------------------- #
    def render_text(self) -> str:
        rows = [
            f"[suite] {len(self.entries)} cassettes · "
            f"{len(self.entries) - len(self.failed_entries)} passed · "
            f"{len(self.failed_entries)} failed"
        ]
        for entry in self.entries:
            mark = "ok  " if entry.passed else "FAIL"
            first = next((c for c in entry.gate.failed), None)
            detail = f" — {first.code}: {first.message[:90]}" if first else ""
            rows.append(f"  [{mark}] {entry.name:<36}{detail}")
        for problem in self.failures:
            rows.append(f"  [ERR ] {problem}")
        return "\n".join(rows)

    def render_markdown(self, title: str = "replaykit suite") -> str:
        badge = "✅ 全部通过" if self.passed else "❌ 有失败用例"
        lines = [
            f"### {badge} · {title}",
            "",
            f"{len(self.entries)} 条 cassette · "
            f"{len(self.entries) - len(self.failed_entries)} 通过 · "
            f"{len(self.failed_entries)} 失败",
            "",
            "| cassette | 结果 | 首个失败断言 | 详情 |",
            "|---|---|---|---|",
        ]
        for entry in self.entries:
            first = next((c for c in entry.gate.failed), None)
            mark = "✅" if entry.passed else "❌"
            code = f"`{first.code}`" if first else "—"
            message = (first.message[:120] if first else "").replace("|", "\\|")
            lines.append(f"| `{entry.name}` | {mark} | {code} | {message} |")
        for problem in self.failures:
            lines.append(f"| — | 💥 | `LOAD_ERROR` | {problem[:120]} |")
        return "\n".join(lines)

    def render_junit(self) -> str:
        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            f'<testsuites name="replaykit" tests="{len(self.entries)}" '
            f'failures="{len(self.failed_entries)}">',
        ]
        for entry in self.entries:
            lines.append(
                f'  <testsuite name="{xml_escape(entry.name)}" tests="1" '
                f'failures="{0 if entry.passed else 1}">'
            )
            lines.append(
                f'    <testcase classname="replaykit" name="{xml_escape(entry.name)}" time="0">'
            )
            if not entry.passed:
                message = "; ".join(c.message for c in entry.gate.failed)[:400]
                lines.append(f'      <failure message="{xml_escape(message)}"/>')
            lines.append("    </testcase>")
            lines.append("  </testsuite>")
        lines.append("</testsuites>")
        return "\n".join(lines)

    def render_sarif(self) -> str:
        rules: dict[str, dict[str, Any]] = {}
        results: list[dict[str, Any]] = []
        for entry in self.entries:
            for check in entry.gate.failed:
                rules.setdefault(check.code, {
                    "id": check.code,
                    "name": check.code,
                    "shortDescription": {"text": check.code.replace("_", " ").title()},
                })
                results.append({
                    "ruleId": check.code,
                    "level": "error" if check.severity == "error" else "warning",
                    "message": {"text": f"[{entry.name}] {check.message}"},
                    "locations": [{"physicalLocation": {
                        "artifactLocation": {"uri": entry.name},
                        "region": {"startLine": 1},
                    }}],
                })
        payload = {
            "version": "2.1.0",
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "runs": [{
                "tool": {"driver": {"name": "replaykit", "version": __version__,
                                    "rules": list(rules.values())}},
                "results": results,
            }],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def render(self, fmt: str = "text") -> str:
        fmt = (fmt or "text").lower()
        if fmt == "text":
            return self.render_text()
        if fmt in {"markdown", "md", "pr"}:
            return self.render_markdown()
        if fmt == "junit":
            return self.render_junit()
        if fmt == "sarif":
            return self.render_sarif()
        if fmt == "json":
            return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)
        raise ValueError(f"未知输出格式 {fmt!r}，可用: text|markdown|junit|sarif|json")


def run_suite(
    cassette_paths: Iterable[str | Path],
    command: Sequence[str],
    *,
    assertions: str | Path | None = None,
    cwd: str | Path | None = None,
    strict: bool = True,
    timeout: float = 900.0,
    baseline_dir: str | Path | None = None,
    isolate: bool = False,
    work_root: str | Path | None = None,
) -> SuiteResult:
    """逐条回放 + 判定。一条崩了不影响后面的用例（失败收集而非短路）。

    `isolate=True` 时每条 cassette 各拿一份工作区副本，agent 的写操作不会互相污染，
    也不会改到你正在开发的仓库。
    """
    paths = [Path(p) for p in cassette_paths]
    base_assertions = load_assertions(assertions)
    root = Path(work_root) if work_root else Path.cwd() / ".replaykit" / "suite"
    result = SuiteResult()
    for path in paths:
        name = path.name
        try:
            cassette = load_cassette(path)
        except (CassetteError, FileNotFoundError) as exc:
            result.failures.append(f"{name}: {exc}")
            continue
        case_assertions = dict(base_assertions)
        if baseline_dir:
            candidate = Path(baseline_dir) / f"{path.stem.replace('.cassette', '')}.egress.jsonl"
            if candidate.exists():
                case_assertions["baseline"] = str(candidate)
        try:
            run = run_agent(
                cassette, command, cwd=cwd, strict=strict, timeout=timeout,
                isolate=isolate, run_dir=root / path.stem,
            )
        except Exception as exc:  # noqa: BLE001 - 单个用例失败不该中断整个 suite
            result.failures.append(f"{name}: 运行失败 {exc}")
            continue
        gate = evaluate(run, cassette, case_assertions,
                        repro=f"replaykit run --cassette {path} -- {' '.join(command)}")
        result.entries.append(SuiteEntry(name=name, cassette_path=path, gate=gate, run=run))
    return result
