"""``as`` 命令行：run / verify / doctor / diff / list。

退出码与三个子工具一致：**0 通过 / 1 结论不好 / 2 用法或环境错**。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence

from . import __version__
from .render import render_summary
from .runner import RunOptions, StageError, run_all
from .session import Session, find_runs, resolve_run
from .tools import (
    TOOLS,
    ToolMissing,
    describe,
    locate_all,
    probe_version,
    run_tool,
    stream_tool,
)

PROG = "as"


def _setup_console() -> None:
    """管道/CI 统一 UTF-8；交互终端保留本地编码（Windows GBK 控制台不乱码）。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if stream.isatty():
                reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _err(message: str) -> None:
    print(message, file=sys.stderr)


# ------------------------------------------------------------------------ init
def _ensure_gitignore(workspace: Path) -> bool:
    """在 git 仓库里把 ``.agentstack/`` 加进 .gitignore（不碰用户已有内容）。"""
    if not (workspace / ".git").exists():
        return False
    target = workspace / ".gitignore"
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    if any(line.strip() == ".agentstack/" for line in existing.splitlines()):
        return False
    addition = (
        ("\n" if existing and not existing.endswith("\n") else "")
        + ("\n" if existing else "")
        + "# agentstack 的 run 目录（台账 / 日志 / 复制出来的工作区）\n.agentstack/\n"
    )
    target.write_text(existing + addition, encoding="utf-8", newline="\n")
    return True


def cmd_init(args: argparse.Namespace) -> int:
    """生成策略模板 —— 让陌生人第一次 `as run` 不会卡在"策略文件不存在"。"""
    workspace = Path(args.dir).expanduser().resolve()
    if not workspace.is_dir():
        _err(f"agentstack: 工作区不存在: {workspace}")
        return 2
    drygate = locate_one("drygate")
    proc = run_tool(drygate, ["init", "--dir", str(workspace)], cwd=workspace)
    text = ((proc.stdout or "") + (proc.stderr or "")).rstrip()
    if text:
        # drygate init 自己会打一段"下一步"，这里换成 agentstack 的下一步，别让新手看两份。
        kept: List[str] = []
        for line in text.splitlines():
            if line.strip().startswith("下一步"):
                break
            kept.append(line)
        print("\n".join(kept).rstrip())
    if proc.returncode != 0:
        if "already exists" in text:
            print("\n策略已存在，不覆盖。要重新生成请先备份再删除 drygate.policy.json / .drygateignore。")
        return proc.returncode or 2
    if _ensure_gitignore(workspace):
        print("updated .gitignore  (+ .agentstack/)")
    runs = workspace / ".agentstack" / "runs"
    print()
    print("下一步（推荐按顺序）：")
    print('  1) 先录一次现场：  as capture --goal "为什么要录" -- python <你的 agent 命令>')
    print("  2) 跑完整流水线：  as run --cassette <上一步的 cassette> -- python <你的 agent 命令>")
    print("  3) 只做一次体检：  as run --no-replay -- python <你的 agent 命令>")
    print()
    print(f"策略在 {workspace / 'drygate.policy.json'}（按需改 allow_write / deny_hosts）")
    print(f"产物会落在 {runs}")
    return 0


# --------------------------------------------------------------------- capture
def cmd_capture(args: argparse.Namespace) -> int:
    """录一次真实运行 —— 陌生人手里没有 cassette 时的唯一入口。"""
    workspace = Path(args.dir).expanduser().resolve()
    if not workspace.is_dir():
        _err(f"agentstack: 工作区不存在: {workspace}")
        return 2
    command = _split_command(getattr(args, "command", []) or [])
    if not command:
        _err("agentstack: 缺少要录的命令，例如：as capture -- python agent.py")
        return 2
    tool = locate_one("replaykit")
    if args.out:
        out = Path(args.out).expanduser()
        out = out if out.is_absolute() else (workspace / out)
    else:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        out = workspace / ".agentstack" / "cassettes" / f"{stamp}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    argv = ["capture", "--out", str(out)]
    if args.goal:
        argv += ["--goal", args.goal]
    if not args.no_verify:
        argv += ["--verify"]
    argv += ["--", *command]
    code = stream_tool(tool, argv, cwd=workspace)
    if out.is_file():
        print()
        print(f"cassette -> {out}")
        print(f"接下来：as run --dir {workspace} --cassette {out} -- {' '.join(command)}")
    elif code != 0:
        print()
        print("提示：capture 录的是 HTTP 请求（LLM 调用）。agent 不联网就没有可录的现场；")
        print("      这种情况直接用 `as run --no-replay -- <命令>`（只做观测 + 门禁）。")
    return code


