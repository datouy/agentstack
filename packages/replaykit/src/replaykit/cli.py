"""replaykit 命令行。

    replaykit record   --trace t.jsonl --out fail.cassette.json
    replaykit validate fail.cassette.json
    replaykit run      --cassette fail.cassette.json -- python agent.py
    replaykit diff     --a base.egress.jsonl --b head.egress.jsonl
    replaykit gate     --cassette fail.cassette.json --assertions re.json -- python agent.py
    replaykit bisect   --cassette fail.cassette.json --base v1.2 --head HEAD -- python agent.py
    replaykit fork     --from fail.cassette.json --out alt.json --model gpt-5
    replaykit init / doctor

约定：0 = 通过 / 一致 / 找到（看子命令），1 = 失败 / 分歧 / 未找到，2 = 用法或环境错误。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .bisect import list_candidates, run_bisect
from .capture import DEFAULT_UPSTREAM, capture
from .cassette import Cassette, CassetteError, build_cassette, load_cassette, save_cassette
from .diff import diff_runs
from .fork import describe_fork, fork_file, load_patch
from .gate import evaluate, load_assertions, render
from .importers import import_trace
from .runner import load_run_result, run_agent, write_run_artifacts
from .schema import CASSETTE_SCHEMA, write_jsonl
from .suite import discover, run_suite
from .view import cmd_view

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2


# --------------------------------------------------------------------------- #
# 输出小工具
# --------------------------------------------------------------------------- #
def _setup_console() -> None:
    """管道/CI 统一 UTF-8；交互终端保留本地编码（否则 Windows GBK 控制台会乱码）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            reconfigure = stream.reconfigure  # type: ignore[union-attr]
        except AttributeError:
            continue
        try:
            if stream.isatty():  # type: ignore[union-attr]
                reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _say(message: str = "") -> None:
    print(message, flush=True)


def _err(message: str = "") -> None:
    print(message, file=sys.stderr, flush=True)


# 这些异常属于「用户能自己修」的范畴：缺文件、路径写错、JSON 坏了、参数不成立。
# CLI 边界把它们收敛成一行 + 退出码 2，而不是把 traceback 甩到用户脸上。
_USER_ERRORS: tuple[type[BaseException], ...] = (
    CassetteError,          # ValueError 子类，cassette 数据/格式问题
    ValueError,             # 参数组合、JSON 解码
    FileNotFoundError,
    IsADirectoryError,
    NotADirectoryError,
    PermissionError,
)


def _describe_error(exc: BaseException) -> str:
    """把常见异常翻成一句用户能照着改的话。"""
    if isinstance(exc, FileNotFoundError):
        target = exc.filename or (exc.args[0] if exc.args else "")
        hint = ""
        if isinstance(target, str) and target.endswith((".json", ".jsonl")):
            hint = "（cassette / trace 路径写错了？先用 replaykit validate 检查）"
        return f"找不到文件: {target}{hint}"
    if isinstance(exc, PermissionError):
        target = exc.filename or (exc.args[0] if exc.args else "")
        return f"没有权限访问: {target}"
    if isinstance(exc, IsADirectoryError):
        return f"这是个目录，不是文件: {exc.filename or ''}"
    if isinstance(exc, json.JSONDecodeError):
        return f"JSON 解析失败: {exc.msg}（第 {exc.lineno} 行第 {exc.colno} 列）"
    text = str(exc).strip()
    return text or exc.__class__.__name__


def _split_command(cmd: Sequence[str]) -> list[str]:
    args = list(cmd)
    while args and args[0] == "--":
        args = args[1:]
    return args


def _write_text(path: str | Path | None, text: str) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text + ("\n" if not text.endswith("\n") else ""), encoding="utf-8")
    _say(f"[replaykit] 写入 {target}")


