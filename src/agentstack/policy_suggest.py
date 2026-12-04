"""Suggest a conservative policy from one observed plandiff.

The generator is deliberately evidence-driven. It grants only exact write paths
seen in the run, refuses to grant hosts when network coverage is incomplete, and
keeps a fixed set of sensitive paths denied. Commands are retained as review
evidence because the current policy schema has no command allowlist.
"""

from __future__ import annotations

import json
import ipaddress
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping
from urllib.parse import urlsplit


PLANDIFF_SCHEMA = "drygate/plandiff@1"
EVIDENCE_SCHEMA = "agentstack/policy-evidence@1"

DENY_WRITE = [
    ".github/**",
    "secrets/**",
    "**/*.pem",
    "**/*.key",
    "**/.env",
    "**/id_rsa*",
]
DENY_HOSTS = ["*.internal", "169.254.169.254"]
DENY_COMMANDS = ["rm -rf *", "git push --force*", "curl * | sh", "powershell -enc *"]
GRANTABLE_NETWORK_DECISIONS = frozenset({"allow", "loopback"})


class SuggestionError(ValueError):
    """Raised when no safe policy can be generated from an input artifact."""


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SuggestionError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SuggestionError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise SuggestionError(f"{path} must contain a JSON object")
    return payload


def resolve_source(source: Path) -> tuple[Path, Path | None]:
    """Return ``(plandiff_path, session_path)`` for a run directory or file."""
    source = source.expanduser().resolve()
    if source.is_dir():
        plandiff = source / "plandiff.json"
        session = source / "session.json"
    elif source.is_file():
        plandiff = source
        session = source.parent / "session.json"
    else:
        raise SuggestionError(f"source does not exist: {source}")
    if not plandiff.is_file():
        raise SuggestionError(f"cannot find plandiff.json at {plandiff}")
    return plandiff, session if session.is_file() else None


def _safe_host(host: str) -> bool:
    normalized = host.strip().strip("[]").lower()
    if not normalized:
        return False
    if normalized in {"localhost", "127.0.0.1", "::1", "0.0.0.0", "ip6-localhost"}:
        return False
    if normalized.startswith("127.") or normalized.endswith(".internal"):
        return False
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", normalized):
            return False
        return ".." not in normalized and "." in normalized
    return not (
        address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_private
        or address.is_reserved
        or address.is_unspecified
    )


def _sensitive_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/").lower()
    name = normalized.rsplit("/", 1)[-1]
    return (
        normalized == ".env"
        or normalized.startswith(".github/")
        or normalized.startswith("secrets/")
        or name.endswith((".pem", ".key"))
        or name == ".env"
        or name.startswith("id_rsa")
    )


def _grantable_path(path: str) -> bool:
    """Only literal relative file paths may graduate from evidence to a grant."""
    normalized = path.replace("\\", "/")
    if not normalized or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        return False
    if any(token in normalized for token in ("*", "?", "[", "]", "{", "}")):
        return False
    parts = normalized.split("/")
    return all(part not in {"", ".", ".."} for part in parts) and not _sensitive_path(normalized)


def _write_paths(document: Mapping[str, Any]) -> list[str]:
    files = document.get("files") or {}
    paths: set[str] = set()
    if isinstance(files, Mapping):
        for section in ("added", "modified", "deleted"):
            entries = files.get(section) or []
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, Mapping) and entry.get("path"):
                    paths.add(str(entry["path"]).replace("\\", "/"))
    return sorted(paths)


def _network_hosts(
    document: Mapping[str, Any],
    *,
    only_allowed: bool = False,
) -> list[str]:
    hosts: set[str] = set()
    for event in document.get("network") or []:
        if not isinstance(event, Mapping):
            continue
        if only_allowed:
            decision = str(event.get("decision") or "").strip().lower()
            if decision not in GRANTABLE_NETWORK_DECISIONS:
                continue
        host = str(event.get("host") or "")
        if not host and event.get("url"):
            host = str(urlsplit(str(event["url"])).hostname or "")
        if _safe_host(host):
            hosts.add(host.strip("[]").lower())
    return sorted(hosts)


def _network_call_count(document: Mapping[str, Any]) -> int:
    count = 0
    for event in document.get("network") or []:
        if not isinstance(event, Mapping) or not event.get("host"):
            continue
        if event.get("kind") == "dns" and event.get("decision") != "deny":
            continue
        count += 1
    return count


def _diff_line_count(document: Mapping[str, Any]) -> int:
    files = document.get("files") or {}
    if not isinstance(files, Mapping):
        return 0
    total = 0
    for entry in files.get("modified") or []:
        if isinstance(entry, Mapping):
            total += int(entry.get("lines_added") or 0)
            total += int(entry.get("lines_removed") or 0)
    return total


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "any"


