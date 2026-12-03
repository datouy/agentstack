"""Claude Code style transcript accounting.

``ctx trace`` reads a JSONL transcript (one JSON object per line) and splits
usage **per agent / subagent / worktree**.  Parsing is deliberately loose:
every field access goes through ``.get`` with a fallback, numeric strings are
coerced, unknown line shapes are counted as ``malformed`` instead of raising.

Recognised (all optional)::

    {"type": "assistant", "sessionId": "...", "agent": "planner",
     "worktree": "wt-a", "model": "...",
     "message": {"usage": {"input_tokens": 12,
                           "cache_read_input_tokens": 992,
                           "cache_creation_input_tokens": 0,
                           "output_tokens": 240}}}

Also accepted: top-level ``usage``, ``subagent``, ``agentName``,
``isSidechain``, ``cwd``, ``timestamp`` and Anthropic-style
``cache_read_input_tokens`` naming.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .budget import Budget
from .util import clamp_int, percent, truncate


class TranscriptError(ValueError):
    """Raised when the transcript file cannot be read at all."""


@dataclass
class AgentUsage:
    """Per-agent (or per-subagent/per-worktree) accounting."""

    agent: str
    input_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    output_tokens: int = 0
    steps: int = 0
    max_context: int = 0
    models: List[str] = field(default_factory=list)
    worktrees: List[str] = field(default_factory=list)
    tools: Counter = field(default_factory=Counter)
    first_ts: str = ""
    last_ts: str = ""
    sidechain: bool = False

    @property
    def total(self) -> int:
        return self.input_tokens + self.cache_read + self.cache_creation + self.output_tokens

    @property
    def cache_hit_rate(self) -> float:
        return percent(self.cache_read, self.input_tokens + self.cache_read + self.cache_creation)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "agent": self.agent,
            "input_tokens": self.input_tokens,
            "cache_read_input_tokens": self.cache_read,
            "cache_creation_input_tokens": self.cache_creation,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total,
            "steps": self.steps,
            "context_size": self.max_context,
            "cache_hit_rate_pct": self.cache_hit_rate,
            "models": list(self.models),
            "worktrees": list(self.worktrees),
            "tools": dict(self.tools),
            "is_sidechain": self.sidechain,
        }


@dataclass
class Transcript:
    """Full accounting of one transcript file."""

    path: str = ""
    lines: int = 0
    events: int = 0
    malformed: int = 0
    session_ids: List[str] = field(default_factory=list)
    agents: Dict[str, AgentUsage] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return sum(agent.total for agent in self.agents.values())

    @property
    def total_steps(self) -> int:
        return sum(agent.steps for agent in self.agents.values())

    def ordered(self) -> List[AgentUsage]:
        return sorted(self.agents.values(), key=lambda item: (-item.total, item.agent))

    def as_dict(self) -> Dict[str, Any]:
        return {
            "schema": "ctxplane/trace/v1",
            "path": self.path,
            "lines": self.lines,
            "events": self.events,
            "malformed": self.malformed,
            "session_ids": list(self.session_ids),
            "total_tokens": self.total_tokens,
            "total_steps": self.total_steps,
            "agents": [agent.as_dict() for agent in self.ordered()],
            "warnings": list(self.warnings),
        }


def _usage_of(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Find a usage dict in any of the supported shapes."""
    usage = obj.get("usage")
    if isinstance(usage, dict):
        return usage
    message = obj.get("message")
    if isinstance(message, dict):
        nested = message.get("usage")
        if isinstance(nested, dict):
            return nested
    return None


def _agent_of(obj: Dict[str, Any]) -> Tuple[str, bool]:
    """Return ``(agent_name, is_sidechain)``."""
    for key in ("agent", "subagent", "agentName", "agent_name"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), bool(obj.get("isSidechain"))
    sidechain = bool(obj.get("isSidechain"))
    session = obj.get("sessionId") or obj.get("session_id")
    if sidechain:
        return f"subagent:{session or 'unknown'}", True
    if isinstance(session, str) and session.strip():
        return f"main:{session.strip()}", False
    return "main", False


def _tool_of(obj: Dict[str, Any]) -> str:
    message = obj.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name")
                    if isinstance(name, str):
                        return name
    for key in ("tool", "tool_name", "toolName"):
        value = obj.get(key)
        if isinstance(value, str):
            return value
    return ""