# ------------------------------------------------------------------------ run
def _split_command(command: Sequence[str]) -> List[str]:
    args = [str(item) for item in command]
    while args and args[0] == "--":
        args = args[1:]
    return args


def build_options(args: argparse.Namespace) -> RunOptions:
    workspace = Path(args.dir).expanduser().resolve()
    out_root = Path(args.out).expanduser()
    if not out_root.is_absolute():
        out_root = workspace / out_root
    # 策略默认落在**工作区**里（和 drygate 自己的约定一致），相对路径也按工作区解析；
    # 用户显式给的绝对路径原样使用。
    policy = Path(args.policy).expanduser() if args.policy else workspace / "drygate.policy.json"
    if not policy.is_absolute():
        policy = workspace / policy
    # cassette / 基线是"用户手里的文件"，相对路径按**当前目录**解析：子工具会换 cwd，
    # 传相对路径进去必然找不到。
    cassette = Path(args.cassette).expanduser().resolve() if args.cassette else None
    baseline = Path(args.baseline).expanduser().resolve() if args.baseline else None
    command = _split_command(getattr(args, "command", []) or [])
    do_observe = not args.no_observe
    return RunOptions(
        workspace=workspace,
        command=command,
        goal=args.goal or "",
        policy=policy,
        cassette=cassette,
        out_root=out_root,
        baseline=baseline,
        keep_workdir=bool(args.keep_workdir),
        strict_context=bool(args.strict_context),
        do_context=not args.no_context,
        do_replay=not args.no_replay and cassette is not None,
        do_observe=do_observe,
        do_gate=do_observe and not args.no_gate,
    )


def cmd_run(args: argparse.Namespace) -> int:
    opts = build_options(args)
    tools = locate_all()
    session = run_all(opts, tools, progress=None if args.quiet else (lambda m: print(m, flush=True)))
    if args.json:
        print(json.dumps(session.to_dict(), ensure_ascii=False, indent=2))
    else:
        print()
        print(render_summary(session))
    return int((session.verdict or {}).get("exit_code", 0))


# --------------------------------------------------------------------- doctor
def cmd_doctor(args: argparse.Namespace) -> int:
    print(f"agentstack {__version__}")
    missing = 0
    for key in ("ctx", "replaykit", "drygate"):
        try:
            tool = locate_one(key)
        except ToolMissing as exc:
            missing += 1
            _err(f"  {TOOLS[key].cli:10s} MISSING   {exc}")
            continue
        version = probe_version(tool) or "?"
        print(f"  {describe(tool):58s} {version}")
    workspace = Path(args.dir).expanduser().resolve()
    policy = workspace / "drygate.policy.json"
    print(f"  policy     {policy}  ({'found' if policy.is_file() else 'missing → 先跑 drygate init'})")
    print(f"  workspace  {workspace}")
    from .session import git_info

    git = git_info(workspace)
    print(f"  git        {git.get('branch') or '-'}@{git.get('short') or '-'}"
          + ("  (dirty)" if git.get("dirty") else ""))
    print(f"  runs       {workspace / '.agentstack' / 'runs'}")
    return 2 if missing else 0


def locate_one(key: str):
    return locate_all((key,))[key]


# ----------------------------------------------------------------------- diff
def _files_changed(session: Session) -> Optional[int]:
    stage = session.stages.get("observe") or {}
    parts = [stage.get(k) for k in ("files_added", "files_modified", "files_deleted")]
    if any(part is None for part in parts):
        return None
    return sum(int(part) for part in parts)


