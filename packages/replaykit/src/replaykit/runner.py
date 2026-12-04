"""runner —— 把 cassette、离线服务器、进程守卫和你的 agent 命令拼起来。

一条命令就能做到「断网、零花费、可重复」地跑一次真实 agent 代码::

    replaykit run --cassette prod-fail.json -- python agent.py --task upload

实现的顺序很关键：会话开始 → 启动离线服务器（只认 cassette）→ 注入 egress
守卫与确定性旋钮 → 起子进程 → 收工后把三条日志（egress / netlog / stderr）
落到一个可提交的 run 目录。``unmatched > 0`` 视为回放失败，因为那意味着
「agent 发出了 cassette 里没有的请求」——通常是 prompt 或工具 schema 变了。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cassette import Cassette
from .sandbox import GuardConfig, Sandbox
from .schema import E_SESSION_END, E_SESSION_START, RUN_SCHEMA, parse_jsonl, write_jsonl
from .server import OfflineModelServer

SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv",
    "dist", "build", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    "target", ".next", ".turbo",
    # 编排层的 run 目录（agentstack）与 replaykit 自己的产物目录：复制进隔离工作区
    # 只会得到「副本里套副本」，而且会让事件流里充满自己写出来的文件。
    ".agentstack", ".replaykit", ".drygate",
}

# `-- python agent.py` 里那个 python 到底是谁，不该由 PATH 决定。
_PYTHON_NAMES = {"python", "python3", "py", "python.exe", "python3.exe", "py.exe"}


def normalize_command(argv: Sequence[str]) -> list[str]:
    """把裸写的 `python` / `python3` / `py` 换成本次运行的同一个解释器。

    否则 `replaykit run -- python agent.py` 会走 PATH 解析：在未激活的 venv、
    ``pipx run --spec agent-replaykit``、``uvx``、或 CI 里用绝对路径调用 CLI 时，
    子进程会落到另一个解释器上，agent 里 ``import replaykit`` 直接
    ``ModuleNotFoundError``（第一次照着 README 试就会撞上）。

    只替换**不带目录**的裸名字：用户显式写了 ``/opt/py/bin/python`` 就照他说的跑。
    """
    args = list(argv)
    if not args:
        return args
    first = str(args[0])
    if os.path.dirname(first):
        return args
    if os.path.basename(first).lower() in _PYTHON_NAMES:
        args[0] = sys.executable or first
    return args


@dataclass
class RunResult:
    exit_code: int
    duration_ms: float
    egress: list[dict[str, Any]]
    netlog: list[dict[str, Any]]
    unmatched: list[dict[str, Any]]
    served: int
    matched: int
    blocked: list[dict[str, Any]]
    stdout: str
    stderr: str
    run_dir: Path
    egress_path: Path
    run_json: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.unmatched

    @property
    def tool_calls(self) -> list[str]:
        return [str(e.get("name")) for e in self.egress if e.get("event") == "tool.call"]


def _reflink_or_copy(source: str, target: str) -> str:
    """Use a same-filesystem clone when available, then fall back to copy2.

    Linux FICLONE is cheap and keeps writes isolated.  Other filesystems and
    platforms transparently keep the old behaviour, so a failed reflink can
    never make replay unusable.
    """
    src = Path(source)
    dst = Path(target)
    if sys.platform.startswith("linux"):
        src_fd = None
        dst_fd = None
        try:
            import fcntl

            src_fd = os.open(src, os.O_RDONLY)
            dst_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            fcntl.ioctl(dst_fd, 0x40049409, src_fd)  # Linux FICLONE
        except (ImportError, OSError):
            try:
                if dst.exists():
                    dst.unlink()
            except OSError:
                pass
        else:
            shutil.copystat(src, dst, follow_symlinks=False)
            return target
        finally:
            for descriptor in (dst_fd, src_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
    shutil.copy2(src, dst)
    return target


def isolate_copy(src: Path, dst: Path) -> Path:
    """把工作区复制到临时目录，让 agent 的写操作不污染真实仓库。"""
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            path = base / name
            if path.is_symlink():
                relative = path.relative_to(src).as_posix()
                raise OSError(
                    f"cannot create isolated workspace: symbolic link {relative!r} "
                    "may resolve outside the copy"
                )
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in SKIP_DIRS:
            continue
        target = dst / item.name
        try:
            if item.is_dir():
                shutil.copytree(
                    item, target, symlinks=True,
                    ignore=shutil.ignore_patterns(*SKIP_DIRS),
                    copy_function=_reflink_or_copy,
                )
            else:
                _reflink_or_copy(str(item), str(target))
        except (OSError, shutil.Error) as exc:
            raise OSError(
                f"cannot create isolated workspace at {target}: {exc}"
            ) from exc
    return dst


def _append_event(sink: Path, event: Mapping[str, Any]) -> None:
    sink.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
    with sink.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)


def run_agent(
    cassette: Cassette,
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    strict: bool = True,
    timeout: float = 900.0,
    env_extra: Mapping[str, str] | None = None,
    guard: GuardConfig | None = None,
    isolate: bool = False,
    run_dir: str | Path | None = None,
    chunk_delay_ms: float = 0.0,
) -> RunResult:
    """回放一次 agent 运行。返回结构化结果，调用方决定怎么判定。"""
    if not argv:
        raise ValueError("需要一个要跑的 agent 命令，例如 -- python agent.py")
    argv = normalize_command(argv)
    if run_dir is None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        run_dir = Path.cwd() / ".replaykit" / f"run-{stamp}"
    # 必须是绝对路径：子进程的 cwd 可能被 --isolate 换掉，相对路径会写到别处
    run_dir = Path(run_dir).expanduser().resolve()
    run_dir.mkdir(parents=True, exist_ok=True)

    workdir = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    if isolate:
        workdir = isolate_copy(workdir, run_dir / "workspace")

    sandbox = Sandbox.create(root=run_dir, config=guard or GuardConfig())
    egress_path = (run_dir / "egress.jsonl").resolve()
    egress_path.write_text("", encoding="utf-8")
    stdout_path = run_dir / "stdout.log"
    stderr_path = run_dir / "stderr.log"

    server = OfflineModelServer(
        cassette, strict=strict, chunk_delay_ms=chunk_delay_ms, sink=egress_path
    ).start()

    _append_event(
        egress_path,
        {
            "event": E_SESSION_START,
            "goal": cassette.goal,
            "cassette": str(cassette.path or ""),
            "offline": True,
        },
    )

    env = sandbox.env({**server.env(), "REPLAYKIT_EVENT_LOG": str(egress_path)})
    if env_extra:
        env.update({k: str(v) for k, v in env_extra.items()})

    started = time.time()
    exit_code = 0
    timed_out = False
    try:
        with stdout_path.open("w", encoding="utf-8", newline="\n") as out_handle, \
                stderr_path.open("w", encoding="utf-8", newline="\n") as err_handle:
            completed = subprocess.run(
                list(argv),
                cwd=str(workdir),
                env=env,
                stdout=out_handle,
                stderr=err_handle,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
            exit_code = int(completed.returncode)
    except subprocess.TimeoutExpired:
        exit_code = 124
        timed_out = True
    except FileNotFoundError as exc:
        exit_code = 127
        stderr_path.write_text(f"replaykit: 命令不存在 -> {exc}\n", encoding="utf-8")
    finally:
        duration_ms = (time.time() - started) * 1000.0
        server.stop()

    _append_event(
        egress_path,
        {"event": E_SESSION_END, "status": "timeout" if timed_out else str(exit_code)},
    )

    egress = parse_jsonl(egress_path.read_text(encoding="utf-8"))
    netlog = sandbox.netlog_events()
    summary = server.summary()
    blocked = [e for e in netlog if str(e.get("kind", "")).startswith("blocked")]

    run_json = {
        "schema": RUN_SCHEMA,
        "cassette": {
            "id": cassette.data.get("id", ""),
            "digest": cassette.data.get("digest", ""),
            "path": str(cassette.path or ""),
            "goal": cassette.goal,
        },
        "command": list(argv),
        "cwd": str(workdir),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": round(duration_ms, 2),
        "offline": True,
        "strict": strict,
        "guards": sandbox.armed_guards(),
        "server": summary,
        "blocked_egress": blocked,
        "netlog_events": len(netlog),
        "python": sys.version.split()[0],
        "platform": os.name,
    }
    (run_dir / "run.json").write_text(
        json.dumps(run_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_jsonl([{"event": "netlog", **e} for e in netlog], run_dir / "netlog.jsonl")

    return RunResult(
        exit_code=exit_code,
        duration_ms=duration_ms,
        egress=egress,
        netlog=netlog,
        unmatched=list(server.state.unmatched),
        served=summary["served"],
        matched=summary["matched"],
        blocked=blocked,
        stdout=stdout_path.read_text(encoding="utf-8", errors="replace"),
        stderr=stderr_path.read_text(encoding="utf-8", errors="replace"),
        run_dir=run_dir,
        egress_path=egress_path,
        run_json=run_json,
    )


def load_run_result(run_dir: str | Path) -> RunResult:
    """Rebuild a :class:`RunResult` from a completed run without rerunning it.

    This is the bridge used by ``replaykit gate --run-dir``.  The saved run is
    treated as evidence: required files and counts must agree instead of being
    silently repaired from partial data.
    """
    root = Path(run_dir).expanduser().resolve()
    run_path = root / "run.json"
    egress_path = root / "egress.jsonl"
    try:
        run_json = json.loads(run_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FileNotFoundError(f"读不到回放产物: {run_path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{run_path} 不是合法 JSON: {exc}") from exc
    if not isinstance(run_json, dict):
        raise ValueError(f"{run_path} 必须是 JSON 对象")
    if run_json.get("schema") != RUN_SCHEMA:
        raise ValueError(
            f"{run_path} schema={run_json.get('schema')!r}，需要 {RUN_SCHEMA!r}"
        )
    if not egress_path.is_file():
        raise FileNotFoundError(f"读不到回放事件流: {egress_path}")

    def strict_jsonl(path: Path) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno} 不是合法 JSON: {exc}") from exc
            if not isinstance(item, dict):
                raise ValueError(f"{path}:{lineno} 必须是 JSON 对象")
            rows.append(item)
        return rows

    egress = strict_jsonl(egress_path)
    server = run_json.get("server")
    if not isinstance(server, dict):
        raise ValueError(f"{run_path}: server 必须是对象")
    try:
        served = int(server["served"])
        matched = int(server["matched"])
        unmatched_count = int(server["unmatched"])
        exit_code = int(run_json["exit_code"])
        duration_ms = float(run_json["duration_ms"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{run_path}: 缺少有效的运行计数或退出码") from exc
    if min(served, matched, unmatched_count) < 0 or served != matched + unmatched_count:
        raise ValueError(f"{run_path}: server 计数不一致")
    llm_events = [item for item in egress if item.get("event") == "llm.call"]
    if len(llm_events) != served:
        raise ValueError(
            f"{run_path}: server.served={served}，但 egress 中有 {len(llm_events)} 条 llm.call"
        )

    unmatched_path = root / "unmatched.jsonl"
    if unmatched_path.is_file():
        unmatched = strict_jsonl(unmatched_path)
    else:
        unmatched = []
        for item in llm_events:
            meta = item.get("meta")
            if isinstance(meta, dict) and meta.get("matched") is False:
                request = item.get("request") if isinstance(item.get("request"), dict) else {}
                unmatched.append(
                    {
                        "seq": meta.get("seq"),
                        "path": "",
                        "provider": item.get("provider"),
                        "body": request.get("raw") or request,
                    }
                )
    if len(unmatched) != unmatched_count:
        raise ValueError(
            f"{run_path}: server.unmatched={unmatched_count}，但可重建 {len(unmatched)} 条未命中请求"
        )

    blocked = run_json.get("blocked_egress") or []
    if not isinstance(blocked, list) or not all(isinstance(item, dict) for item in blocked):
        raise ValueError(f"{run_path}: blocked_egress 必须是对象数组")
    netlog_path = root / "netlog.jsonl"
    netlog = strict_jsonl(netlog_path) if netlog_path.is_file() else []
    stdout_path = root / "stdout.log"
    stderr_path = root / "stderr.log"
    stdout = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.is_file() else ""
    stderr = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.is_file() else ""
    return RunResult(
        exit_code=exit_code,
        duration_ms=duration_ms,
        egress=egress,
        netlog=netlog,
        unmatched=unmatched,
        served=served,
        matched=matched,
        blocked=[dict(item) for item in blocked],
        stdout=stdout,
        stderr=stderr,
        run_dir=root,
        egress_path=egress_path,
        run_json=run_json,
    )


def write_run_artifacts(result: RunResult, dest: str | Path) -> Path:
    """把一次运行导出成 CI 可以归档的目录（run.json + egress.jsonl + 日志）。"""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(result.egress_path, dest / "egress.jsonl")
    (dest / "run.json").write_text(
        json.dumps(result.run_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (dest / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (dest / "stderr.log").write_text(result.stderr, encoding="utf-8")
    if result.unmatched:
        (dest / "unmatched.jsonl").write_text(
            "".join(json.dumps(u, ensure_ascii=False) + "\n" for u in result.unmatched),
            encoding="utf-8",
        )
    return dest