# --------------------------------------------------------------------------- #
# record
# --------------------------------------------------------------------------- #
def cmd_record(args: argparse.Namespace) -> int:
    events, importer = import_trace(args.trace, args.importer)
    relax = [r.strip() for r in (args.relax or "").split(",") if r.strip()]
    cassette = build_cassette(
        events,
        source_path=args.trace,
        importer=importer,
        goal=args.goal or "",
        relax=relax,
        compact=not args.no_compact,
    )
    path = save_cassette(cassette, args.out)
    metrics = cassette.metrics()
    _say(f"[record] importer={importer} interactions={len(cassette.interactions)} "
         f"tools={len(cassette.tool_calls)} cost=${cassette.total_cost:.4f}")
    _say(f"[record] cassette -> {path}  (id={cassette.data['id']}, "
         f"{metrics['kb']}KB, 压缩 {metrics['compacted']} 条, digest={cassette.data['digest']})")
    if args.json:
        _write_text(args.json, json.dumps(cassette.data, ensure_ascii=False, indent=2))
    return EXIT_OK


# --------------------------------------------------------------------------- #
# capture —— 真录制（语言无关）
# --------------------------------------------------------------------------- #
def cmd_capture(args: argparse.Namespace) -> int:
    command = _split_command(args.command)
    if not command:
        _say("[capture] 未给出命令：进入服务模式，Ctrl+C 结束并落盘")
    try:
        result = capture(
            command or None,
            args.out,
            upstream=args.upstream,
            goal=args.goal,
            cwd=args.cwd or None,
            timeout=args.timeout,
            compact=not args.no_compact,
        )
    except (RuntimeError, ValueError) as exc:
        _say(f"\n[capture] 失败: {exc}")
        return EXIT_USAGE
    _say("")
    _say(result.render_text())
    if command and result.exit_code != 0:
        _say(f"[capture] 注意：被录的命令退出码 {result.exit_code}"
             f"（失败运行恰恰是你要录的那种）")
    if args.verify:
        _say("[capture] 验证：立刻用这份 cassette 离线回放一次")
        cassette = load_cassette(result.out)
        run = run_agent(
            cassette, command, cwd=args.cwd or None, strict=True,
            run_dir=Path(args.out).parent / ".replaykit" / "capture-verify",
        )
        _say(f"[capture] matched={run.matched} unmatched={len(run.unmatched)} "
             f"blocked_egress={len(run.blocked)}")
        if run.unmatched:
            _say("[capture] ⚠ 回放没有 100% 命中，说明有请求没经过代理（写死 base_url？）")
            return EXIT_FAIL
    return EXIT_OK


# --------------------------------------------------------------------------- #
# compact
# --------------------------------------------------------------------------- #
def cmd_compact(args: argparse.Namespace) -> int:
    try:
        cassette = load_cassette(args.src)
    except (CassetteError, FileNotFoundError) as exc:
        _say(f"[compact] 无法加载: {exc}")
        return EXIT_USAGE
    before = cassette.metrics()
    saved = cassette.compact()
    cassette.data["compaction"] = {"mode": "messages-prefix", "saved_bytes": saved}
    cassette.sealed()
    dest = Path(args.out or args.src)
    save_cassette(cassette, dest)
    after = cassette.metrics()
    _say(f"[compact] {args.src} -> {dest}")
    _say(f"[compact] {before['kb']}KB -> {after['kb']}KB "
         f"(折叠 {after['compacted']} 条 interaction，省 {saved / 1024:.1f}KB)")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# validate
