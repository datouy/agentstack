"""Command line interface for ctxplane.

Every subcommand is real work, not a stub:

============  ==================================================================
``init``      write ``context.manifest.json`` + ``context.budget.json`` templates
``build``     compile every context source into the manifest (alias ``manifest``)
``lint``      seven semantic checks, text/JSON/SARIF
``measure``   token attribution by semantic source + dead weight
``trace``     per agent/subagent/worktree token accounting from a transcript
``gate``      combined CI gate, markdown/SARIF/JUnit/JSON
``handoff``   structured ``handoff.json`` for the next agent
``explain``   simulate selection after priority + scope + budget
``doctor``    environment self check
============  ==================================================================
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import BUDGET_SCHEMA, MANIFEST_SCHEMA, __version__
from .budget import BUDGET_NAME, BudgetError, default_budget, load_budget
from .doctor import run_doctor
from .explain import run_explain
from .gate import FORMATS as GATE_FORMATS
from .gate import render_gate, run_gate
from .handoff import build_handoff, handoff_summary
from .lint import run_lint
from .manifest import MANIFEST_NAME, build_manifest, detect_drift
from .measure import run_measure
from .trace import TranscriptError, check_limits, parse_transcript, render_trace_text
from .util import dump_json, now_iso, percent, strip_dot_slash

LINT_FORMATS = ("text", "json", "sarif")
MEASURE_FORMATS = ("text", "json")
TRACE_FORMATS = ("text", "json")
EXPLAIN_FORMATS = ("text", "json")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dir",
        "-C",
        dest="dir",
        default=".",
        help="repository root to operate on (default: current directory)",
    )


def _root(args: argparse.Namespace) -> Path:
    return Path(args.dir).resolve()


def _resolve(root: Path, value: Optional[str]) -> Optional[Path]:
    """Resolve a user supplied path.

    Absolute paths are used as-is.  A relative path that exists under ``root``
    (the usual case for ``--transcript traces/run.jsonl``) is resolved against
    ``root``; otherwise it stays relative to the current directory, which is
    what people expect from ``--out report.sarif``.
    """
    if not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    candidate = Path(root) / path
    if candidate.exists():
        return candidate
    return path


def _fail(message: str, code: int = 2) -> int:
    print(f"ctxplane: {message}", file=sys.stderr)
    return code


def _write_out(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content if content.endswith("\n") else content + "\n")


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_init(args: argparse.Namespace) -> int:
    """``ctx init`` - create manifests templates without overwriting."""
    root = _root(args)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail(f"cannot create {root}: {exc}")

    manifest_path = root / MANIFEST_NAME
    budget_path = root / BUDGET_NAME
    existing = [path for path in (manifest_path, budget_path) if path.exists()]
    if existing:
        for path in existing:
            print(f"ctxplane: {path} already exists", file=sys.stderr)
        print(
            "ctxplane: refusing to overwrite existing files (exit 2). "
            "Delete them manually or run `ctx build` to refresh the manifest.",
            file=sys.stderr,
        )
        return 2

    dump_json(budget_path, default_budget())
    skeleton = {
        "schema": MANIFEST_SCHEMA,
        "generated_at": now_iso(),
        "tool": {"name": "ctxplane", "version": __version__},
        "root": ".",
        "entries": [],
        "stats": {"entries": 0, "by_kind": {}, "total_tokens_est": 0},
        "note": "skeleton written by `ctx init`; run `ctx build` to compile entries",
    }
    dump_json(manifest_path, skeleton)
    print(f"ctxplane: wrote {budget_path}")
    print(f"ctxplane: wrote {manifest_path}")
    print("next: `ctx build` to compile sources, then `ctx lint --strict`")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    """``ctx build`` / ``ctx manifest`` - compile the manifest."""
    root = _root(args)
    if not root.exists():
        return _fail(f"root does not exist: {root}")
    manifest = build_manifest(root)
    out = _resolve(root, args.out) or (root / MANIFEST_NAME)
    manifest.dump(out)
    if args.format == "json":
        print(json.dumps(manifest.as_dict(), indent=2, ensure_ascii=False))
        return 0
    stats = manifest.as_dict()["stats"]
    total = stats["total_tokens_est"]
    budget_path = root / BUDGET_NAME
    budget_note = ""
    try:
        budget = load_budget(budget_path)
        budget_note = (
            f"  ({percent(total, budget.max_context_tokens)}% of "
            f"max_context_tokens={budget.max_context_tokens})"
            if budget.max_context_tokens
            else ""
        )
    except BudgetError:
        budget_note = "  (budget file unreadable)"
    print(f"ctxplane build - {root}")
    print(f"  entries      {stats['entries']}")
    print(
        "  by kind      "
        + (", ".join(f"{kind}={count}" for kind, count in stats["by_kind"].items()) or "none")
    )
    print(f"  tokens_est   {total}{budget_note}")
    print(f"  manifest     {out}")
    return 0


def cmd_lint(args: argparse.Namespace) -> int:
    """``ctx lint`` - the seven semantic checks."""
    root = _root(args)
    if not root.exists():
        return _fail(f"root does not exist: {root}")
    if args.format not in LINT_FORMATS:
        return _fail(f"unsupported --format {args.format!r} (choose {', '.join(LINT_FORMATS)})")
    only = [part.strip() for part in (args.only or "").split(",") if part.strip()] or None
    try:
        report = run_lint(
            root,
            budget_path=_resolve(root, args.budget),
            manifest_path=_resolve(root, args.manifest),
            only=only,
        )
    except BudgetError as exc:
        return _fail(str(exc))
    if args.format == "json":
        rendered = report.to_json()
    elif args.format == "sarif":
        rendered = report.to_sarif()
    else:
        rendered = report.to_text()
    out = _resolve(root, args.out)
    if out:
        _write_out(out, rendered)
        print(f"ctxplane: wrote {out}")
    else:
        print(rendered)
    for warning in report.stats.get("budget_warnings", []):
        print(f"ctxplane: note: {warning}", file=sys.stderr)
    return report.exit_code(strict=args.strict)


def cmd_measure(args: argparse.Namespace) -> int:
    """``ctx measure`` - attribution by semantic source."""
    root = _root(args)
    if not root.exists():
        return _fail(f"root does not exist: {root}")
    if args.format not in MEASURE_FORMATS:
        return _fail(f"unsupported --format {args.format!r}")
    report = run_measure(
        root,
        budget_path=_resolve(root, args.budget),
        include_code=not args.no_code,
    )
    rendered = report.to_json() if args.format == "json" else report.to_text(top_n=args.top)
    out = _resolve(root, args.out)
    if out:
        _write_out(out, rendered)
        print(f"ctxplane: wrote {out}")
    else:
        print(rendered)
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    """``ctx trace`` - per agent/subagent token accounting."""
    input_path = Path(args.input)
    if not input_path.exists():
        return _fail(f"transcript not found: {input_path}")
    root = _root(args)
    try:
        transcript = parse_transcript(input_path)
    except TranscriptError as exc:
        return _fail(str(exc))
    try:
        budget = load_budget(_resolve(root, args.budget) or (root / BUDGET_NAME))
    except BudgetError as exc:
        return _fail(str(exc))
    limits = check_limits(transcript, budget, per_agent_limit=args.per_agent_limit)
    if args.format == "json":
        payload = transcript.as_dict()
        payload["limits"] = limits
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(render_trace_text(transcript, limits))
    return 1 if any(item["severity"] == "error" for item in limits) else 0


def cmd_gate(args: argparse.Namespace) -> int:
    """``ctx gate`` - combined CI gate."""
    root = _root(args)
    if not root.exists():
        return _fail(f"root does not exist: {root}")
    if args.format not in GATE_FORMATS:
        return _fail(f"unsupported --format {args.format!r} (choose {', '.join(GATE_FORMATS)})")
    transcript_path = _resolve(root, args.transcript)
    if transcript_path is not None and not transcript_path.exists():
        return _fail(f"transcript not found: {transcript_path}")
    manifest_path = _resolve(root, args.manifest)
    if args.manifest and (manifest_path is None or not manifest_path.exists()):
        return _fail(f"manifest not found: {manifest_path}")
    try:
        result = run_gate(
            root,
            budget_path=_resolve(root, args.budget),
            manifest_path=manifest_path,
            transcript_path=transcript_path,
            per_agent_limit=args.per_agent_limit,
            strict=args.strict,
        )
        rendered = render_gate(result, args.format, root, strict=args.strict)
    except BudgetError as exc:
        return _fail(str(exc))
    except TranscriptError as exc:
        return _fail(str(exc))
    out = _resolve(root, args.out)
    if out:
        _write_out(out, rendered)
        print(f"ctxplane: wrote {out} ({len(rendered)} bytes, status={result.status})")
    else:
        print(rendered)
    return result.exit_code(strict=args.strict)


def cmd_handoff(args: argparse.Namespace) -> int:
    """``ctx handoff`` - structured handoff for the next agent."""
    root = _root(args)
    if not root.exists():
        return _fail(f"root does not exist: {root}")
    transcript_path = _resolve(root, args.transcript)
    if transcript_path is not None and not transcript_path.exists():
        return _fail(f"transcript not found: {transcript_path}")
    payload = build_handoff(
        root,
        goal=args.goal or "",
        transcript_path=transcript_path,
        top_n=args.top,
        budget_path=_resolve(root, args.budget),
    )
    out = _resolve(root, args.out) or (root / "handoff.json")
    dump_json(out, payload)
    print(handoff_summary(payload))
    print(f"  wrote         {out}")
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    """``ctx explain`` - simulate a common context loader's selection."""
    root = _root(args)
    if not root.exists():
        return _fail(f"root does not exist: {root}")
    if args.format not in EXPLAIN_FORMATS:
        return _fail(f"unsupported --format {args.format!r}")
    raw_targets: List[str] = []
    if args.path:
        raw_targets.append(args.path)
    if args.files:
        raw_targets.extend(part.strip() for part in args.files.split(",") if part.strip())
    # Accept both repo-relative (src/app.py) and cwd-relative
    # (examples/demo-repo/src/app.py) spellings.
    targets: List[str] = []
    for item in raw_targets:
        relative = item
        try:
            relative = Path(item).resolve().relative_to(root).as_posix()
        except (ValueError, OSError):
            relative = strip_dot_slash(item)
        targets.append(relative)
        if not (root / relative).exists():
            print(f"ctxplane: note: target file does not exist: {item}", file=sys.stderr)
    try:
        result = run_explain(
            root,
            targets=targets,
            limit=args.limit,
            budget_path=_resolve(root, args.budget),
        )
    except BudgetError as exc:
        return _fail(str(exc))
    print(result.to_json() if args.format == "json" else result.to_text())
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """``ctx doctor`` - environment self check."""
    report = run_doctor(_root(args), budget_path=_resolve(_root(args), args.budget))
    if args.format == "json":
        print(json.dumps(report.as_dict(), indent=2, ensure_ascii=False))
    else:
        print(report.to_text())
    return report.exit_code()


