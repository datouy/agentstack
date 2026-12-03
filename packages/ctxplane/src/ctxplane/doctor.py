"""``ctx doctor`` - environment and context-plane self check."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .budget import BUDGET_NAME, BudgetError, load_budget
from .manifest import MANIFEST_NAME, build_manifest, detect_drift, load_manifest
from .util import percent

MIN_PYTHON = (3, 10)


@dataclass
class Check:
    """One doctor row."""

    name: str
    status: str  # ok | warn | fail
    detail: str

    def as_dict(self) -> Dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


_ICON = {"ok": "[ok]  ", "warn": "[warn]", "fail": "[fail]"}


@dataclass
class DoctorReport:
    """Doctor result."""

    checks: List[Check] = field(default_factory=list)
    root: str = "."

    def add(self, name: str, status: str, detail: str) -> None:
        self.checks.append(Check(name=name, status=status, detail=detail))

    @property
    def failed(self) -> bool:
        return any(check.status == "fail" for check in self.checks)

    def exit_code(self) -> int:
        return 1 if self.failed else 0

    def to_text(self) -> str:
        lines = [f"ctxplane doctor - {self.root}", ""]
        for check in self.checks:
            lines.append(f"{_ICON.get(check.status, '[?]   ')} {check.name:22s} {check.detail}")
        failures = sum(1 for check in self.checks if check.status == "fail")
        warnings = sum(1 for check in self.checks if check.status == "warn")
        lines.append("")
        lines.append(f"result: {failures} failure(s), {warnings} warning(s)")
        return "\n".join(lines)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "schema": "ctxplane/doctor/v1",
            "root": self.root,
            "checks": [check.as_dict() for check in self.checks],
        }


def git_version(timeout: float = 5.0) -> Optional[str]:
    """Return the git version string, or ``None`` when git is unusable."""
    if shutil.which("git") is None:
        return None
    try:
        completed = subprocess.run(
            ["git", "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or "git"


def run_doctor(root: Path, budget_path: Optional[Path] = None) -> DoctorReport:
    """Run every environment check and return a :class:`DoctorReport`."""
    root = Path(root)
    report = DoctorReport(root=str(root))

    version = sys.version_info
    if version >= MIN_PYTHON:
        report.add("python", "ok", f"{platform.python_version()} ({sys.executable})")
    else:
        report.add(
            "python",
            "fail",
            f"{platform.python_version()} < required {'.'.join(map(str, MIN_PYTHON))}",
        )
    report.add("platform", "ok", f"{platform.system()} {platform.release()} ({os.name})")

    if not root.exists():
        report.add("root", "fail", f"{root} does not exist")
        return report
    if not root.is_dir():
        report.add("root", "fail", f"{root} is not a directory")
        return report
    report.add("root", "ok", str(root))

    try:
        manifest = build_manifest(root)
    except OSError as exc:
        report.add("sources", "fail", f"cannot scan sources: {exc}")
        manifest = None
    if manifest is not None:
        by_kind: Dict[str, int] = {}
        for entry in manifest.entries:
            by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
        if manifest.entries:
            report.add(
                "context sources",
                "ok",
                f"{len(manifest.entries)} file(s): "
                + ", ".join(f"{kind}={count}" for kind, count in sorted(by_kind.items())),
            )
        else:
            report.add(
                "context sources",
                "warn",
                "no AGENTS.md / CLAUDE.md / skills / ADR found - nothing to control",
            )
    else:
        by_kind = {}

    version_line = git_version()
    if version_line:
        report.add("git", "ok", version_line)
    else:
        report.add("git", "warn", "git not available - changed_files in handoff will be empty")

    manifest_path = root / MANIFEST_NAME
    if not manifest_path.exists():
        report.add("manifest", "warn", f"{MANIFEST_NAME} missing - run `ctx build`")
    else:
        loaded = load_manifest(manifest_path)
        drift = detect_drift(root, manifest_path)
        if loaded is None:
            report.add("manifest", "fail", f"{MANIFEST_NAME} is not readable JSON")
        elif drift.empty:
            report.add(
                "manifest",
                "ok",
                f"in sync: {len(loaded.entries)} entries, generated {loaded.generated_at}",
            )
        else:
            report.add("manifest", "warn", f"drift: {drift.summary()} - run `ctx build`")

    try:
        budget = load_budget(Path(budget_path) if budget_path else root / BUDGET_NAME)
    except BudgetError as exc:
        report.add("budget", "fail", str(exc))
        budget = None
    if budget is not None:
        exists = Path(budget.source).exists() if budget.source != "<defaults>" else False
        total = sum(entry.tokens_est for entry in manifest.entries) if manifest else 0
        pct = percent(total, budget.max_context_tokens)
        status = "ok" if exists else "warn"
        detail = (
            f"{budget.source}: {total} / {budget.max_context_tokens} tokens~ ({pct}%), "
            f"per_agent_limit={budget.per_agent_limit}"
        )
        if exists and pct >= budget.warn_at_pct:
            status = "warn"
        report.add("budget", status, detail)
        for warning in budget.warnings:
            report.add("budget.note", "warn", warning)
    return report