# --------------------------------------------------------------------------- #
def cmd_validate(args: argparse.Namespace) -> int:
    failures = 0
    for raw in args.cassettes:
        try:
            cassette = load_cassette(raw)
        except CassetteError as exc:
            failures += 1
            _say(f"[validate] FAIL {raw}\n  {exc}")
            continue
        _say(
            f"[validate] ok   {raw}  schema={cassette.data.get('schema')} "
            f"interactions={len(cassette.interactions)} digest={cassette.data.get('digest')}"
        )
        fork_note = describe_fork(cassette)
        if fork_note:
            _say(f"[validate]      {fork_note}")
    return EXIT_OK if failures == 0 else EXIT_FAIL


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def cmd_run(args: argparse.Namespace) -> int:
    command = _split_command(args.command)
    if not command:
        _say("[run] 需要一个命令: replaykit run --cassette c.json -- python agent.py")
        return EXIT_USAGE
    try:
        cassette = load_cassette(args.cassette)
    except CassetteError as exc:
        _say(f"[run] cassette 无法加载:\n{exc}")
        return EXIT_USAGE
    _say(f"[run] cassette {cassette.data.get('id')} interactions={len(cassette.interactions)} "
         f"goal={cassette.goal or '-'}")
    result = run_agent(
        cassette,
        command,
        cwd=args.cwd,
        strict=not args.no_strict,
        timeout=args.timeout,
        isolate=args.isolate,
        run_dir=args.out or None,
        chunk_delay_ms=args.chunk_delay_ms,
    )
    _say(f"[run] offline server 127.0.0.1 (strict={not args.no_strict}) · 无外网 · $0")
    _say(f"[run] exit={result.exit_code} served={result.served} matched={result.matched} "
         f"unmatched={len(result.unmatched)} blocked_egress={len(result.blocked)} "
         f"dur={result.duration_ms:.0f}ms")
    if result.stdout.strip():
        _say("[run] --- agent stdout (tail) ---")
        for line in result.stdout.strip().splitlines()[-12:]:
            _say("  " + line)
    if result.stderr.strip():
        _say("[run] --- agent stderr (tail) ---")
        for line in result.stderr.strip().splitlines()[-8:]:
            _say("  " + line)
    if result.unmatched:
        _say("[run] ⚠ 有请求没命中 cassette：prompt 或工具 schema 变了，"
             "用 `replaykit diff` 对齐语义再看")
        for item in result.unmatched[:3]:
            model = (item.get("body") or {}).get("model", "?")
            _say(f"       未命中 model={model} path={item.get('path')}")
    artifacts = write_run_artifacts(result, Path(args.out or result.run_dir) / "artifacts")
    _say(f"[run] artifacts -> {artifacts} (egress.jsonl / run.json / stdout.log)")
    if args.egress:
        shutil.copy2(result.egress_path, args.egress)
        _say(f"[run] egress -> {args.egress}")
    if args.json:
        _write_text(args.json, json.dumps(result.run_json, ensure_ascii=False, indent=2))
    if result.unmatched or result.exit_code not in {0}:
        return EXIT_FAIL
    return EXIT_OK


# --------------------------------------------------------------------------- #
# diff
# --------------------------------------------------------------------------- #
def cmd_diff(args: argparse.Namespace) -> int:
    try:
        result = diff_runs(args.a, args.b)
    except FileNotFoundError as exc:
        _say(f"[diff] 文件不存在: {exc}")
        return EXIT_USAGE
    if args.format == "json":
        text = json.dumps(result.to_dict(), ensure_ascii=False, indent=2)
    elif args.format == "markdown":
        text = result.render_markdown(f"{Path(args.a).name} vs {Path(args.b).name}")
    else:
        text = result.render_text()
    _say(text)
    _write_text(args.out, text)
    return result.exit_code


