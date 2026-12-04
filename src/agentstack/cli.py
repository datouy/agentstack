"""``agentstack`` 命令行：run / verify / doctor / diff / list。

退出码与三个子工具一致：**0 通过 / 1 结论不好 / 2 用法或环境错**。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Sequence

from . import __version__
from .policy_suggest import SuggestionError, suggest as suggest_policy, write_suggestions
from .render import render_markdown, render_summary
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

PROG = "agentstack"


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


def _github_actions_workflow() -> str:
    """Return a copyable workflow wired to this action's evidence outputs."""
    version = f"v{__version__}"
    return f"""name: agentstack

on:
  pull_request:
  workflow_dispatch:

permissions:
  contents: read
  security-events: write
  pull-requests: write

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Verify agent behavior and side effects
        id: agentstack
        uses: datouy/agentstack@{version}
        with:
          dir: .
          policy: drygate.policy.json
          # Add a cassette here after `agentstack capture`; without one this
          # performs a live observation run and needs provider credentials.
          command-json: '["python", "agent.py"]'

      - name: Upload SARIF
        if: always() && steps.agentstack.outputs['artifact-safe'] == 'true'
        continue-on-error: true
        uses: github/codeql-action/upload-sarif@v3
        with:
          sarif_file: ${{{{ steps.agentstack.outputs['gate-sarif'] }}}}

      - name: Upload evidence
        if: always() && steps.agentstack.outputs['artifact-safe'] == 'true'
        uses: actions/upload-artifact@v4
        with:
          name: agentstack-evidence
          path: ${{{{ steps.agentstack.outputs['run-dir'] }}}}
          if-no-files-found: warn

      - name: Comment gate summary
        if: always() && github.event_name == 'pull_request' && steps.agentstack.outputs['artifact-safe'] == 'true'
        continue-on-error: true
        env:
          GH_TOKEN: ${{{{ github.token }}}}
        run: |
          report="${{{{ steps.agentstack.outputs['gate-markdown'] }}}}"
          if [ -f "$report" ]; then
            gh pr comment "${{{{ github.event.pull_request.number }}}}" \
              --body-file "$report" --edit-last --create-if-none
          fi
"""


def cmd_init(args: argparse.Namespace) -> int:
    """生成策略模板，让第一次 ``agentstack run`` 不会卡在策略文件不存在。"""
    workspace = Path(args.dir).expanduser().resolve()
    if not workspace.is_dir():
        _err(f"agentstack: 工作区不存在: {workspace}")
        return 2
    workflow_path = workspace / ".github" / "workflows" / "agentstack.yml"
    if args.github_actions and workflow_path.exists():
        _err(f"agentstack: 工作流已存在，不覆盖: {workflow_path}")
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
    if args.github_actions:
        try:
            workflow_path.parent.mkdir(parents=True, exist_ok=True)
            workflow_path.write_text(
                _github_actions_workflow(), encoding="utf-8", newline="\n"
            )
        except OSError as exc:
            _err(f"agentstack: 无法写入 GitHub Actions 工作流: {exc}")
            return 2
        print(f"created {workflow_path}")
    runs = workspace / ".agentstack" / "runs"
    print()
    print("下一步（推荐按顺序）：")
    print('  1) 先录一次现场：  agentstack capture --goal "为什么要录" -- python <你的 agent 命令>')
    print("  2) 跑完整流水线：  agentstack run --cassette <上一步的 cassette> -- python <你的 agent 命令>")
    print("  3) 只做一次体检：  agentstack run --no-replay -- python <你的 agent 命令>")
    print()
    print(f"策略在 {workspace / 'drygate.policy.json'}（按需改 allow_write / deny_hosts）")
    if args.github_actions:
        print(f"CI 工作流在 {workflow_path}（按实际 agent 命令调整 command）")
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
        _err("agentstack: 缺少要录的命令，例如：agentstack capture -- python agent.py")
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
        print(f"接下来：agentstack run --dir {workspace} --cassette {out} -- {' '.join(command)}")
    elif code != 0:
        print()
        print("提示：capture 录的是 HTTP 请求（LLM 调用）。agent 不联网就没有可录的现场；")
        print("      这种情况直接用 `agentstack run --no-replay -- <命令>`（只做观测 + 门禁）。")
    return code