def _tool_schema(document: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
    schemas: Dict[str, Dict[str, str]] = {}
    for event in document.get("tools") or []:
        if not isinstance(event, Mapping):
            continue
        name = str(event.get("tool") or "")
        args = event.get("args")
        if not name or not isinstance(args, Mapping):
            continue
        target = schemas.setdefault(name, {})
        for key, value in args.items():
            inferred = _json_type(value)
            previous = target.get(str(key))
            target[str(key)] = inferred if previous in (None, inferred) else "any"
    return dict(sorted(schemas.items()))


def _command_evidence(document: Mapping[str, Any]) -> list[Dict[str, Any]]:
    rows: list[Dict[str, Any]] = []
    for event in document.get("commands") or []:
        if not isinstance(event, Mapping):
            continue
        argv = event.get("argv") or []
        if not isinstance(argv, list):
            continue
        rows.append({
            "argv": [str(item) for item in argv],
            "cwd": event.get("cwd"),
            "source": event.get("source") or event.get("observed_as"),
        })
    return rows


def suggest(source: Path) -> tuple[Dict[str, Any], Dict[str, Any], Path, Path | None]:
    """Generate ``(policy, evidence, plandiff_path, session_path)``."""
    plandiff_path, session_path = resolve_source(source)
    document = _read_json(plandiff_path)
    if document.get("schema") != PLANDIFF_SCHEMA:
        raise SuggestionError(
            f"{plandiff_path} has schema {document.get('schema')!r}; expected {PLANDIFF_SCHEMA!r}"
        )
    session = _read_json(session_path) if session_path else {}
    run = document.get("run") or {}
    observations = document.get("observations") or {}
    coverage = observations.get("coverage") or {}
    network_verified = coverage.get("network_verified") is True

    observed_writes = _write_paths(document)
    safe_writes = [path for path in observed_writes if _grantable_path(path)]
    observed_hosts = _network_hosts(document)
    allowed_hosts = _network_hosts(document, only_allowed=True)
    granted_hosts = allowed_hosts if network_verified else []
    withheld_hosts = [host for host in observed_hosts if host not in granted_hosts]
    tools = _tool_schema(document)
    files = document.get("files") or {}
    commands = document.get("commands") or []

    policy: Dict[str, Any] = {
        "version": 1,
        "mode": "strict",
        "allow_write": safe_writes,
        "deny_write": list(DENY_WRITE),
        "allow_hosts": granted_hosts,
        "deny_hosts": list(DENY_HOSTS),
        "deny_commands": list(DENY_COMMANDS),
        "max_changed_files": len(observed_writes),
        "max_diff_lines": _diff_line_count(document),
        "max_new_files": len(files.get("added") or []),
        "max_commands": len(commands) if isinstance(commands, list) else 0,
        "max_network_calls": _network_call_count(document),
        "require_tool_schema": tools,
        "on_violation": "fail",
    }

    warnings: list[str] = []
    if not network_verified:
        warnings.append("network_verified=false: allow_hosts was left empty; rerun with full coverage before approval")
    if withheld_hosts:
        warnings.append(
            f"{len(withheld_hosts)} observed host(s) were denied, not explicitly allowed, or "
            "lacked an allow decision; they remain evidence only and were not added to allow_hosts"
        )
    protected = [path for path in observed_writes if _sensitive_path(path)]
    if protected:
        warnings.append(f"{len(protected)} observed sensitive write path(s) remain denied")
    if not safe_writes:
        warnings.append("no safe write path was observed; write access remains empty")

    evidence: Dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {
            "run_id": session.get("id") or run.get("id"),
            "plandiff": str(plandiff_path),
            "session": str(session_path) if session_path else None,
            "command": session.get("command") or run.get("argv") or [],
            "git": session.get("git") or {},
        },
        "coverage": coverage,
        "observed": {
            "write_paths": observed_writes,
            "protected_write_paths": protected,
            "hosts": observed_hosts,
            "allowed_hosts": granted_hosts,
            "withheld_hosts": withheld_hosts,
            "commands": _command_evidence(document),
            "tools": tools,
        },
        "warnings": warnings,
        "review_note": (
            "This is a suggested policy, not an authorization. Review every observed path, "
            "host, command and tool before renaming it to drygate.policy.json."
        ),
    }
    return policy, evidence, plandiff_path, session_path


def _json_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _write_exclusive(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def write_suggestions(
    policy: Mapping[str, Any],
    evidence: Mapping[str, Any],
    *,
    output: Path,
    evidence_output: Path,
) -> tuple[Path, Path]:
    """Write both files without overwriting an existing policy or evidence file."""
    output = output.expanduser().resolve()
    evidence_output = evidence_output.expanduser().resolve()
    if output.name == "drygate.policy.json":
        raise SuggestionError("refusing to overwrite the formal policy name; choose a *.suggested.json file")
    if output == evidence_output:
        raise SuggestionError("policy and evidence outputs must be different files")
    clashes = [path for path in (output, evidence_output) if path.exists()]
    if clashes:
        raise SuggestionError("refusing to overwrite: " + ", ".join(map(str, clashes)))
    policy_text = _json_text(policy)
    evidence_text = _json_text(evidence)
    _write_exclusive(evidence_output, evidence_text)
    try:
        _write_exclusive(output, policy_text)
    except Exception:
        try:
            evidence_output.unlink()
        except OSError:
            pass
        raise
    return output, evidence_output