# --------------------------------------------------------------------------- #
# gate
# --------------------------------------------------------------------------- #
def cmd_gate(args: argparse.Namespace) -> int:
    command = _split_command(args.command)
    targets: list[Path] = []
    if args.suite:
        targets.extend(discover(args.suite))
    for item in args.cassette or []:
        targets.append(Path(item))
    if not targets:
        _say("[gate] 需要 --cassette 或 --suite")
        return EXIT_USAGE

    # 多条 cassette（或显式 --suite）→ 套件模式：一次跑完、一次出报告、一个退出码
    if args.suite or len(targets) > 1:
        if args.run_dir:
            _say("[gate] --run-dir 只能审计单条 cassette，不能用于 suite")
            return EXIT_USAGE
        if not command:
            _say("[gate] suite 模式需要一个 agent 命令: replaykit gate --suite dir -- python agent.py")
            return EXIT_USAGE
        suite = run_suite(
            targets,
            command,
            assertions=args.assertions or None,
            cwd=args.cwd or None,
            strict=not args.no_strict,
            timeout=args.timeout,
            baseline_dir=args.baseline_dir or None,
            isolate=args.isolate,
            work_root=args.out_dir or None,
        )
        text = suite.render(args.format)
        _say(text)
        _write_text(args.out, text)
        return suite.exit_code

    try:
        cassette = load_cassette(targets[0])
        assertions = load_assertions(args.assertions or None)
    except (CassetteError, ValueError, json.JSONDecodeError) as exc:
        _say(f"[gate] 输入有问题:\n{exc}")
        return EXIT_USAGE
    if args.baseline:
        assertions["baseline"] = args.baseline
    if args.max_steps:
        assertions["max_steps"] = args.max_steps
    if args.allow_exit_code:
        assertions["allow_exit_codes"] = [int(item) for item in args.allow_exit_code]

    if args.run_dir:
        if command:
            _say("[gate] --run-dir 与 agent 命令不能同时给出（不会重跑 agent）")
            return EXIT_USAGE
        try:
            result = load_run_result(args.run_dir)
        except (OSError, ValueError) as exc:
            _say(f"[gate] 运行产物有问题:\n{exc}")
            return EXIT_USAGE
        repro = f"replaykit gate --cassette {targets[0]} --run-dir {args.run_dir}"
    else:
        if not command:
            _say("[gate] 需要 agent 命令: replaykit gate --cassette c.json -- python agent.py")
            return EXIT_USAGE
        result = run_agent(
            cassette,
            command,
            cwd=args.cwd,
            strict=not args.no_strict,
            timeout=args.timeout,
            isolate=args.isolate,
            run_dir=args.out_dir or None,
        )
        repro = f"replaykit run --cassette {targets[0]} -- " + " ".join(command)
    gate_result = evaluate(result, cassette, assertions, repro=repro)
    text = render(gate_result, args.format)
    _say(text)
    _write_text(args.out, text)
    if not args.run_dir:
        artifacts = write_run_artifacts(
            result, Path(args.out_dir or result.run_dir) / "artifacts"
        )
        if args.format in {"text", "markdown", "md", "pr"}:
            _say(f"[gate] artifacts -> {artifacts}")
    return gate_result.exit_code


# --------------------------------------------------------------------------- #
# bisect
# --------------------------------------------------------------------------- #
def cmd_bisect(args: argparse.Namespace) -> int:
    command = _split_command(args.command)
    if not command:
        _say("[bisect] 需要一个 agent 命令: replaykit bisect --cassette c.json "
             "--base v1.2 --head HEAD -- python agent.py")
        return EXIT_USAGE
    try:
        result = run_bisect(
            args.cassette,
            command,
            base=args.base,
            head=args.head,
            repo=args.repo,
            assertions=args.assertions,
            strict=not args.no_strict,
            timeout=args.timeout,
            isolated=not args.in_place,
            keep_clone=args.keep,
            run_root=args.out_dir,
        )
    except (RuntimeError, FileNotFoundError, ValueError) as exc:
        _say(f"[bisect] 无法执行:\n{exc}")
        return EXIT_USAGE
    if args.format == "json":
        text = json.dumps(result.to_dict(), ensure_ascii=False, indent=2)
    else:
        text = result.render_text()
    _say(text)
    _write_text(args.json, text)
    return EXIT_OK if result.found else EXIT_FAIL


# --------------------------------------------------------------------------- #
# fork
# --------------------------------------------------------------------------- #
def cmd_fork(args: argparse.Namespace) -> int:
    patches = {}
    if args.patch_step:
        if not args.patch_file:
            _say("[fork] --patch-step 需要配合 --patch-file")
            return EXIT_USAGE
        patches[int(args.patch_step)] = load_patch(args.patch_file)
    system_prompt = args.system_prompt
    if args.system_prompt_file:
        system_prompt = Path(args.system_prompt_file).read_text(encoding="utf-8")
    try:
        path = fork_file(
            args.src,
            args.out,
            model=args.model,
            system_prompt=system_prompt,
            drop_steps=[int(x) for x in args.drop_step],
            patches=patches,
            note=args.note,
        )
    except (CassetteError, ValueError) as exc:
        _say(f"[fork] 失败:\n{exc}")
        return EXIT_USAGE
    _say(f"[fork] 新 cassette -> {path}")
    _say(f"[fork] {describe_fork(load_cassette(path))}")
    if args.model:
        _say("[fork] match.relax 已加入 model：原 cassette 的请求仍然命中，"
             "于是「换模型」是一个单变量实验")
    return EXIT_OK


