"""Command line entry point: ``init`` / ``run`` / ``check`` / ``report`` / ``doctor``."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import __version__
from .ignore import load_ignore_rules
from .observe import ObservationError, ObservationSession
from .plandiff import (
    OBSERVATION_LIMITS,
    DiffOptions,
    PlandiffError,
    build_plandiff,
    compute_file_changes,
    dump_plandiff,
    load_plandiff,
    new_run_id,
)
from .policy import (
    TEMPLATE_IGNORE,
    TEMPLATE_POLICY,
    Policy,
    PolicyError,
    evaluate,
)
from .report import FORMATS, render_check, render_report, write_output
from .server import ProxyError, RecordingProxy
from .shims import SHIM_NAMES, ShimError, check_no_recursion, generate_shims
from .snapshot import SnapshotError, copy_workspace, take_snapshot

__all__ = ["main", "build_parser", "cmd_init", "cmd_run", "cmd_check", "cmd_report", "cmd_doctor"]

EXIT_OK = 0
EXIT_VIOLATION = 1
EXIT_ERROR = 2
EXIT_TIMEOUT = 124

PROG = "drygate"


# --------------------------------------------------------------------- helpers
def _eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)


# `-- python agent.py` 里那个 python 到底是谁，不该由 PATH 决定。
_PYTHON_NAMES = {"python", "python3", "py", "python.exe", "python3.exe", "py.exe"}


def normalize_command(command: List[str]) -> List[str]:
    """把裸写的 `python` / `python3` / `py` 换成本次运行的同一个解释器。

    否则 `drygate run -- python agent.py` 会走 PATH 解析：在未激活的 venv、
    ``pipx``、``uvx`` 或 CI 里用绝对路径调用 CLI 时，被观测的进程会落到另一个
    解释器上 —— 观测到的 Python 钩子、``import drygate`` 全都对不上。

    只替换**不带目录**的裸名字；用户显式写了绝对路径就照他说的跑。
    """
    if not command:
        return command
    first = command[0]
    if os.path.dirname(first):
        return command
    if os.path.basename(first).lower() in _PYTHON_NAMES and sys.executable:
        return [sys.executable, *command[1:]]
    return command


def _configure_stdio() -> None:
    """让中文输出在 Windows 上不炸。

    * 管道 / CI / 重定向到文件 → 统一 UTF-8（GitHub Actions、PR 评论、日志都按 UTF-8 读）；
    * 交互式终端 → 保留本地编码，只把错误处理改成 replace（避免 emoji 触发
      UnicodeEncodeError 把整条命令打挂）。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if getattr(stream, "isatty", lambda: False)():
                reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):  # pragma: no cover - 已脱管的流
            pass


def _resolve(path: "str | Path") -> Path:
    return Path(path).expanduser().resolve()