def parse_transcript(path: Path) -> Transcript:
    """Parse a JSONL transcript file (never raises on bad lines).

    :raises TranscriptError: when the file itself cannot be opened.
    """
    path = Path(path)
    transcript = Transcript(path=str(path))
    try:
        handle = open(path, "r", encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise TranscriptError(f"cannot open transcript {path}: {exc}") from exc
    with handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            transcript.lines += 1
            try:
                obj = json.loads(line)
            except ValueError:
                transcript.malformed += 1
                continue
            if not isinstance(obj, dict):
                transcript.malformed += 1
                continue
            _absorb(transcript, obj)
    if transcript.malformed:
        transcript.warnings.append(
            f"{transcript.malformed} malformed line(s) skipped (loose parsing)"
        )
    return transcript


def _absorb(transcript: Transcript, obj: Dict[str, Any]) -> None:
    session = obj.get("sessionId") or obj.get("session_id")
    if isinstance(session, str) and session and session not in transcript.session_ids:
        transcript.session_ids.append(session)

    usage = _usage_of(obj)
    if usage is None:
        # A line without usage (user turn, tool result) is an event but not a
        # model call: it must not create an agent bucket out of thin air.
        transcript.events += 1
        return

    input_tokens = clamp_int(usage.get("input_tokens"), 0)
    cache_read = clamp_int(usage.get("cache_read_input_tokens"), 0)
    cache_creation = clamp_int(usage.get("cache_creation_input_tokens"), 0)
    output_tokens = clamp_int(usage.get("output_tokens"), 0)

    transcript.events += 1
    if not (input_tokens or cache_read or cache_creation or output_tokens):
        # A summary/result line carries an all-zero usage block: it is an event
        # but neither a model step nor a reason to create an agent bucket.
        return

    agent_name, sidechain = _agent_of(obj)
    agent = transcript.agents.get(agent_name)
    if agent is None:
        agent = AgentUsage(agent=agent_name, sidechain=sidechain)
        transcript.agents[agent_name] = agent

    agent.input_tokens += input_tokens
    agent.cache_read += cache_read
    agent.cache_creation += cache_creation
    agent.output_tokens += output_tokens
    agent.steps += 1
    agent.max_context = max(
        agent.max_context, input_tokens + cache_read + cache_creation + output_tokens
    )

    model = obj.get("model")
    if not isinstance(model, str) and isinstance(obj.get("message"), dict):
        model = obj["message"].get("model")
    if isinstance(model, str) and model and model not in agent.models:
        agent.models.append(model)

    worktree = obj.get("worktree") or obj.get("cwd")
    if isinstance(worktree, str) and worktree and worktree not in agent.worktrees:
        agent.worktrees.append(worktree)

    timestamp = obj.get("timestamp") or obj.get("ts") or obj.get("time")
    if isinstance(timestamp, str) and timestamp:
        if not agent.first_ts:
            agent.first_ts = timestamp
        agent.last_ts = timestamp

    tool_name = _tool_of(obj)
    if tool_name:
        agent.tools[tool_name] += 1


def check_limits(
    transcript: Transcript, budget: Budget, per_agent_limit: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Compare per-agent totals against the limit; return violation dicts."""
    out: List[Dict[str, Any]] = []
    for agent in transcript.ordered():
        limit = per_agent_limit if per_agent_limit else budget.agent_limit(agent.agent)
        if not limit:
            continue
        pct = percent(agent.total, limit)
        severity = ""
        if agent.total > limit:
            severity = "error"
        elif pct >= budget.warn_at_pct:
            severity = "warning"
        if not severity:
            continue
        out.append(
            {
                "agent": agent.agent,
                "total_tokens": agent.total,
                "limit": limit,
                "usage_pct": pct,
                "severity": severity,
                "steps": agent.steps,
                "context_size": agent.max_context,
            }
        )
    max_steps = int(budget.get("max_steps", 400) or 0)
    if max_steps:
        for agent in transcript.ordered():
            if agent.steps > max_steps:
                out.append(
                    {
                        "agent": agent.agent,
                        "total_tokens": agent.total,
                        "limit": max_steps,
                        "usage_pct": percent(agent.steps, max_steps),
                        "severity": "warning",
                        "steps": agent.steps,
                        "context_size": agent.max_context,
                        "kind": "steps",
                    }
                )
    return out


def render_trace_text(transcript: Transcript, limits: Sequence[Dict[str, Any]]) -> str:
    """Format the per-agent table plus budget warnings."""
    lines: List[str] = []
    lines.append(f"ctxplane trace - {transcript.path}")
    lines.append(
        f"lines={transcript.lines} events={transcript.events} "
        f"malformed={transcript.malformed} sessions={len(transcript.session_ids)} "
        f"agents={len(transcript.agents)}"
    )
    lines.append("")
    header = (
        f"{'agent':22s} {'input':>9s} {'cache_r':>9s} {'cache_w':>8s} "
        f"{'output':>8s} {'total':>9s} {'steps':>6s} {'ctx':>9s} {'cache%':>7s}"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for agent in transcript.ordered():
        lines.append(
            f"{truncate(agent.agent, 22):22s} {agent.input_tokens:9d} {agent.cache_read:9d} "
            f"{agent.cache_creation:8d} {agent.output_tokens:8d} {agent.total:9d} "
            f"{agent.steps:6d} {agent.max_context:9d} {agent.cache_hit_rate:6.1f}%"
        )
    lines.append("-" * len(header))
    lines.append(
        f"{'total':22s} "
        f"{sum(a.input_tokens for a in transcript.agents.values()):9d} "
        f"{sum(a.cache_read for a in transcript.agents.values()):9d} "
        f"{sum(a.cache_creation for a in transcript.agents.values()):8d} "
        f"{sum(a.output_tokens for a in transcript.agents.values()):8d} "
        f"{transcript.total_tokens:9d} {transcript.total_steps:6d}"
    )
    if limits:
        lines.append("")
        lines.append("budget alerts:")
        for item in limits:
            if item.get("kind") == "steps":
                lines.append(
                    f"  {item['severity'].upper():7s} {item['agent']}: "
                    f"{item['steps']} steps > max_steps {item['limit']}"
                )
            else:
                lines.append(
                    f"  {item['severity'].upper():7s} {item['agent']}: "
                    f"{item['total_tokens']} tokens / limit {item['limit']} "
                    f"({item['usage_pct']}%)"
                )
    else:
        lines.append("")
        lines.append("budget alerts: none - every agent is inside its limit.")
    if transcript.warnings:
        lines.append("")
        for warning in transcript.warnings:
            lines.append(f"warn: {warning}")
    return "\n".join(lines)
