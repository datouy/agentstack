"""一次 run 的目录、``session.json`` 与一致性校验。

``session.json`` 不是流水账，它要回答三个问题：

1. **这次的产物是哪一次的？** —— run id、git sha、命令、三个工具的版本；
2. **每个阶段到底做了什么、结论是什么？** —— stages 里每段都有 status + 关键计数；
3. **这些产物能不能互相信任？** —— consistency 里列出"两次执行""临时副本""脏工作区"
   这类会让产物对不上的事实，而不是假装它们天然一致。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import SESSION_SCHEMA, __version__
from .tools import LocatedTool, probe_version

#: 默认完整任务只执行一次 agent；单独回放或单独观测也是一次。
AGENT_INVOCATIONS = 1

_EXECUTION_NOTE = (
    "默认完整任务只启动一次 agent：replaykit 提供 cassette 与语言守卫，"
    "drygate 对同一份临时工作区记录文件、命令和通过离线代理尝试的网络目标。"
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:6]


def _git(args: Sequence[str], workspace: Path) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(workspace), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def git_info(workspace: Path) -> Dict[str, Any]:
    """工作区的 git 状态；不是 git 仓库就全为 None（不报错）。"""
    sha = _git(["rev-parse", "HEAD"], workspace)
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], workspace)
    status = _git(["status", "--porcelain"], workspace)
    return {
        "sha": sha,
        "short": sha[:7] if sha else None,
        "branch": branch,
        "dirty": bool(status) if status is not None else None,
    }


@dataclass
class Session:
    """一次 ``agentstack run`` 的全部记录。"""

    id: str
    directory: Path
    workspace: Path
    command: List[str]
    goal: str = ""
    created_at: str = field(default_factory=_utc_now)
    git: Dict[str, Any] = field(default_factory=dict)
    versions: Dict[str, Any] = field(default_factory=dict)
    stages: Dict[str, Any] = field(default_factory=dict)
    artifacts: Dict[str, str] = field(default_factory=dict)
    artifact_integrity: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    execution: Dict[str, Any] = field(default_factory=dict)
    verdict: Dict[str, Any] = field(default_factory=dict)
    #: 阶段解析出来的原始产物（plandiff / run.json），只用于一致性校验，不写进 session.json。
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    # -- 构造 ------------------------------------------------------------- #
    @classmethod
    def create(
        cls,
        out_root: Path,
        workspace: Path,
        command: Sequence[str],
        goal: str = "",
    ) -> "Session":
        session_id = _new_id()
        directory = Path(out_root).expanduser().resolve() / "runs" / session_id
        directory.mkdir(parents=True, exist_ok=True)
        return cls(
            id=session_id,
            directory=directory,
            workspace=Path(workspace).expanduser().resolve(),
            command=[str(item) for item in command],
            goal=goal,
            git=git_info(workspace),
            execution={
                "mode": "separate-runs",
                "agent_invocations": 0,
                "note": _EXECUTION_NOTE,
            },
        )

    # -- 产物与阶段 -------------------------------------------------------- #
    def path(self, name: str) -> Path:
        """session 目录下的一个文件路径（父目录自动建好）。"""
        target = self.directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def artifact(self, key: str, path: Path) -> Path:
        """登记产物路径、大小、哈希和可识别 schema。"""
        path = Path(path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"产物不存在，不能登记: {path}")
        try:
            relative = path.relative_to(self.directory.resolve())
            self.artifacts[key] = relative.as_posix()
        except ValueError:  # 产物在 session 目录之外（例如用户自己的 cassette）
            self.artifacts[key] = str(path)
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        record: Dict[str, Any] = {
            "path": self.artifacts[key],
            "sha256": digest.hexdigest(),
            "size": path.stat().st_size,
        }
        if path.suffix.lower() == ".json":
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("schema"), str):
                record["schema"] = payload["schema"]
        self.artifact_integrity[key] = record
        return path

    def record(self, stage: str, **payload: Any) -> Dict[str, Any]:
        self.stages[stage] = payload
        return payload

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)

    def collect_versions(self, tools: Mapping[str, LocatedTool]) -> None:
        self.versions = {
            "agentstack": __version__,
            **{key: probe_version(tool) for key, tool in tools.items()},
        }

    # -- 序列化 ------------------------------------------------------------ #
    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": SESSION_SCHEMA,
            "id": self.id,
            "created_at": self.created_at,
            "goal": self.goal,
            "command": list(self.command),
            "workspace": str(self.workspace),
            "git": dict(self.git),
            "versions": dict(self.versions),
            "execution": dict(self.execution),
            "stages": dict(self.stages),
            "artifacts": dict(self.artifacts),
            "artifact_integrity": {
                key: dict(value) for key, value in self.artifact_integrity.items()
            },
            "consistency": {"warnings": list(self.warnings)},
            "verdict": dict(self.verdict),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any], directory: Optional[Path] = None) -> "Session":
        schema = payload.get("schema")
        if schema != SESSION_SCHEMA:
            raise ValueError(f"不认识的 session schema: {schema!r}（期望 {SESSION_SCHEMA}）")
        where = Path(directory) if directory else Path(".").resolve()
        session = cls(
            id=str(payload.get("id", "")),
            directory=where,
            workspace=Path(str(payload.get("workspace", where))),
            command=[str(item) for item in payload.get("command") or []],
            goal=str(payload.get("goal") or ""),
            created_at=str(payload.get("created_at") or ""),
            git=dict(payload.get("git") or {}),
            versions=dict(payload.get("versions") or {}),
            stages=dict(payload.get("stages") or {}),
            artifacts=dict(payload.get("artifacts") or {}),
            artifact_integrity={
                str(key): dict(value)
                for key, value in (payload.get("artifact_integrity") or {}).items()
                if isinstance(value, Mapping)
            },
            warnings=list((payload.get("consistency") or {}).get("warnings") or []),
            execution=dict(payload.get("execution") or {}),
            verdict=dict(payload.get("verdict") or {}),
        )
        return session

    def write(self) -> Path:
        target = self.path("session.json")
        data = json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"
        descriptor, temporary = tempfile.mkstemp(
            prefix=".session.", suffix=".tmp", dir=target.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
        return target

    @classmethod
    def load(cls, rundir: Path) -> "Session":
        directory = Path(rundir).resolve()
        target = directory / "session.json"
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except OSError as exc:
            raise FileNotFoundError(f"读不到 {target}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ValueError(f"{target} 不是合法 JSON: {exc}") from exc
        return cls.from_dict(payload, directory)

    def verify_artifacts(self) -> Dict[str, Any]:
        """Verify every registered artifact against the seal written in session.json."""
        if not self.artifact_integrity:
            return {
                "status": "unverifiable",
                "checked": 0,
                "missing": [],
                "mismatched": [],
                "unrecorded": sorted(self.artifacts),
                "reason": "旧 session 没有 artifact_integrity；不能证明产物未被修改",
            }
        missing: List[str] = []
        mismatched: List[Dict[str, Any]] = []
        checked = 0
        for key, record in sorted(self.artifact_integrity.items()):
            registered = str(record.get("path") or "")
            candidate = Path(registered)
            if not candidate.is_absolute():
                candidate = self.directory / candidate
            if self.artifacts.get(key) != registered:
                mismatched.append({"key": key, "reason": "路径与 artifacts 登记不一致"})
                continue
            if not candidate.is_file():
                missing.append(key)
                continue
            checked += 1
            digest = hashlib.sha256()
            with candidate.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            actual_size = candidate.stat().st_size
            if actual_size != record.get("size"):
                mismatched.append(
                    {"key": key, "reason": "size", "expected": record.get("size"), "actual": actual_size}
                )
                continue
            if digest.hexdigest() != record.get("sha256"):
                mismatched.append({"key": key, "reason": "sha256"})
                continue
            expected_schema = record.get("schema")
            if expected_schema:
                try:
                    payload = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    payload = None
                actual_schema = payload.get("schema") if isinstance(payload, dict) else None
                if actual_schema != expected_schema:
                    mismatched.append(
                        {"key": key, "reason": "schema", "expected": expected_schema, "actual": actual_schema}
                    )
        unrecorded = sorted(set(self.artifacts) - set(self.artifact_integrity))
        status = "fail" if missing or mismatched else ("partial" if unrecorded else "pass")
        return {
            "status": status,
            "checked": checked,
            "missing": missing,
            "mismatched": mismatched,
            "unrecorded": unrecorded,
        }

    # -- 一致性 ------------------------------------------------------------ #
    def check_consistency(self, *, cassette: Optional[Path] = None,
                          plandiff: Optional[Mapping[str, Any]] = None,
                          replay_run: Optional[Mapping[str, Any]] = None) -> List[str]:
        """把"产物之间对不上的事实"记下来 —— 这些不是错误，是读报告时必须知道的背景。"""
        warnings: List[str] = []

        git = self.git or {}
        if git.get("sha") and git.get("dirty"):
            warnings.append("工作区有未提交改动：cassette / plandiff 对应的代码状态无法只靠 git sha 复现。")
        if not git.get("sha"):
            warnings.append("工作区不是 git 仓库（或还没有提交）：无法把这次 run 固定到某个 commit。")

        if plandiff:
            run_meta = plandiff.get("run") or {}
            mode = run_meta.get("workdir_mode")
            if mode == "copy":
                warnings.append(
                    "观测阶段在临时副本里执行（workdir_mode=copy）：plandiff 里的 workdir 与工作区"
                    "不是同一个目录，文件路径要按相对路径读。"
                )
            coverage = (plandiff.get("observations") or {}).get("coverage") or {}
            if coverage and coverage.get("network_verified") is False:
                unobserved = ", ".join(coverage.get("unobserved_runtimes") or []) or "未知"
                warnings.append(
                    f"观测阶段存在未挂钩的运行时（{unobserved}）：network 为空不等于没有出网。"
                )
        if replay_run:
            server = replay_run.get("server") or {}
            unmatched = int(server.get("unmatched") or (self.stages.get("replay") or {}).get("unmatched") or 0)
            if unmatched:
                warnings.append(
                    f"回放有 {unmatched} 个未命中请求：说明 agent 的行为已经偏离 cassette。"
                )
            if (self.stages.get("replay") or {}).get("isolate"):
                warnings.append("回放在隔离副本里执行（--isolate）：产物里的 cwd 是临时目录。")

        if cassette is not None and not Path(cassette).exists():
            warnings.append(f"cassette 不存在：{cassette}")

        replay_ran = (self.stages.get("replay") or {}).get("status") not in (None, "skipped")
        observe_ran = (self.stages.get("observe") or {}).get("status") not in (None, "skipped")
        mode = (self.execution or {}).get("mode")
        if replay_ran and observe_ran:
            if mode != "single-run":
                warnings.append(
                    "本次任务执行了两次 agent（回放断网 / 观测有网）：两次的 stdout、临时目录、时钟"
                    "都不同，只应比较「行为结构」，不要逐字节比对。"
                )
        elif observe_ran:
            warnings.append(
                "只执行了观测（没有回放）：这次有「副作用清单」，但没有「能不能复现」的证据。"
                "想录一份可回放的现场：agentstack capture -- python <你的 agent 命令>。"
            )
        elif replay_ran:
            warnings.append(
                "只执行了回放（跳过了观测）：这次能判断行为是否漂移，但没有文件/网络/命令的副作用清单。"
            )
        for item in warnings:
            self.warn(item)
        return list(self.warnings)

    def finish(self, *, status: str, exit_code: int, violations: Optional[Mapping[str, Any]] = None) -> None:
        self.verdict = {
            "status": status,
            "exit_code": int(exit_code),
            "violations": dict(violations or {}),
        }
        self.execution = {**self.execution, "agent_invocations": self._count_invocations()}

    def _count_invocations(self) -> int:
        if (self.execution or {}).get("mode") == "single-run":
            replay = self.stages.get("replay") or {}
            observe = self.stages.get("observe") or {}
            if replay.get("status") not in (None, "skipped") or observe.get("status") not in (None, "skipped"):
                return 1
            return 0
        count = 0
        for key in ("replay", "observe"):
            stage = self.stages.get(key) or {}
            if stage.get("status") not in (None, "skipped"):
                count += 1
        return count


def find_runs(out_root: Path) -> List[Path]:
    """按时间倒序列出 ``<out>/runs/<id>``。"""
    runs = Path(out_root).expanduser() / "runs"
    if not runs.is_dir():
        return []
    candidates = [p for p in runs.iterdir() if (p / "session.json").is_file()]

    def order(path: Path) -> tuple[int, str]:
        try:
            modified = path.stat().st_mtime_ns
        except OSError:
            modified = 0
        # Run ids have second precision; directory mtime distinguishes multiple
        # runs created inside one second.
        return modified, path.name

    return sorted(candidates, key=order, reverse=True)


def resolve_run(reference: str, out_root: Path) -> Path:
    """接受 run id、目录名或路径。"""
    candidate = Path(reference).expanduser()
    if (candidate / "session.json").is_file():
        return candidate.resolve()
    direct = Path(out_root).expanduser() / "runs" / reference
    if (direct / "session.json").is_file():
        return direct.resolve()
    matches = [p for p in find_runs(out_root) if p.name.startswith(reference)]
    if len(matches) == 1:
        return matches[0].resolve()
    if not matches:
        raise FileNotFoundError(f"找不到 run: {reference}（在 {out_root / 'runs'} 下）")
    raise ValueError(f"run 前缀 {reference!r} 有歧义，匹配到 {len(matches)} 个")
