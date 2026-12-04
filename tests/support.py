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
    payload = {"schema": "ctxplane/manifest/v1",
               "stats": {"entries": 3, "total_tokens_est": 120}}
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
                      "stats": {"max_context_tokens": 48000},
                      "findings": findings}))
    sys.exit(1)

if TOOL == "ctxplane" and command == "gate":
    import os
    transcript = opt("--transcript")
    manifest = opt("--manifest")
    if not transcript or not Path(transcript).is_file():
        print("ctxplane: transcript not found", file=sys.stderr)
        sys.exit(2)
    if not manifest or not Path(manifest).is_file():
        print("ctxplane: manifest not found", file=sys.stderr)
        sys.exit(2)
    status = os.environ.get("FAKE_CONTEXT_GATE_STATUS", "pass")
    if os.environ.get("FAKE_CONTEXT_GATE_INCONSISTENT") == "1":
        status = "fail"
    payload = {
        "schema": "ctxplane/gate/v1",
        "tool": {"name": "ctxplane", "version": "9.9.9"},
        "status": status,
        "checks": [
            {"name": "lint", "status": "pass", "summary": "fake", "details": []},
            {"name": "trace", "status": status, "summary": "2 agents", "details": []},
        ],
        "budget": {}, "transcript_limits": [], "stats": {},
    }
    print(json.dumps(payload))
    inconsistent = os.environ.get("FAKE_CONTEXT_GATE_INCONSISTENT") == "1"
    sys.exit(0 if inconsistent else (1 if status == "fail" else 0))

if TOOL == "replaykit" and command == "run":
    out = Path(opt("--out") or ".replaykit")
    out.mkdir(parents=True, exist_ok=True)
    import os
    unmatched = int(os.environ.get("FAKE_UNMATCHED") or 0)
    exit_code = int(os.environ.get("FAKE_EXIT_CODE") or 0)
    payload = {"schema": "replaykit/run@1", "exit_code": exit_code, "duration_ms": 12,
               "blocked_egress": [], "server": {"served": 2, "matched": 2 - unmatched,
                                                "unmatched": unmatched}}
    (out / "run.json").write_text(json.dumps(payload), encoding="utf-8")
    egress = []
    for index in range(2 - unmatched):
        egress.append({"event": "llm.call", "provider": "openai",
                       "meta": {"seq": index + 1, "matched": True}})
    for index in range(unmatched):
        egress.append({"event": "llm.call", "provider": "openai",
                       "request": {"raw": {"model": "fake"}},
                       "meta": {"seq": 2 - unmatched + index + 1, "matched": False}})
    raw_egress = os.environ.get("FAKE_EGRESS_JSON")
    if raw_egress:
        extra = json.loads(raw_egress)
        if isinstance(extra, list):
            egress.extend(item for item in extra if isinstance(item, dict))
    (out / "egress.jsonl").write_text(
        "".join(json.dumps(item) + chr(10) for item in egress), encoding="utf-8"
    )
    (out / "netlog.jsonl").write_text("", encoding="utf-8")
    (out / "stdout.log").write_text("", encoding="utf-8")
    (out / "stderr.log").write_text("", encoding="utf-8")
    print("[run] fake")
    sys.exit(1 if unmatched or exit_code else 0)

