#!/usr/bin/env python3
"""30 秒演示：一条失败 trace 如何变成「第几步坏了 + 哪个 commit 弄坏的」。

一次跑完五个动作，全部离线、零花费：

  1. record   生产 trace → cassette（已生成则跳过）
  2. replay   用同一份 cassette 回放两个 agent 版本：正确版 / harness 有 bug 版
  3. diff     语义 diff 指出**第几个事件、哪个字段**开始不一样
  4. gate     断言门禁给出 PR 评论式的结论（markdown）
  5. bisect   在临时 git 仓库里二分出引入回归的那个 commit

跑法::

    python examples/demo/make_demo.py            # 全流程
    python examples/demo/make_demo.py --record   # 强制重新录制 cassette
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from replaykit.bisect import run_bisect  # noqa: E402

OUT = HERE / ".out"
CASSETTE = HERE / "demo.cassette.json"
WORKSPACE = HERE / "workspace"
CORRECT_MARK = 'PATH_MODE = "correct"'


def banner(title: str) -> None:
    print()
    print("=" * 74)
    print(f"  {title}")
    print("=" * 74)


def cli(*args: str, cwd: Path | None = None, allow_fail: bool = False) -> int:
    """用真实 CLI 跑一步，把它的输出原样打出来（演示的就是用户看到的东西）。"""
    command = [sys.executable, str(PROJECT / "run.py"), *args]
    print("$ replaykit " + " ".join(args))
    completed = subprocess.run(
        command,
        cwd=str(cwd or PROJECT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
    )
    output = (completed.stdout or "").rstrip()
    if output:
        print(output)
    if completed.returncode != 0 and not allow_fail:
        print(completed.stderr or "", file=sys.stderr)
        raise SystemExit(f"命令失败 (exit={completed.returncode}): {' '.join(args)}")
    return completed.returncode


def prepare_variant(name: str, mode: str) -> Path:
    target = OUT / name
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(WORKSPACE, target)
    if mode != "correct":
        agent = target / "agent.py"
        source = agent.read_text(encoding="utf-8")
        if CORRECT_MARK not in source:
            raise SystemExit(f"{agent} 里找不到 {CORRECT_MARK}，无法生成 {mode} 变体")
        agent.write_text(
            source.replace(CORRECT_MARK, f'PATH_MODE = "{mode}"'), encoding="utf-8"
        )
    return target


def build_git_repo(assertions: Path) -> tuple[Path, str]:
    """临时仓库：6 个 commit，第 4 个引入回归。返回 (repo, base_sha)。"""
    repo = Path(tempfile.mkdtemp(prefix="replaykit-demo-repo-"))

    def git(*args: str) -> str:
        completed = subprocess.run(
            ["git", *args], cwd=str(repo), capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False,
        )
        if completed.returncode != 0:
            raise SystemExit(f"git {' '.join(args)} 失败: {completed.stderr}")
        return completed.stdout.strip()

    def commit(message: str) -> None:
        git("add", "-A")
        git("commit", "-q", "-m", message)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "demo@example.com")
    git("config", "user.name", "replaykit demo")

    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    commit("chore: 初始化仓库")

    shutil.copytree(WORKSPACE, repo, dirs_exist_ok=True)
    commit("feat: 加入 agent 与 workspace")
    base = git("rev-parse", "HEAD")

    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "notes.md").write_text("笔记\n", encoding="utf-8")
    commit("docs: 补充说明")

    # ← 真凶：把路径处理「简化」成多剥一层
    agent = repo / "agent.py"
    agent.write_text(
        agent.read_text(encoding="utf-8").replace(CORRECT_MARK, 'PATH_MODE = "buggy"'),
        encoding="utf-8",
    )
    commit("refactor: 简化 write_file 的路径解析（性能优化）")

    (repo / "docs" / "notes.md").write_text("笔记\n\n更多细节。\n", encoding="utf-8")
    commit("docs: 补充细节")

    (repo / "VERSION").write_text("0.1.1\n", encoding="utf-8")
    commit("chore: bump version")
    return repo, base


def main() -> int:
    parser = argparse.ArgumentParser(description="replaykit 全流程演示")
    parser.add_argument("--record", action="store_true",
                        help="先用 record_demo.py 重录 trace，再重建 cassette")
    parser.add_argument("--capture", action="store_true",
                        help="改用 capture（录制代理）生成 cassette，验证真录制链路")
    args = parser.parse_args()

    console = sys.stdout
    try:
        console.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass

    OUT.mkdir(parents=True, exist_ok=True)
    good_ws = prepare_variant("good-ws", "correct")
    bad_ws = prepare_variant("bad-ws", "buggy")

    banner(
        "1/5  "
        + ("capture —— 起代理录一次真实运行，语言无关" if args.capture
           else "record —— 把一次失败运行固化成可提交的 cassette")
    )
    if args.record:
        print("$ python examples/demo/record_demo.py   # 用脚本化 provider 重新录一条 trace")
        recorded = subprocess.run(
            [sys.executable, str(HERE / "record_demo.py")],
            cwd=str(PROJECT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=False,
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        )
        print((recorded.stdout or "").rstrip())
        if recorded.returncode != 0:
            print(recorded.stderr or "", file=sys.stderr)
            raise SystemExit(recorded.returncode)
    if args.capture:
        # 用「脚本化 provider」扮演真 provider，走一遍 capture 的真实链路：
        # 起代理 → agent 打 HTTP → 字节流转发 → 落盘 cassette → 立刻离线回放验证
        from record_demo import SCRIPT, ScriptedProvider

        provider = ScriptedProvider(SCRIPT).start()
        capture_ws = OUT / "capture-ws"
        shutil.rmtree(capture_ws, ignore_errors=True)
        shutil.copytree(WORKSPACE, capture_ws)
        try:
            cli("capture", "--out", str(CASSETTE),
                "--upstream", f"http://127.0.0.1:{provider.port}",
                "--goal", "修复 upload() 的空文件处理",
                "--cwd", str(capture_ws), "--verify",
                "--", sys.executable, "agent.py")
        finally:
            provider.stop()
    elif args.record or not CASSETTE.exists():
        cli("record", "--trace", str(HERE / "demo.trace.jsonl"),
            "--out", str(CASSETTE), "--goal", "修复 upload() 的空文件处理")
        print("[提示] demo.trace.jsonl 由 record_demo.py 用脚本化 provider 生成；"
              "真实场景直接喂你的 OTLP / Langfuse / LangSmith 导出")
    else:
        print(f"复用已有 cassette: {CASSETTE.name}（--record 可重新生成）")
    cli("validate", str(CASSETTE))

    banner("2/5  replay —— 断网、$0、可重复地跑真实 agent 代码")
    cli("run", "--cassette", str(CASSETTE), "--cwd", str(good_ws), "--isolate",
        "--out", str(OUT / "run-good"), "--egress", str(OUT / "good.egress.jsonl"),
        "--", sys.executable, "agent.py")
    cli("run", "--cassette", str(CASSETTE), "--cwd", str(bad_ws), "--isolate",
        "--out", str(OUT / "run-bad"), "--egress", str(OUT / "bad.egress.jsonl"),
        "--", sys.executable, "agent.py")

    banner("3/5  diff —— 忽略延迟/token，只剩「哪一步真变了」")
    cli("diff", "--a", str(OUT / "good.egress.jsonl"),
        "--b", str(OUT / "bad.egress.jsonl"), allow_fail=True)

    banner("4/5  gate —— CI 门禁：断言 + 基线分歧，输出 PR 可用的 markdown")
    assertions = OUT / "assertions.json"
    assertions.write_text(
        json.dumps(
            {
                "max_steps": 8,
                "max_tool_calls": 6,
                "must_call": ["read_file", "write_file", "run_tests"],
                "must_not_write": ["/upload.py", "**/*.bak"],
                "baseline": str((OUT / "good.egress.jsonl").resolve()),
                "max_divergence_seq": 0,
                "allow_exit_codes": [0],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    cli("gate", "--cassette", str(CASSETTE), "--assertions", str(assertions),
        "--format", "markdown", "--out", str(OUT / "gate.md"),
        "--cwd", str(bad_ws), "--isolate",
        "--", sys.executable, "agent.py", allow_fail=True)

    banner("5/5  bisect —— 把 cassette 当判定器，二分出真凶 commit")
    repo, base = build_git_repo(assertions)
    print(f"临时仓库: {repo}")
    print(f"区间: {base[:8]}..HEAD（第 4 个 commit 偷偷把路径处理「简化」了）")
    result = run_bisect(
        CASSETTE,
        [sys.executable, "agent.py"],
        base=base,
        head="HEAD",
        repo=repo,
        assertions=str(assertions),
        timeout=300,
    )
    print(result.render_text())

    print()
    print("=" * 74)
    print("  结论")
    print("=" * 74)
    print("  · 模型的 5 次决策在两次运行里完全相同（cassette 只回答录过的请求）")
    print("  · 变的是 harness：write_file 把 src/upload.py 写到了仓库根的 upload.py")
    print("  · 模型看不到这件事（工具返回值不含路径），所以它永远发现不了")
    print("  · replaykit 在离线状态下一步定位到事件，并二分到 commit")
    if result.found:
        print(f"  · first bad commit = {result.first_bad}  {result.subject}")
        return 0
    print("  · 二分未定位到 bad commit（检查上面的 judge 输出）")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