# --------------------------------------------------------------------------- #
# parser
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    """Build the argparse tree (also used by tests)."""
    parser = argparse.ArgumentParser(
        prog="ctx",
        description=(
            "ctxplane - Agent Context Control Plane. Compile AGENTS.md / CLAUDE.md / "
            "GEMINI.md / .cursor rules / skills / MCP / ADR / repo-map into one "
            "context.manifest.json, lint semantic conflicts and drift, attribute tokens "
            "by semantic source, account runtime usage per agent, and gate CI on budget."
        ),
        epilog="docs: docs/architecture.md and docs/manifest-format.md",
    )
    parser.add_argument("--version", action="version", version=f"ctxplane {__version__}")
    parser.add_argument("--debug", action="store_true",
                        help="出错时打印完整 traceback（默认只给一行可操作的错误）")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p_init = sub.add_parser("init", help="write context.manifest.json + context.budget.json templates")
    _add_common(p_init)
    p_init.set_defaults(func=cmd_init)

    p_build = sub.add_parser("build", aliases=["manifest"], help="compile every context source into the manifest")
    _add_common(p_build)
    p_build.add_argument("--out", default=None, help=f"output path (default: <dir>/{MANIFEST_NAME})")
    p_build.add_argument("--format", default="text", choices=("text", "json"))
    p_build.set_defaults(func=cmd_build)

    p_lint = sub.add_parser("lint", help="seven semantic checks: conflicts, stale refs, vague, duplicate, drift, budget")
    _add_common(p_lint)
    p_lint.add_argument("--strict", action="store_true", help="exit non-zero on warnings too")
    p_lint.add_argument("--format", default="text", choices=LINT_FORMATS)
    p_lint.add_argument("--budget", default=None, help=f"budget file (default: <dir>/{BUDGET_NAME})")
    p_lint.add_argument("--manifest", default=None, help=f"manifest file (default: <dir>/{MANIFEST_NAME})")
    p_lint.add_argument("--only", default=None, help="comma separated checks: conflict,stale_path,stale_command,vague,duplicate,drift,budget")
    p_lint.add_argument("--out", default=None, help="also write the rendered report to this path")
    p_lint.set_defaults(func=cmd_lint)

    p_measure = sub.add_parser("measure", help="attribute tokens by semantic source and list dead weight")
    _add_common(p_measure)
    p_measure.add_argument("--top", type=int, default=10, help="show the N most expensive sources (default 10)")
    p_measure.add_argument("--format", default="text", choices=MEASURE_FORMATS)
    p_measure.add_argument("--budget", default=None)
    p_measure.add_argument("--no-code", action="store_true", help="skip counting repository source code")
    p_measure.add_argument("--out", default=None)
    p_measure.set_defaults(func=cmd_measure)

    p_trace = sub.add_parser("trace", help="per agent/subagent/worktree token accounting from a JSONL transcript")
    _add_common(p_trace)
    p_trace.add_argument("--input", required=True, help="Claude Code style transcript (.jsonl)")
    p_trace.add_argument("--budget", default=None)
    p_trace.add_argument("--per-agent-limit", type=int, default=None, dest="per_agent_limit")
    p_trace.add_argument("--format", default="text", choices=TRACE_FORMATS)
    p_trace.set_defaults(func=cmd_trace)

    p_gate = sub.add_parser("gate", help="combined gate: lint errors + budget + transcript, as PR comment / SARIF / JUnit")
    _add_common(p_gate)
    p_gate.add_argument("--budget", default=None)
    p_gate.add_argument(
        "--manifest",
        default=None,
        help=f"manifest file (default: <dir>/{MANIFEST_NAME})",
    )
    p_gate.add_argument("--transcript", default=None, help="transcript to include in the gate")
    p_gate.add_argument("--format", default="markdown", choices=GATE_FORMATS)
    p_gate.add_argument("--out", default=None, help="write the report to a file instead of stdout")
    p_gate.add_argument("--strict", action="store_true", help="treat warnings as failures")
    p_gate.add_argument("--per-agent-limit", type=int, default=None, dest="per_agent_limit")
    p_gate.set_defaults(func=cmd_gate)

    p_handoff = sub.add_parser("handoff", help="write a structured handoff.json for the next agent")
    _add_common(p_handoff)
    p_handoff.add_argument("--out", default=None, help="output path (default: <dir>/handoff.json)")
    p_handoff.add_argument("--goal", default=None, help="one line goal for the next agent")
    p_handoff.add_argument("--transcript", default=None)
    p_handoff.add_argument("--budget", default=None)
    p_handoff.add_argument("--top", type=int, default=10, help="how many top-priority rules to include")
    p_handoff.set_defaults(func=cmd_handoff)

    p_explain = sub.add_parser(
        "explain", help="simulate what a common context loader would select for a target file"
    )
    _add_common(p_explain)
    p_explain.add_argument("path", nargs="?", default=None, help="target file (e.g. src/app.py)")
    p_explain.add_argument("--files", default=None, help="comma separated target files")
    p_explain.add_argument("--limit", type=int, default=None, help="token budget for the simulated load")
    p_explain.add_argument("--budget", default=None)
    p_explain.add_argument("--format", default="text", choices=EXPLAIN_FORMATS)
    p_explain.set_defaults(func=cmd_explain)

    p_doctor = sub.add_parser("doctor", help="environment and context-plane self check")
    _add_common(p_doctor)
    p_doctor.add_argument("--budget", default=None)
    p_doctor.add_argument("--format", default="text", choices=("text", "json"))
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def _configure_stdio() -> None:
    """Make console output survive legacy code pages.

    Windows consoles often still use a legacy code page (cp936, cp1252).  A
    rule file that contains an unusual glyph would otherwise raise
    ``UnicodeEncodeError`` halfway through a report, so downgrade unencodable
    characters to ``?`` instead of crashing.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (ValueError, OSError):  # pragma: no cover - detached stream
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point.  Returns a process exit code (0 ok / 1 violations / 2 usage)."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    func = getattr(args, "func", None)
    if func is None:  # pragma: no cover - defensive
        parser.print_help()
        return 2
    debug = bool(getattr(args, "debug", False))
    try:
        return int(func(args))
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        print("ctxplane: interrupted", file=sys.stderr)
        return 2
    except (OSError, ValueError) as exc:
        if debug:
            raise
        print(f"ctxplane: {_describe_error(exc)}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 最后一道边界，避免裸 traceback
        if debug:
            raise
        print(f"ctxplane: internal error: {exc.__class__.__name__}: {exc}", file=sys.stderr)
        print("ctxplane: 加 --debug 可看完整 traceback；若确认是 bug，请附上复现命令提 issue",
              file=sys.stderr)
        return 2


def _describe_error(exc: BaseException) -> str:
    """把常见异常翻成一句用户能照着改的话。"""
    if isinstance(exc, FileNotFoundError):
        target = exc.filename or (exc.args[0] if exc.args else "")
        return f"找不到文件: {target}"
    if isinstance(exc, PermissionError):
        target = exc.filename or (exc.args[0] if exc.args else "")
        return f"没有权限访问: {target}"
    text = str(exc).strip()
    return text or exc.__class__.__name__


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