if TOOL == "replaykit" and command == "gate":
    import os
    run_dir = opt("--run-dir")
    if not run_dir:
        print("replaykit: fake gate requires --run-dir", file=sys.stderr)
        sys.exit(2)
    run_file = Path(run_dir) / "run.json"
    if not run_file.is_file():
        print("replaykit: run.json missing", file=sys.stderr)
        sys.exit(2)
    run = json.loads(run_file.read_text(encoding="utf-8"))
    assertions_path = opt("--assertions")
    assertions = {"allow_exit_codes": [0], "max_unmatched": 0, "must_call": []}
    if assertions_path:
        assertions.update(json.loads(Path(assertions_path).read_text(encoding="utf-8")))
    allowed = [int(item) for item in assertions.get("allow_exit_codes") or [0]]
    cli_allowed = []
    for index, item in enumerate(argv):
        if item == "--allow-exit-code" and index + 1 < len(argv):
            cli_allowed.append(int(argv[index + 1]))
    if cli_allowed:
        allowed = cli_allowed
    checks = [{"code": "EXIT_CODE", "ok": run.get("exit_code") in allowed,
               "severity": "error", "message": "fake exit", "subject": ""}]
    server = run.get("server") or {}
    checks.append({"code": "UNMATCHED_REQUESTS",
                   "ok": int(server.get("unmatched") or 0) <= int(assertions.get("max_unmatched") or 0),
                   "severity": "error", "message": "fake unmatched", "subject": ""})
    egress_file = Path(run_dir) / "egress.jsonl"
    events = [json.loads(line) for line in egress_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    names = {str(item.get("name") or "") for item in events if item.get("event") == "tool.call"}
    for name in assertions.get("must_call") or []:
        checks.append({"code": "MUST_CALL", "ok": name in names,
                       "severity": "error", "message": "fake must call", "subject": name})
    passed = all(item["ok"] for item in checks if item["severity"] == "error")
    if os.environ.get("FAKE_REPLAY_GATE_INCONSISTENT") == "1":
        checks[0]["ok"] = False
        passed = True
    output = {"schema": "replaykit/gate@1", "passed": passed,
              "exit_code": 0 if passed else 1, "assertions": assertions,
              "checks": checks, "run": run, "diff": None, "repro": ""}
    print(json.dumps(output))
    sys.exit(output["exit_code"])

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
    import os
    import subprocess

    # The real single-run path nests replaykit inside drygate.  Execute that
    # nested command so orchestration tests still observe the same CLI shape.
    nested_status = 0
    if "--offline-proxy" in argv and "--" in argv:
        nested = argv[argv.index("--") + 1:]
        nested_status = subprocess.run(nested, env=dict(os.environ), check=False).returncode
    out = opt("--json-out")
    observed_exit = int(os.environ.get("FAKE_OBSERVE_EXIT_CODE") or
                        (1 if nested_status else 0))
    payload = {
        "schema": "drygate/plandiff@1",
        "run": {"id": "fake-run", "exit_code": observed_exit,
                "workdir_mode": opt("--workdir") or "copy",
                "argv": ["python", "agent.py"], "proxy_mode": "offline" if "--offline-proxy" in argv else "policy",
                "workspace_copy": {"files": 1, "reflinked": 0, "copied": 1, "mode": opt("--copy-mode") or "auto"}},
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
    mode = os.environ.get("FAKE_GATE_MODE", "")
    failed = os.environ.get("FAKE_FAIL") == "1"
    fmt = opt("--format") or "markdown"
    out = opt("--out")
    violations = ([{"code": "W002", "severity": "error", "subject": ".github/x.yml"}] if failed else [])
    if fmt == "json":
        if mode == "empty-json":
            sys.exit(2)
        if mode == "bad-json":
            print("{not-json")
            sys.exit(2)
        if mode == "bad-schema":
            print(json.dumps({"schema": "wrong", "conclusion": "pass",
                              "summary": {}, "violations": []}))
            sys.exit(0)
        print(json.dumps({"schema": "drygate/verdict@1",
                          "conclusion": "fail" if failed else "pass",
                          "summary": {}, "violations": violations}))
    elif fmt == "sarif":
        if mode == "missing-sarif":
            sys.exit(1 if failed else 0)
        if out:
            write(out, json.dumps({"version": "2.1.0", "runs": []}))
        else:
            print(json.dumps({"version": "2.1.0", "runs": []}))
    elif fmt == "markdown":
        if mode == "missing-markdown":
            sys.exit(1 if failed else 0)
        text = ("<!-- drygate:check -->" + chr(10) if mode == "commented-markdown" else "") + \
            "## markdown fake verdict" + chr(10)
        if out:
            write(out, text)
        else:
            print(text)
        sys.exit(1 if failed else 0)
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