# --------------------------------------------------------------------------- #
# init / doctor
# --------------------------------------------------------------------------- #
INIT_ASSERTIONS = {
    "max_steps": 12,
    "max_tool_calls": 8,
    "max_cost_usd": 0.05,
    "max_unmatched": 0,
    "max_blocked_egress": 0,
    "must_call": [],
    "must_not_call": ["rm_rf"],
    "must_not_write": ["**/*.pem", "**/.env"],
    "allow_exit_codes": [0],
    "baseline": "",
    "max_divergence_seq": 0,
    "require_offline": True,
}

INIT_WORKFLOW = """name: replaykit

on:
  pull_request:
  workflow_dispatch:

jobs:
  replay:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - name: 安装 replaykit
        run: pip install -e .
      - name: 校验 cassette 完整性
        run: replaykit validate cassettes/*.cassette.json
      - name: 离线回放 + 断言门禁
        run: |
          replaykit gate \\
            --cassette cassettes/prod-fail.cassette.json \\
            --assertions replaykit.assertions.json \\
            --format markdown \\
            --out gate.md \\
            -- python -m your_agent
      - name: 上传运行产物
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: replaykit-run
          path: .replaykit/
"""


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    assertions = root / "replaykit.assertions.json"
    workflow = root / ".github" / "workflows" / "replaykit.yml"
    created = []
    if assertions.exists() and not args.force:
        _say(f"[init] {assertions} 已存在（--force 覆盖）")
    else:
        assertions.write_text(json.dumps(INIT_ASSERTIONS, indent=2, ensure_ascii=False) + "\n",
                              encoding="utf-8")
        created.append(assertions)
    if workflow.exists() and not args.force:
        _say(f"[init] {workflow} 已存在（--force 覆盖）")
    else:
        workflow.parent.mkdir(parents=True, exist_ok=True)
        workflow.write_text(INIT_WORKFLOW, encoding="utf-8")
        created.append(workflow)
    for path in created:
        _say(f"[init] 写入 {path}")
    _say(
        "[init] 下一步：\n"
        "  1) replaykit record --trace <你的 trace.jsonl> --out cassettes/prod-fail.cassette.json\n"
        "  2) replaykit run  --cassette cassettes/prod-fail.cassette.json -- python -m your_agent\n"
        "  3) replaykit gate --cassette cassettes/prod-fail.cassette.json "
        "--assertions replaykit.assertions.json -- python -m your_agent"
    )
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []
    checks.append(("python>=3.10", sys.version_info >= (3, 10), sys.version.split()[0]))
    git = shutil.which("git")
    checks.append(("git", bool(git), git or "未找到（bisect 不可用）"))
    checks.append(("platform", True, f"{platform.system()} {platform.release()}"))
    try:
        import socket

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        checks.append(("loopback bind", True, f"127.0.0.1:{port}"))
    except OSError as exc:
        checks.append(("loopback bind", False, str(exc)))
    checks.append(("cassette schema", True, CASSETTE_SCHEMA))
    checks.append(("version", True, __version__))
    ok = all(passed for _, passed, _ in checks)
    for name, passed, detail in checks:
        _say(f"  [{'ok  ' if passed else 'FAIL'}] {name:<16} {detail}")
    _say("")
    _say("[doctor] 结论: " + ("环境可用，可以直接跑离线回放" if ok else "有阻塞项，见上"))
    return EXIT_OK if ok else EXIT_FAIL


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="replaykit",
        description="VCR for coding agents：录制失败 trace → 离线回放 → 语义 diff → git bisect → CI 门禁",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="零账号、零后端、cassette 进 git。例：replaykit run --cassette fail.json -- python agent.py",
    )
    parser.add_argument("--version", action="version", version=f"replaykit {__version__}")
    parser.add_argument("--debug", action="store_true",
                        help="出错时打印完整 traceback（默认只给一行可操作的错误）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # record
    p = sub.add_parser("record", help="把 trace 录成 cassette")
    p.add_argument("--trace", required=True, help="trace 文件（JSONL / OTLP JSON / 平台导出）")
    p.add_argument("--out", required=True, help="输出的 cassette 路径")
    p.add_argument("--importer", default="auto",
                   choices=["auto", "native", "otel", "otel-genai", "openinference",
                            "langfuse", "langsmith"])
    p.add_argument("--goal", default="", help="这次运行的意图（写进 cassette，便于 review）")
    p.add_argument("--relax", default="", help="匹配时忽略的维度，逗号分隔（如 model）")
    p.add_argument("--no-compact", action="store_true",
                   help="不折叠重复的 messages 前缀（cassette 会大很多）")
    p.add_argument("--json", default="", help="额外把 cassette 原始 JSON 写到这里")
    p.set_defaults(func=cmd_record)

    # capture
    p = sub.add_parser("capture", help="起录制代理，跑一次真实命令并录成 cassette（语言无关）")
    p.add_argument("--out", required=True, help="输出的 cassette 路径")
    p.add_argument("--upstream", default=DEFAULT_UPSTREAM,
                   help=f"真实 provider 地址（默认 {DEFAULT_UPSTREAM}）")
    p.add_argument("--goal", default="")
    p.add_argument("--cwd", default="")
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--no-compact", action="store_true")
    p.add_argument("--verify", action="store_true",
                   help="录完立刻离线回放一次，确认 100% 命中")
    p.add_argument("command", nargs=argparse.REMAINDER,
                   help="-- <要录制的命令>；省略则进入服务模式直到 Ctrl+C")
    p.set_defaults(func=cmd_capture)

    # compact
    p = sub.add_parser("compact", help="折叠重复的 messages 前缀，缩小 cassette")
    p.add_argument("--in", dest="src", required=True)
    p.add_argument("--out", default="", help="输出路径（默认原地重写）")
    p.set_defaults(func=cmd_compact)

    # validate
    p = sub.add_parser("validate", help="校验 cassette 完整性与格式")
    p.add_argument("cassettes", nargs="+")
    p.set_defaults(func=cmd_validate)

    # run
    p = sub.add_parser("run", help="离线回放一次 agent 运行")
    p.add_argument("--cassette", required=True)
    p.add_argument("--out", default="", help="运行产物目录（默认 .replaykit/run-<时间戳>）")
    p.add_argument("--egress", default="", help="额外把 egress.jsonl 复制到这里")
    p.add_argument("--json", default="", help="把 run.json 写到指定路径")
    p.add_argument("--cwd", default="", help="agent 的工作目录")
    p.add_argument(
        "--isolate",
        action="store_true",
        help="把工作区复制到临时目录再跑（拒绝符号链接，避免写到副本外）",
    )
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--no-strict", action="store_true", help="未命中的请求返回 404 而不是 409")
    p.add_argument("--chunk-delay-ms", type=float, default=0.0,
                   help="每个 SSE chunk 之间的延迟（测试超时/背压时用）")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- <agent 命令>")
    p.set_defaults(func=cmd_run)

    # diff
    p = sub.add_parser("diff", help="事件级语义 diff")
    p.add_argument("--a", required=True, help="基线（trace 或 egress.jsonl）")
    p.add_argument("--b", required=True, help="候选")
    p.add_argument("--format", default="text", choices=["text", "json", "markdown"])
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_diff)

    # gate
    p = sub.add_parser("gate", help="跑断言并输出 CI 报告")
    p.add_argument("--cassette", action="append", default=[],
                   help="cassette 路径，可重复（≥2 条自动进入套件模式）")
    p.add_argument("--suite", default="", help="目录：跑里面所有 *.cassette.json")
    p.add_argument("--assertions", default="", help="断言 JSON（省略则用默认）")
    p.add_argument("--baseline", default="", help="基线 egress.jsonl（覆盖断言文件里的 baseline）")
    p.add_argument("--baseline-dir", default="",
                   help="套件模式：按 cassette 名找 <name>.egress.jsonl 作为基线")
    p.add_argument("--max-steps", type=int, default=0)
    p.add_argument("--allow-exit-code", action="append", type=int, default=None,
                   help="允许的 agent 退出码，可重复；覆盖断言文件中的 allow_exit_codes")
    p.add_argument("--format", default="text",
                   choices=["text", "markdown", "md", "pr", "junit", "sarif", "json"])
    p.add_argument("--out", default="", help="报告输出路径")
    p.add_argument("--out-dir", default="", help="运行产物目录")
    p.add_argument("--run-dir", default="",
                   help="审计已保存的 run.json/egress.jsonl，不再启动 agent")
    p.add_argument("--cwd", default="")
    p.add_argument("--isolate", action="store_true")
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--no-strict", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gate)

    # bisect
    p = sub.add_parser("bisect", help="二分出引入回归的 commit")
    p.add_argument("--cassette", required=True)
    p.add_argument("--base", required=True, help="已知 good 的 ref/commit")
    p.add_argument("--head", default="HEAD", help="已知 bad 的 ref/commit")
    p.add_argument("--repo", default=".", help="仓库路径")
    p.add_argument("--assertions", default="")
    p.add_argument("--in-place", action="store_true",
                   help="在当前仓库里 bisect（会对工作区做 checkout，要求干净）")
    p.add_argument("--keep", action="store_true", help="保留临时克隆以便复查")
    p.add_argument("--out-dir", default="")
    p.add_argument("--json", default="")
    p.add_argument("--format", default="text", choices=["text", "json"])
    p.add_argument("--timeout", type=float, default=900.0)
    p.add_argument("--no-strict", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_bisect)

    # fork
    p = sub.add_parser("fork", help="反事实：只改一个变量重跑")
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--model", default="", help="替换模型名（同时放宽匹配，使旧响应仍然命中）")
    p.add_argument("--system-prompt", default="", help="替换 system prompt")
    p.add_argument("--system-prompt-file", default="")
    p.add_argument("--drop-step", action="append", default=[], type=int)
    p.add_argument("--patch-step", type=int, default=0)
    p.add_argument("--patch-file", default="", help="JSON 对象，深度合并进该步的 response.body")
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_fork)

    # init
    p = sub.add_parser("init", help="写入断言模板与 GitHub Action")
    p.add_argument("--dir", default=".")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    # doctor
    p = sub.add_parser("doctor", help="环境自检")
    p.set_defaults(func=cmd_doctor)

    # view
    p = sub.add_parser("view", help="本地可视化查看器（只读、一次性进程、零依赖）")
    p.add_argument("--cassette", default="", help="看一份 cassette")
    p.add_argument("--egress", default="", help="看一次运行的 egress.jsonl")
    p.add_argument("--a", default="", help="diff 模式：基线")
    p.add_argument("--b", default="", help="diff 模式：候选")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0, help="0 = 随机端口")
    p.add_argument("--open", action="store_true", help="自动打开浏览器")
    p.set_defaults(func=cmd_view)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _setup_console()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    debug = bool(getattr(args, "debug", False))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        _say("\n[replaykit] 中断")
        return 130
    except _USER_ERRORS as exc:
        # 可预期的用户错误：缺文件、JSON 坏了、参数组合不成立 —— 一行话说清楚，
        # 不把 traceback 甩到用户脸上（--debug 时才原样抛出）。
        if debug:
            raise
        _err(f"[replaykit] {_describe_error(exc)}")
        return EXIT_USAGE
    except Exception as exc:  # noqa: BLE001 - 最后一道边界，避免裸 traceback
        if debug:
            raise
        _err(f"[replaykit] 内部错误: {exc.__class__.__name__}: {exc}")
        _err("[replaykit] 加 --debug 可看完整 traceback；若确认是 bug，请附上 run.json 提 issue")
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