METRICS: List[tuple] = [
    ("context.entries", lambda s: (s.stages.get("context") or {}).get("entries")),
    ("context.tokens_est", lambda s: (s.stages.get("context") or {}).get("tokens_est")),
    ("context.errors", lambda s: (s.stages.get("context") or {}).get("errors")),
    ("context.warnings", lambda s: (s.stages.get("context") or {}).get("warnings")),
    ("replay.matched", lambda s: (s.stages.get("replay") or {}).get("matched")),
    ("replay.unmatched", lambda s: (s.stages.get("replay") or {}).get("unmatched")),
    ("observe.files_changed", _files_changed),
    ("observe.diff_lines", lambda s: (s.stages.get("observe") or {}).get("diff_lines")),
    ("observe.commands", lambda s: (s.stages.get("observe") or {}).get("commands")),
    ("observe.network", lambda s: (s.stages.get("observe") or {}).get("network")),
    ("observe.tools", lambda s: (s.stages.get("observe") or {}).get("tools")),
    ("gate.errors", lambda s: (s.stages.get("gate") or {}).get("errors")),
    ("gate.warnings", lambda s: (s.stages.get("gate") or {}).get("warnings")),
    ("verdict", lambda s: (s.verdict or {}).get("status")),
]


def cmd_diff(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    out_root = Path(args.out).expanduser()
    if not out_root.is_absolute():
        out_root = workspace / out_root
    left = Session.load(resolve_run(args.a, out_root))
    right = Session.load(resolve_run(args.b, out_root))
    print(f"A {left.id}  ({left.git.get('short') or '-'})")
    print(f"B {right.id}  ({right.git.get('short') or '-'})")
    print()
    print(f"{'metric':22s} {'A':>12s} {'B':>12s} {'delta':>10s}")
    changed = 0
    for name, extractor in METRICS:
        a_value, b_value = extractor(left), extractor(right)
        delta = ""
        if a_value is None or b_value is None:
            # 一侧没跑这个阶段（例如 B 在开跑前就失败）：标 n/a，不算「变化」
            if (a_value is None) != (b_value is None):
                delta = "n/a"
        elif isinstance(a_value, int) and isinstance(b_value, int):
            diff = b_value - a_value
            if diff:
                changed += 1
                delta = f"{diff:+d}"
        elif a_value != b_value:
            changed += 1
            delta = "≠"
        print(f"{name:22s} {str(a_value):>12s} {str(b_value):>12s} {delta:>10s}")
    print()
    print(f"{changed} 项发生变化")
    return 0


# ----------------------------------------------------------------------- list
def cmd_list(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    out_root = Path(args.out).expanduser()
    if not out_root.is_absolute():
        out_root = workspace / out_root
    runs = find_runs(out_root)
    if not runs:
        print(f"还没有 run（{out_root / 'runs'}）")
        return 0
    print(f"{'run id':28s} {'context':>8s} {'replay':>7s} {'observe':>8s} {'gate':>6s}  verdict")
    for directory in runs[: args.limit]:
        try:
            session = Session.load(directory)
        except (OSError, ValueError):
            continue
        stages = session.stages or {}
        print(
            f"{session.id:28s} "
            f"{str((stages.get('context') or {}).get('status', '-')):>8s} "
            f"{str((stages.get('replay') or {}).get('status', '-')):>7s} "
            f"{str((stages.get('observe') or {}).get('status', '-')):>8s} "
            f"{str((stages.get('gate') or {}).get('status', '-')):>6s}  "
            f"{(session.verdict or {}).get('status', '-')}"
        )
    return 0


# ---------------------------------------------------------------------- parser
def _add_run_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dir", "-C", default=".", help="被测工作区（默认当前目录）")
    parser.add_argument("--policy", default=None, help="策略文件（默认 <dir>/drygate.policy.json）")
    parser.add_argument("--cassette", default=None, help="cassette 路径；给了才做回放阶段")
    parser.add_argument("--baseline", default=None, help="基线 plandiff（透传给 drygate check）")
    parser.add_argument("--goal", default="", help="这次任务的意图（写进 session）")
    parser.add_argument("--out", default=".agentstack",
                        help="run 目录（默认 <dir>/.agentstack；相对路径按 --dir 解析）")
    parser.add_argument("--keep-workdir", action="store_true", help="保留 drygate 的临时工作区")
    parser.add_argument("--strict-context", action="store_true",
                        help="把上下文规则冲突也算失败（退出码 2）")
    parser.add_argument("--no-context", action="store_true", help="跳过 ctxplane 阶段")
    parser.add_argument("--no-replay", action="store_true", help="跳过 replaykit 阶段")
    parser.add_argument("--no-observe", action="store_true", help="跳过 drygate 观测（连带跳过 gate）")
    parser.add_argument("--no-gate", action="store_true", help="跳过策略裁定")
    parser.add_argument("--json", action="store_true", help="打印 session.json 而不是摘要")
    parser.add_argument("--quiet", action="store_true", help="不打印阶段进度")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- <agent 命令>")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="agentstack — 一次 agent 任务，三份证据（上下文 / 回放 / 副作用）。",
        epilog="例：as run --cassette cassettes/fail.json --goal '修 flaky 测试' -- python agent.py",
    )
    parser.add_argument("--version", action="version", version=f"agentstack {__version__}")
    parser.add_argument("--debug", action="store_true", help="出错时打印完整 traceback")
    sub = parser.add_subparsers(dest="command_name", metavar="command")

    run_parser = sub.add_parser("run", help="跑完整流水线：context → replay → observe → gate")
    _add_run_flags(run_parser)
    run_parser.set_defaults(func=cmd_run)

    verify_parser = sub.add_parser("verify", help="run 的同义词（CI 里更好读）")
    _add_run_flags(verify_parser)
    verify_parser.set_defaults(func=cmd_run)

    init_parser = sub.add_parser("init", help="生成策略模板（drygate.policy.json）与 .drygateignore")
    init_parser.add_argument("--dir", "-C", default=".", help="工作区（默认当前目录）")
    init_parser.set_defaults(func=cmd_init)

    capture_parser = sub.add_parser("capture", help="录一次真实运行，产出 cassette（语言无关）")
    capture_parser.add_argument("--dir", "-C", default=".", help="工作区（默认当前目录）")
    capture_parser.add_argument("--out", default=None,
                                help="cassette 输出路径（默认 .agentstack/cassettes/<时间>.json）")
    capture_parser.add_argument("--goal", default="", help="这次运行的意图（写进 cassette）")
    capture_parser.add_argument("--no-verify", action="store_true", help="录完不立刻做离线验证")
    capture_parser.add_argument("command", nargs=argparse.REMAINDER, help="-- <要录的命令>")
    capture_parser.set_defaults(func=cmd_capture)

    doctor_parser = sub.add_parser("doctor", help="检查三个工具是否就位")
    doctor_parser.add_argument("--dir", "-C", default=".", help="工作区（默认当前目录）")
    doctor_parser.set_defaults(func=cmd_doctor)

    diff_parser = sub.add_parser("diff", help="比较两次 run 的关键指标")
    diff_parser.add_argument("a", help="run id / 目录 / 前缀")
    diff_parser.add_argument("b", help="run id / 目录 / 前缀")
    diff_parser.add_argument("--dir", "-C", default=".", help="工作区（默认当前目录）")
    diff_parser.add_argument("--out", default=".agentstack", help="run 目录")
    diff_parser.set_defaults(func=cmd_diff)

    list_parser = sub.add_parser("list", help="列出历史 run")
    list_parser.add_argument("--dir", "-C", default=".", help="工作区（默认当前目录）")
    list_parser.add_argument("--out", default=".agentstack", help="run 目录")
    list_parser.add_argument("--limit", type=int, default=20)
    list_parser.set_defaults(func=cmd_list)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    debug = bool(getattr(args, "debug", False))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        _err("\nagentstack: 中断")
        return 130
    except (StageError, ToolMissing) as exc:
        if debug:
            raise
        _err(f"agentstack: {exc}")
        detail = getattr(exc, "detail", "")
        if detail:
            _err(detail[:1500])
        return 2
    except (FileNotFoundError, ValueError) as exc:
        if debug:
            raise
        _err(f"agentstack: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 - 最后一道边界
        if debug:
            raise
        _err(f"agentstack: internal error: {exc.__class__.__name__}: {exc}")
        _err("agentstack: 加 --debug 可看完整 traceback；若确认是 bug，请附上 run 目录提 issue")
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
