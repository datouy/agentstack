"""测试脚手架：把 ``src`` 放进 sys.path，并提供"假工具"。

编排层的测试不该依赖三个真包（那会让单元测试跑几秒、还依赖 Node/临时目录）。
这里造三个只认 argv 的假工具，行为固定在 ``make_fake_packages()`` 里。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

FAKE_MAIN = '''\
"""假工具：只为编排层测试服务，不实现任何真逻辑。"""

import json
import sys
from pathlib import Path

TOOL = __package__
argv = sys.argv[1:]


def opt(name, default=None):
    if name in argv:
        index = argv.index(name)
        if index + 1 < len(argv):
            return argv[index + 1]
    return default


def write(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


if argv and argv[0] in ("--version", "-V"):
    print(f"{TOOL} 9.9.9")
    sys.exit(0)

command = argv[0] if argv else ""

if TOOL == "ctxplane" and command == "build":
    out = opt("--out")
    payload = {"stats": {"entries": 3, "total_tokens_est": 120},
               "budget": {"max_context_tokens": 100}}
    if out:
        write(out, json.dumps(payload))
    print(json.dumps(payload))
    sys.exit(0)

if TOOL == "ctxplane" and command == "lint":
    findings = [
        {"code": "CONFLICT_DIRECTIVE", "severity": "error", "path": "AGENTS.md", "line": 3,
         "message": "tabs vs spaces", "evidence": "…", "suggestion": "留一个"},
        {"code": "VAGUE_RULE", "severity": "warning", "path": "CLAUDE.md", "line": 7,
         "message": "follow best practices", "evidence": "…", "suggestion": "写具体"},
    ]
    print(json.dumps({"schema": "ctxplane/lint/v1", "counts": {"error": 1, "warning": 1},
                      "by_code": {"CONFLICT_DIRECTIVE": 1, "VAGUE_RULE": 1},
                      "findings": findings}))
    sys.exit(1)

if TOOL == "replaykit" and command == "run":
    out = Path(opt("--out") or ".replaykit")
    out.mkdir(parents=True, exist_ok=True)
    import os
    unmatched = int(os.environ.get("FAKE_UNMATCHED") or 0)
    payload = {"schema": "replaykit/run@1", "exit_code": 0, "duration_ms": 12,
               "blocked_egress": [], "server": {"served": 2, "matched": 2 - unmatched,
                                                "unmatched": unmatched}}
    (out / "run.json").write_text(json.dumps(payload), encoding="utf-8")
    (out / "egress.jsonl").write_text("", encoding="utf-8")
    print("[run] fake")
    sys.exit(0)

if TOOL == "replaykit" and command == "capture":
    out = opt("--out") or "capture.json"
    write(out, '{"schema": "replaykit/cassette@2", "interactions": []}')
    print(f"[capture] -> {out}")
    sys.exit(0)

if TOOL == "drygate" and command == "init":
    import os
    target = Path(opt("--dir") or ".")
    policy = target / "drygate.policy.json"
    ignore = target / ".drygateignore"
    target.mkdir(parents=True, exist_ok=True)
    if policy.exists():
        print(f"drygate: {policy} already exists, refusing to overwrite", file=sys.stderr)
        sys.exit(2)
    policy.write_text('{"version": 1, "allow_write": ["**"]}', encoding="utf-8")
    ignore.write_text(".git/\\n", encoding="utf-8")
    print(f"created {policy}")
    print(f"created {ignore}")
    sys.exit(0)

if TOOL == "drygate" and command == "run":
    out = opt("--json-out")
    payload = {
        "schema": "drygate/plandiff@1",
        "run": {"id": "fake-run", "workdir_mode": opt("--workdir") or "copy", "argv": ["python", "agent.py"]},
        "files": {"added": [{"path": "a.txt"}], "modified": [{"path": "b.txt"}], "deleted": []},
        "network": [], "commands": [{"argv": ["git", "push"]}], "tools": [],
        "cost": {"files_changed": 2, "diff_lines": 5, "commands": 1, "network_calls": 1, "tool_calls": 0},
        "observations": {"limits": [], "coverage": {"network_verified": False,
                                                    "unobserved_runtimes": ["node"]}},
    }
    if out:
        write(out, json.dumps(payload))
    print("plandiff written: " + str(out))
    sys.exit(0)

if TOOL == "drygate" and command == "check":
    import os
    failed = os.environ.get("FAKE_FAIL") == "1"
    fmt = opt("--format") or "markdown"
    out = opt("--out")
    violations = ([{"code": "W002", "severity": "error", "subject": ".github/x.yml"}] if failed else [])
    if fmt == "json":
        print(json.dumps({"schema": "drygate/verdict@1",
                          "conclusion": "fail" if failed else "pass",
                          "summary": {}, "violations": violations}))
    else:
        text = f"# {fmt} fake verdict\\n"
        if out:
            write(out, text)
        else:
            print(text)
    sys.exit(1 if failed else 0)

print(f"{TOOL}: unknown command {command!r}", file=sys.stderr)
sys.exit(2)
'''


def make_fake_packages(root: Path) -> Path:
    """造一个 ``packages/`` 目录，三个包都是假实现。"""
    packages = Path(root) / "packages"
    for module in ("ctxplane", "replaykit", "drygate"):
        package = packages / module / "src" / module
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text(f'__version__ = "9.9.9"\n', encoding="utf-8")
        (package / "__main__.py").write_text(textwrap.dedent(FAKE_MAIN), encoding="utf-8")
    return packages


def fake_env(packages: Path, **extra: str) -> dict:
    env = dict(os.environ)
    env["AGENTSTACK_PACKAGES"] = str(packages)
    env["PYTHONPATH"] = os.pathsep.join([str(SRC), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def run_cli(args, *, env=None, cwd=None):
    """在子进程里跑 ``python -m agentstack``，拿到真实退出码。"""
    return subprocess.run(
        [sys.executable, "-m", "agentstack", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=cwd,
    )


def write_workspace(root: Path, *, agent: str = "print('hi')\n") -> Path:
    workspace = Path(root) / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "agent.py").write_text(agent, encoding="utf-8")
    (workspace / "AGENTS.md").write_text("- 用 4 个空格缩进。\n", encoding="utf-8")
    (workspace / "drygate.policy.json").write_text('{"version": 1}\n', encoding="utf-8")
    (workspace / "fail.cassette.json").write_text('{"schema": "replaykit/cassette@2"}', encoding="utf-8")
    return workspace


def read_session(run_dir: Path) -> dict:
    return json.loads((Path(run_dir) / "session.json").read_text(encoding="utf-8"))