# -------------------------------------------------------------------- baseline
def cmd_baseline(args: argparse.Namespace) -> int:
    """Observe one agent run and emit a reviewable least-privilege proposal."""
    workspace = Path(args.dir).expanduser().resolve()
    command = _split_command(getattr(args, "command", []) or [])
    if not command:
        _err("agentstack: baseline 缺少 agent 命令，例如：agentstack baseline -- python agent.py")
        return 2
    out_root = Path(args.out).expanduser()
    if not out_root.is_absolute():
        out_root = workspace / out_root

    with tempfile.TemporaryDirectory(prefix="agentstack-baseline-policy-") as temporary:
        observation_policy = Path(temporary) / "drygate.policy.json"
        observation_policy.write_text(
            json.dumps(
                {
                    "version": 1,
                    "mode": "strict",
                    # drygate observes file effects rather than enforcing writes.
                    # Keep the temporary policy permissive so every change is
                    # visible; the generated suggestion remains deny-by-default.
                    "allow_write": ["**"],
                    "deny_write": [],
                    "allow_hosts": list(args.allow_host or []),
                    "deny_hosts": ["*.internal", "169.254.169.254"],
                    "on_violation": "warn",
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        options = RunOptions(
            workspace=workspace,
            command=command,
            goal=args.goal or "policy baseline",
            policy=observation_policy,
            cassette=None,
            out_root=out_root,
            keep_workdir=bool(args.keep_workdir),
            copy_mode=str(args.copy_mode),
            strict_context=bool(args.strict_context),
            context_cache=not bool(args.no_context_cache),
            do_context=bool(args.with_context),
            do_replay=False,
            do_observe=True,
            do_gate=False,
        )
        tools = locate_all()
        session = run_all(
            options,
            tools,
            progress=None if args.quiet else (lambda message: print(message, flush=True)),
        )
        if not session.path("plandiff.json").is_file():
            _err("agentstack: baseline 没有生成 plandiff.json，无法建议策略")
            return 2

        try:
            policy, evidence, _plandiff, _session = suggest_policy(session.directory)
            suggested_policy, suggested_evidence = write_suggestions(
                policy,
                evidence,
                output=session.path("policy.suggested.json"),
                evidence_output=session.path("policy.suggested.evidence.json"),
            )
        except (OSError, SuggestionError) as exc:
            _err(f"agentstack: baseline 已完成，但无法生成策略建议: {exc}")
            return 2

        session.artifact("suggested_policy", suggested_policy)
        session.artifact("policy_evidence", suggested_evidence)
        session.warn(
            "baseline 使用临时观测策略；非显式 --allow-host 的网络目标被拒绝并记录，"
            "建议策略仍需人工审阅后才能替换正式 drygate.policy.json。"
        )
        session.write()
        session.path("summary.md").write_text(
            render_markdown(session), encoding="utf-8", newline="\n"
        )

    if args.json:
        print(json.dumps({
            "session": session.to_dict(),
            "suggested_policy": str(suggested_policy),
            "policy_evidence": str(suggested_evidence),
        }, ensure_ascii=False, indent=2))
    else:
        print()
        print(render_summary(session))
        print(f"\n  suggested policy  {suggested_policy}")
        print(f"  policy evidence   {suggested_evidence}")
        print("  review both files before replacing drygate.policy.json")
    return int((session.verdict or {}).get("exit_code", 0))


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
    assertions: Optional[Path] = None
    if args.assertions:
        assertions = Path(args.assertions).expanduser()
        if not assertions.is_absolute():
            assertions = workspace / assertions
        assertions = assertions.resolve()
    else:
        automatic = workspace / "replaykit.assertions.json"
        if automatic.is_file():
            assertions = automatic.resolve()
    context_transcript: Optional[Path] = None
    if args.context_transcript:
        context_transcript = Path(args.context_transcript).expanduser()
        if not context_transcript.is_absolute():
            context_transcript = workspace / context_transcript
        context_transcript = context_transcript.resolve()
    requested_exit_codes = getattr(args, "allow_exit_code", None)
    allow_exit_codes = list(dict.fromkeys([0, *(requested_exit_codes or [])]))
    command = _split_command(getattr(args, "command", []) or [])
    do_observe = not args.no_observe
    return RunOptions(
        workspace=workspace,
        command=command,
        goal=args.goal or "",
        policy=policy,
        cassette=cassette,
        assertions=assertions,
        context_transcript=context_transcript,
        out_root=out_root,
        baseline=baseline,
        keep_workdir=bool(args.keep_workdir),
        copy_mode=str(args.copy_mode),
        strict_context=bool(args.strict_context),
        strict_coverage=bool(args.strict_coverage),
        context_cache=not bool(args.no_context_cache),
        do_context=not args.no_context,
        do_replay=not args.no_replay and cassette is not None,
        do_observe=do_observe,
        do_gate=do_observe and not args.no_gate,
        allow_exit_codes=allow_exit_codes,
        allow_exit_codes_explicit=bool(requested_exit_codes),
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


# ------------------------------------------------------------ artifact seal
def cmd_verify_artifacts(args: argparse.Namespace) -> int:
    workspace = Path(args.dir).expanduser().resolve()
    out_root = Path(args.out).expanduser()
    if not out_root.is_absolute():
        out_root = workspace / out_root
    session = Session.load(resolve_run(args.run, out_root))
    result = session.verify_artifacts()
    if args.json:
        print(json.dumps({"run": session.id, "directory": str(session.directory), **result},
                         ensure_ascii=False, indent=2))
    else:
        print(f"run {session.id}")
        print(f"status {result['status']}  checked={result['checked']}")
        for key in result["missing"]:
            print(f"missing      {key}")
        for item in result["mismatched"]:
            print(f"mismatched   {item['key']}  {item['reason']}")
        for key in result["unrecorded"]:
            print(f"unrecorded   {key}")
        if result.get("reason"):
            print(f"reason       {result['reason']}")
    status = result["status"]
    return 0 if status == "pass" else (1 if status in {"fail", "partial"} else 2)


# ---------------------------------------------------------------------- policy
def cmd_policy_suggest(args: argparse.Namespace) -> int:
    """Generate a conservative policy and a separate evidence document."""
    try:
        policy, evidence, plandiff, session = suggest_policy(Path(args.source))
    except SuggestionError as exc:
        _err(f"agentstack: {exc}")
        return 2
    output = Path(args.out).expanduser()
    evidence_output = (
        Path(args.evidence_out).expanduser()
        if args.evidence_out
        else output.with_suffix(".evidence.json")
    )
    try:
        policy_path, evidence_path = write_suggestions(
            policy,
            evidence,
            output=output,
            evidence_output=evidence_output,
        )
    except (OSError, SuggestionError) as exc:
        _err(f"agentstack: {exc}")
        return 2
    warnings = evidence.get("warnings") or []
    if args.json:
        print(json.dumps({
            "policy": str(policy_path),
            "evidence": str(evidence_path),
            "plandiff": str(plandiff),
            "session": str(session) if session else None,
            "warnings": warnings,
        }, ensure_ascii=False, indent=2))
    else:
        print(f"policy suggested: {policy_path}")
        print(f"evidence: {evidence_path}")
        for warning in warnings:
            print(f"warning: {warning}")
        print("review both files; this command never overwrites drygate.policy.json")
    return 0


# ---------------------------------------------------------------------- parser
def _add_run_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dir", "-C", default=".", help="被测工作区（默认当前目录）")
    parser.add_argument("--policy", default=None, help="策略文件（默认 <dir>/drygate.policy.json）")
    parser.add_argument("--cassette", default=None, help="cassette 路径；给了才做回放阶段")
    parser.add_argument(
        "--assertions", default=None,
        help="replaykit 断言文件；省略时自动使用 <dir>/replaykit.assertions.json",
    )
    parser.add_argument(
        "--allow-exit-code", action="append", type=int, default=None,
        help="允许的 agent 退出码，可重复；0 始终允许",
    )
    parser.add_argument(
        "--context-transcript", default=None,
        help="可选的 agent transcript；交给 ctx gate 做运行时 token/子 agent 审计",
    )
    parser.add_argument("--baseline", default=None, help="基线 plandiff（透传给 drygate check）")
    parser.add_argument("--goal", default="", help="这次任务的意图（写进 session）")
    parser.add_argument("--out", default=".agentstack",
                        help="run 目录（默认 <dir>/.agentstack；相对路径按 --dir 解析）")
    parser.add_argument("--keep-workdir", action="store_true", help="保留 drygate 的临时工作区")
    parser.add_argument(
        "--copy-mode",
        choices=("auto", "reflink", "copy"),
        default="auto",
        help="工作区复制策略：auto=优先 reflink 后回退；reflink=要求支持；copy=兼容路径",
    )
    parser.add_argument("--strict-context", action="store_true",
                        help="把上下文规则冲突也算失败（退出码 2）")
    parser.add_argument("--strict-coverage", action="store_true",
                        help="network_verified=false 时直接判失败（退出码 1）")
    parser.add_argument("--no-context-cache", action="store_true",
                        help="强制重扫 context 输入，不读取跨 run 的增量缓存")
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
        epilog="例：agentstack run --cassette cassettes/fail.json --goal '修 flaky 测试' -- python agent.py",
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
    init_parser.add_argument("--github-actions", action="store_true",
                             help="同时生成 SARIF、artifact 和 PR 评论工作流")
    init_parser.set_defaults(func=cmd_init)

    capture_parser = sub.add_parser("capture", help="录一次真实运行，产出 cassette（语言无关）")
    capture_parser.add_argument("--dir", "-C", default=".", help="工作区（默认当前目录）")
    capture_parser.add_argument("--out", default=None,
                                help="cassette 输出路径（默认 .agentstack/cassettes/<时间>.json）")
    capture_parser.add_argument("--goal", default="", help="这次运行的意图（写进 cassette）")
    capture_parser.add_argument("--no-verify", action="store_true", help="录完不立刻做离线验证")
    capture_parser.add_argument("command", nargs=argparse.REMAINDER, help="-- <要录的命令>")
    capture_parser.set_defaults(func=cmd_capture)

    baseline_parser = sub.add_parser(
        "baseline",
        help="观测一次 agent，生成保守策略建议与证据（不覆盖正式策略）",
    )
    baseline_parser.add_argument("--dir", "-C", default=".", help="被测工作区（默认当前目录）")
    baseline_parser.add_argument("--out", default=".agentstack",
                                 help="run 目录（默认 <dir>/.agentstack）")
    baseline_parser.add_argument("--goal", default="policy baseline", help="基线用途说明")
    baseline_parser.add_argument("--allow-host", action="append", default=[],
                                 help="baseline 期间允许网络观测的 host；可重复")
    baseline_parser.add_argument("--with-context", action="store_true",
                                 help="同时运行 context 编译（默认只观测 agent）")
    baseline_parser.add_argument("--strict-context", action="store_true",
                                 help="配合 --with-context，把规则冲突也算失败")
    baseline_parser.add_argument("--no-context-cache", action="store_true",
                                 help="配合 --with-context，强制重扫上下文")
    baseline_parser.add_argument("--keep-workdir", action="store_true",
                                 help="保留 drygate 临时工作区")
    baseline_parser.add_argument(
        "--copy-mode", choices=("auto", "reflink", "copy"), default="auto",
        help="工作区复制策略",
    )
    baseline_parser.add_argument("--json", action="store_true")
    baseline_parser.add_argument("--quiet", action="store_true")
    baseline_parser.add_argument("command", nargs=argparse.REMAINDER,
                                 help="-- <agent 命令>")
    baseline_parser.set_defaults(func=cmd_baseline)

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

    verify_artifacts_parser = sub.add_parser(
        "verify-artifacts", help="校验 run 目录里的产物是否与会话封条一致"
    )
    verify_artifacts_parser.add_argument("run", help="run id / 目录 / 前缀")
    verify_artifacts_parser.add_argument("--dir", "-C", default=".", help="工作区")
    verify_artifacts_parser.add_argument("--out", default=".agentstack", help="run 根目录")
    verify_artifacts_parser.add_argument("--json", action="store_true")
    verify_artifacts_parser.set_defaults(func=cmd_verify_artifacts)

    policy_parser = sub.add_parser("policy", help="策略辅助命令")
    policy_sub = policy_parser.add_subparsers(
        dest="policy_command", metavar="command", required=True
    )
    suggest_parser = policy_sub.add_parser(
        "suggest",
        help="从一次 run/plandiff 生成保守的最小权限策略和证据文件",
    )
    suggest_parser.add_argument("--from", dest="source", required=True,
                                help="run 目录，或 plandiff.json 文件")
    suggest_parser.add_argument("--out", default="drygate.policy.suggested.json",
                                help="建议策略输出，默认 drygate.policy.suggested.json")
    suggest_parser.add_argument("--evidence-out", default=None,
                                help="证据输出，默认与策略同名的 .evidence.json")
    suggest_parser.add_argument("--json", action="store_true")
    suggest_parser.set_defaults(func=cmd_policy_suggest)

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