def _tail(path: Path, lines: int = 200) -> str:
    """Return the last *lines* lines of a text file (best effort)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    chunks = text.splitlines()
    if len(chunks) <= lines:
        return text
    return "\n".join(chunks[-lines:]) + "\n"


# ----------------------------------------------------------------------- init
def cmd_init(args: argparse.Namespace) -> int:
    """Create ``drygate.policy.json`` and ``.drygateignore`` without overwriting."""
    target = _resolve(args.dir)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _eprint(f"{PROG}: cannot create {target}: {exc}")
        return EXIT_ERROR

    policy_path = target / "drygate.policy.json"
    ignore_path = target / ".drygateignore"
    clashes = [path for path in (policy_path, ignore_path) if path.exists()]
    if clashes:
        for path in clashes:
            _eprint(f"{PROG}: {path} already exists, refusing to overwrite")
        return EXIT_ERROR

    try:
        policy_path.write_text(
            json.dumps(TEMPLATE_POLICY, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        ignore_path.write_text(TEMPLATE_IGNORE, encoding="utf-8")
    except OSError as exc:
        _eprint(f"{PROG}: cannot write template files: {exc}")
        return EXIT_ERROR

    print(f"created {policy_path}")
    print(f"created {ignore_path}")
    print()
    print("下一步：")
    print(f"  {PROG} run --policy drygate.policy.json -- <agent command>")
    print(f"  {PROG} check plandiff.json --policy drygate.policy.json")
    return EXIT_OK


# ------------------------------------------------------------------------ run
def cmd_run(args: argparse.Namespace) -> int:
    """Observe one agent run and emit ``plandiff.json``."""
    command = [str(part) for part in (args.command or [])]
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        _eprint(f"{PROG}: run needs a command, e.g. `{PROG} run --policy drygate.policy.json -- python agent.py`")
        return EXIT_ERROR
    requested_command = list(command)
    command = normalize_command(command)

    policy_path = _resolve(args.policy)
    try:
        policy = Policy.load(policy_path)
    except PolicyError as exc:
        if getattr(args, "debug", False):
            raise
        _eprint(f"{PROG}: {exc}")
        _eprint(f"{PROG}: 提示：先运行 `{PROG} init` 生成策略模板")
        return EXIT_ERROR

    target_dir = _resolve(args.dir)
    if not target_dir.is_dir():
        _eprint(f"{PROG}: --dir is not a directory: {target_dir}")
        return EXIT_ERROR

    json_out = _resolve(args.json_out)
    workdir_mode = args.workdir
    keep_workdir = bool(args.keep_workdir)

    try:
        ignore = load_ignore_rules(target_dir)
    except OSError as exc:
        _eprint(f"{PROG}: {exc}")
        return EXIT_ERROR

    temp_workspace: Optional[Path] = None
    copy_stats: Dict[str, int] = {}
    copy_elapsed_ms = 0.0
    if workdir_mode == "copy":
        try:
            temp_workspace = Path(tempfile.mkdtemp(prefix="drygate-ws-"))
            copy_started = time.time()
            copied = copy_workspace(
                target_dir,
                temp_workspace,
                ignore,
                copy_mode=args.copy_mode,
                stats=copy_stats,
            )
            copy_elapsed_ms = round((time.time() - copy_started) * 1000, 3)
        except (SnapshotError, OSError) as exc:
            if temp_workspace is not None:
                shutil.rmtree(temp_workspace, ignore_errors=True)
            _eprint(f"{PROG}: cannot prepare workspace copy: {exc}")
            return EXIT_ERROR
        workdir = temp_workspace
        if not args.quiet:
            strategy = (
                "reflink" if copy_stats.get("reflinked") == copied
                else "mixed" if copy_stats.get("reflinked")
                else "copy"
            )
            print(
                f"workspace copy: {copied} files ({strategy}, {copy_elapsed_ms:.1f} ms)"
                f" -> {workdir}"
            )
    else:
        workdir = target_dir

    effective_allow_hosts = [] if args.offline_proxy else policy.allow_hosts
    effective_mode = "strict" if args.offline_proxy else policy.mode
    session = ObservationSession(
        allow_hosts=effective_allow_hosts,
        deny_hosts=policy.deny_hosts,
        mode=effective_mode,
        base_dir=args.obs_dir,
    )

    stdout_path: Optional[Path] = None
    stderr_path: Optional[Path] = None
    exit_code: Optional[int] = None
    timed_out = False
    started_at = time.time()
    limits: List[str] = list(OBSERVATION_LIMITS)

    try:
        session.start()
        stdout_path = session.stdout_path
        stderr_path = session.stderr_path

        before = take_snapshot(
            workdir,
            ignore,
            max_hash_bytes=args.max_hash_bytes,
            content_stash=session.stash_dir,
        )
        if not args.quiet:
            print(
                f"observation: proxy={session.proxy.url if session.proxy else 'unavailable'} "
                f"shims={len(SHIM_NAMES)} workdir={workdir}"
            )

        env = session.build_env()
        run_started = time.time()
        try:
            with stdout_path.open("wb") as out_handle, stderr_path.open("wb") as err_handle:
                completed = subprocess.run(
                    command,
                    cwd=str(workdir),
                    env=env,
                    stdout=out_handle,
                    stderr=err_handle,
                    timeout=args.timeout,
                )
            exit_code = int(completed.returncode)
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = None
            limits.append(f"子进程在 {args.timeout}s 超时被终止，文件/网络状态可能不完整。")
        except OSError as exc:
            _eprint(f"{PROG}: cannot start {command[0]!r}: {exc}")
            return EXIT_ERROR
        run_duration = time.time() - run_started

        session.stop()
        after = take_snapshot(workdir, ignore, max_hash_bytes=args.max_hash_bytes)
        observed = session.collect()
        limits.extend(observed.limits)

        options = DiffOptions(
            max_diff_bytes=args.max_file_bytes,
            max_diff_lines=args.max_diff_lines,
        )
        files = compute_file_changes(
            before, after, workdir, options, before_stash=session.stash_dir
        )

        run_meta: Dict[str, Any] = {
            "id": new_run_id(),
            # 用户怎么写的就怎么记；真正跑起来的是 resolved_argv（裸 python → 当前解释器）
            "argv": requested_command,
            "resolved_argv": command,
            "cwd": str(target_dir),
            "workdir": str(workdir),
            "workdir_mode": workdir_mode,
            "workspace_copy": {
                **copy_stats,
                "mode": args.copy_mode,
                "elapsed_ms": copy_elapsed_ms,
            } if workdir_mode == "copy" else {"files": 0, "mode": "in-place"},
            "policy": str(policy_path),
            "proxy_mode": "offline" if args.offline_proxy else "policy",
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_s": round(run_duration, 3),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_at)),
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "drygate": __version__,
            "stdout_file": str(stdout_path) if stdout_path else None,
            "stderr_file": str(stderr_path) if stderr_path else None,
            "observation_dir": str(session.root) if session.root else None,
        }
        document = build_plandiff(
            run_meta=run_meta,
            files=files,
            network=observed.network,
            commands=observed.commands,
            tools=observed.tools,
            limits=limits,
        )
        written = dump_plandiff(document, json_out)
    except (ObservationError, ShimError, SnapshotError, ProxyError) as exc:
        _eprint(f"{PROG}: observation failed: {exc}")
        return EXIT_ERROR
    finally:
        session.stop()
        if temp_workspace is not None and not keep_workdir:
            shutil.rmtree(temp_workspace, ignore_errors=True)

    if args.echo:
        for label, path in (("stdout", stdout_path), ("stderr", stderr_path)):
            if path is None:
                continue
            body = _tail(path)
            if body.strip():
                print(f"----- child {label} -----")
                print(body.rstrip("\n"))
        print("----- end child output -----")

    print(f"plandiff written: {written}")
    print(render_report(document, color=False) if args.verbose else _short_summary(document))

    if args.keep_workdir and temp_workspace is not None:
        print(f"workspace kept: {temp_workspace}")
    if timed_out:
        return EXIT_TIMEOUT
    return EXIT_OK if exit_code in (0, None) else int(exit_code)


def _short_summary(document: Dict[str, Any]) -> str:
    cost = document.get("cost", {})
    files = document.get("files", {})
    return (
        f"summary: files +{len(files.get('added', []))} ~{len(files.get('modified', []))} "
        f"-{len(files.get('deleted', []))} · diff {cost.get('diff_lines', 0)} lines · "
        f"commands {cost.get('commands', 0)} · network {cost.get('network_calls', 0)} · "
        f"tools {cost.get('tool_calls', 0)} · {cost.get('wall_time_s', 0)}s"
    )


# ---------------------------------------------------------------------- check
def cmd_check(args: argparse.Namespace) -> int:
    """Adjudicate one plandiff (optionally against a baseline run)."""
    paths = list(args.plandiff or [])
    baseline_path: Optional[Path] = None
    if args.baseline:
        baseline_path = _resolve(args.baseline)
        if len(paths) != 1:
            _eprint(f"{PROG}: with --baseline exactly one plandiff path is expected")
            return EXIT_ERROR
        current_path = _resolve(paths[0])
    elif len(paths) == 2:
        baseline_path = _resolve(paths[0])
        current_path = _resolve(paths[1])
    elif len(paths) == 1:
        current_path = _resolve(paths[0])
    else:
        _eprint(f"{PROG}: check needs a plandiff path (or `--baseline old.json new.json`)")
        return EXIT_ERROR

    try:
        policy = Policy.load(_resolve(args.policy))
    except PolicyError as exc:
        if getattr(args, "debug", False):
            raise
        _eprint(f"{PROG}: {exc}")
        return EXIT_ERROR

    try:
        document = load_plandiff(current_path)
        baseline = load_plandiff(baseline_path) if baseline_path else None
    except PlandiffError as exc:
        if getattr(args, "debug", False):
            raise
        _eprint(f"{PROG}: {exc}")
        return EXIT_ERROR

    verdict = evaluate(document, policy, baseline)
    try:
        text = render_check(document, verdict, args.format)
    except ValueError as exc:
        _eprint(f"{PROG}: {exc}")
        return EXIT_ERROR

    target = write_output(text, args.out)
    if target is not None:
        print(f"report written: {target} (format={args.format})")
    else:
        sys.stdout.write(text)

    if verdict.failed:
        _eprint(
            f"{PROG}: gate failed with {verdict.summary['errors']} error(s), "
            f"{verdict.summary['warnings']} warning(s)"
        )
    return verdict.exit_code()


# --------------------------------------------------------------------- report
def cmd_report(args: argparse.Namespace) -> int:
    """Print a human-readable summary of a plandiff."""
    try:
        document = load_plandiff(_resolve(args.plandiff))
    except PlandiffError as exc:
        if getattr(args, "debug", False):
            raise
        _eprint(f"{PROG}: {exc}")
        return EXIT_ERROR
    color = (not args.no_color) and sys.stdout.isatty()
    text = render_report(document, color=color)
    target = write_output(text, args.out)
    if target is not None:
        print(f"report written: {target}")
    else:
        sys.stdout.write(text)
    return EXIT_OK


# --------------------------------------------------------------------- doctor
def cmd_doctor(args: argparse.Namespace) -> int:
    """Environment self-check: python, git, shims, proxy, temp dir."""
    checks: List["tuple[str, bool, str]"] = []

    version_ok = sys.version_info >= (3, 10)
    checks.append(
        ("python", version_ok, f"{platform.python_version()} ({sys.executable})")
    )
    checks.append(("platform", True, platform.platform()))

    git_path = shutil.which("git")
    checks.append(("git", git_path is not None, git_path or "not found on PATH"))

    tmp_ok = True
    tmp_detail = ""
    try:
        with tempfile.NamedTemporaryFile(prefix="drygate-doctor-", delete=True) as handle:
            handle.write(b"ok")
        tmp_detail = tempfile.gettempdir()
    except OSError as exc:  # pragma: no cover - weird env
        tmp_ok = False
        tmp_detail = str(exc)
    checks.append(("tempdir", tmp_ok, tmp_detail))

    with tempfile.TemporaryDirectory(prefix="drygate-doctor-") as sandbox:
        shim_dir = Path(sandbox) / "shim"
        cmdlog = Path(sandbox) / "cmdlog.jsonl"
        try:
            resolved = generate_shims(shim_dir, cmdlog)
            problems = check_no_recursion(shim_dir, resolved=resolved)
            found = sum(1 for value in resolved.values() if value)
            checks.append(
                (
                    "shims",
                    not problems,
                    f"{len(resolved)} wrappers, {found} real executables"
                    + ("" if not problems else f"; problems: {problems}"),
                )
            )
        except ShimError as exc:
            checks.append(("shims", False, str(exc)))

    proxy = RecordingProxy(allow_hosts=[], deny_hosts=[], mode="strict")
    try:
        host, port = proxy.start()
        checks.append(("proxy", True, f"bound {host}:{port} (127.0.0.1 only)"))
    except ProxyError as exc:  # pragma: no cover - firewalled env
        checks.append(("proxy", False, str(exc)))
    finally:
        proxy.stop()

    checks.append(("drygate", True, f"version {__version__}"))

    width = max(len(name) for name, _, _ in checks)
    failed = 0
    for name, ok, detail in checks:
        marker = "ok  " if ok else "FAIL"
        if not ok:
            failed += 1
        print(f"[{marker}] {name.ljust(width)}  {detail}")
    if failed:
        print(f"\n{failed} check(s) failed")
        return EXIT_VIOLATION
    print("\nall checks passed")
    return EXIT_OK


# ----------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    """Build the argparse tree."""
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="drygate — agent 变更的最小权限门禁：一次 run 变一份可审计的 plandiff.json",
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    parser.add_argument("--debug", action="store_true",
                        help="出错时打印完整 traceback（默认只给一行可操作的错误）")
    subparsers = parser.add_subparsers(dest="command_name", metavar="command")

    init_parser = subparsers.add_parser("init", help="生成 drygate.policy.json 与 .drygateignore")
    init_parser.add_argument("--dir", default=".", help="目标目录（默认当前目录）")
    init_parser.set_defaults(func=cmd_init)

    run_parser = subparsers.add_parser("run", help="观测一次 agent 运行并写出 plandiff.json")
    run_parser.add_argument("--policy", default="drygate.policy.json", help="策略文件路径")
    run_parser.add_argument("--dir", default=".", help="被测工作区（默认当前目录）")
    run_parser.add_argument(
        "--workdir",
        choices=("copy", "in-place"),
        default="copy",
        help="copy=在临时副本里跑（默认）；in-place=原地跑（先快照）",
    )
    run_parser.add_argument(
        "--copy-mode",
        choices=("auto", "reflink", "copy"),
        default="auto",
        help="工作区复制策略：auto=优先 reflink 后回退；reflink=要求支持；copy=兼容路径",
    )
    run_parser.add_argument(
        "--offline-proxy",
        action="store_true",
        help="录制所有出网目标但拒绝非 loopback 转发（供嵌套离线回放使用）",
    )
    run_parser.add_argument("--json-out", default="plandiff.json", help="plandiff 输出路径")
    run_parser.add_argument("--keep-workdir", action="store_true", help="保留临时工作区便于排查")
    run_parser.add_argument("--max-diff-lines", type=int, default=200, help="单文件 diff 截断行数")
    run_parser.add_argument(
        "--max-file-bytes", type=int, default=512 * 1024, help="超过该大小的文件不做内容 diff"
    )
    run_parser.add_argument(
        "--max-hash-bytes", type=int, default=8 * 1024 * 1024, help="超过该大小的文件不计算 sha256"
    )
    run_parser.add_argument("--timeout", type=float, default=None, help="子进程超时（秒）")
    run_parser.add_argument("--echo", action="store_true", help="回显子进程 stdout/stderr")
    run_parser.add_argument("--verbose", action="store_true", help="运行后打印完整 report")
    run_parser.add_argument("--quiet", action="store_true", help="少打印过程信息")
    run_parser.add_argument("--obs-dir", default=None, help="观测目录（调试用，默认临时目录）")
    run_parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="要运行的命令，建议写成 `-- python agent.py`",
    )
    run_parser.set_defaults(func=cmd_run)

    check_parser = subparsers.add_parser("check", help="用策略裁定 plandiff")
    check_parser.add_argument("plandiff", nargs="+", help="plandiff.json 路径（可给 2 个做行为 diff）")
    check_parser.add_argument("--policy", default="drygate.policy.json", help="策略文件路径")
    check_parser.add_argument("--format", choices=FORMATS, default="markdown", help="输出格式")
    check_parser.add_argument("--out", default=None, help="写入文件而不是 stdout")
    check_parser.add_argument(
        "--baseline", default=None, help="基线 plandiff：额外报告新增写路径/域名/命令/工具"
    )
    check_parser.set_defaults(func=cmd_check)

    report_parser = subparsers.add_parser("report", help="人读的 plandiff 摘要")
    report_parser.add_argument("plandiff", help="plandiff.json 路径")
    report_parser.add_argument("--no-color", action="store_true", help="关闭 ANSI 颜色")
    report_parser.add_argument("--out", default=None, help="写入文件")
    report_parser.set_defaults(func=cmd_report)

    doctor_parser = subparsers.add_parser("doctor", help="环境自检")
    doctor_parser.set_defaults(func=cmd_doctor)

    return parser


def main(argv: "Sequence[str] | None" = None) -> int:
    """CLI entry point; returns a process exit code."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_OK
    debug = bool(getattr(args, "debug", False))
    try:
        return int(args.func(args))
    except PolicyError as exc:
        if debug:
            raise
        _eprint(f"{PROG}: policy error: {exc}")
        return EXIT_ERROR
    except PlandiffError as exc:
        if debug:
            raise
        _eprint(f"{PROG}: {exc}")
        return EXIT_ERROR
    except (SnapshotError, ShimError, ObservationError, ProxyError) as exc:
        if debug:
            raise
        _eprint(f"{PROG}: {exc}")
        return EXIT_ERROR
    except KeyboardInterrupt:  # pragma: no cover - interactive
        _eprint(f"{PROG}: interrupted")
        return EXIT_ERROR
    except OSError as exc:
        if debug:
            raise
        _eprint(f"{PROG}: {describe_os_error(exc)}")
        return EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 - 最后一道边界，避免裸 traceback
        if debug:
            raise
        _eprint(f"{PROG}: internal error: {exc.__class__.__name__}: {exc}")
        _eprint(f"{PROG}: 加 --debug 可看完整 traceback；若确认是 bug，请附 plandiff.json 提 issue")
        return EXIT_ERROR


def describe_os_error(exc: OSError) -> str:
    """OSError 的一句话版本：缺文件 / 没权限要说清楚是哪个路径。"""
    target = exc.filename or (exc.args[0] if exc.args else "")
    if isinstance(exc, FileNotFoundError):
        return f"找不到文件: {target}"
    if isinstance(exc, PermissionError):
        return f"没有权限访问: {target}"
    if isinstance(exc, IsADirectoryError):
        return f"这是个目录，不是文件: {target}"
    text = str(exc).strip()
    return text or exc.__class__.__name__


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
