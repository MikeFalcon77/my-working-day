from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..ai_usage import Usage
from ..models import Event, clip, stable_id
from ..timeutil import Day, to_local_iso

TAG_BLOCK_RE = re.compile(
    r"<(system-reminder|ide_opened_file|ide_selection|ide_diagnostics|environment_context|user_instructions|"
    r"local-command-stdout|local-command-stderr|command-message|turn_aborted|task-notification|"
    r"local-command-caveat|bash-stdout|bash-stderr)>.*?</\1>",
    re.S,
)
COMMAND_RE = re.compile(r"<command-name>(.*?)</command-name>(?:.*?<command-args>(.*?)</command-args>)?", re.S)
IDLE_GAP = timedelta(minutes=20)
# My time in a session: each input of mine (prompt, interrupt, answer to a question) is a window of
# [t - lead, t + tail] (reading the answer, typing, watching the start); windows closer than gap merge.
MY_WINDOW = {"prompt_lead_min": 5, "prompt_tail_min": 1, "human_gap_min": 15}


# Slash commands that configure the tool rather than ask for work.
SERVICE_COMMANDS = {"/model", "/clear", "/compact", "/config", "/cost", "/status", "/resume", "/login", "/logout",
                    "/help", "/exit", "/fast", "/effort", "/permissions", "/mcp", "/doctor", "/context", "/theme",
                    "/vim", "/terminal-setup", "/ide", "/usage", "/rename", "/export", "/statusline", "/hooks",
                    "/agents", "/plugin", "/upgrade", "/release-notes", "/bug", "/feedback", "/privacy-settings"}


def clean_prompt(text: str) -> str:
    """User-typed text of a prompt; '' for system-injected messages and service commands."""
    cmd = COMMAND_RE.search(text)
    if cmd:
        name = cmd.group(1).strip()
        if name.split()[0] in SERVICE_COMMANDS:
            return ""
        return f"{name} {(cmd.group(2) or '').strip()}".strip()
    text = TAG_BLOCK_RE.sub("", text)
    text = re.sub(r"</?[a-z_-]+>", "", text)
    return text.strip()


# Generic MCP write tools (comments on anything); providers add their own (agent_mcp_writes).
MCP_WRITE_GENERIC = r"add_\w*comment"
OWN_RUN_RE = re.compile(r"mwd-(?:sum|fetch|chrome)-")  # this tool's own headless claude/codex runs


def _command_writers() -> list[tuple[str, Any]]:
    from .. import sources

    return [(p.name, p.agent_commands) for p in sources.providers().values() if p.agent_commands]


def _mcp_writers() -> tuple[re.Pattern[str], list[tuple[str, re.Pattern[str]]]]:
    from .. import sources

    return _compile_mcp(tuple((p.name, p.agent_mcp, p.agent_mcp_writes) for p in sources.providers().values()))


@lru_cache(maxsize=8)
def _compile_mcp(specs: tuple[tuple[str, str | None, str | None], ...]):
    alts = [MCP_WRITE_GENERIC] + [w for _, _, w in specs if w]
    return (re.compile(r"^mcp__.+__(" + "|".join(alts) + r")$"),
            [(n, re.compile(rx)) for n, rx, _ in specs if rx])


def is_excluded(cwd: str | None, prefixes: list[str]) -> bool:
    if not cwd:
        return False
    if OWN_RUN_RE.search(cwd):
        return True
    real = os.path.realpath(cwd)
    return any(cwd.startswith(p) or real.startswith(p) for p in prefixes)


def recent_files(roots: list[Path], pattern: str, since: datetime) -> list[Path]:
    cutoff = since.timestamp()
    out: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for p in root.rglob(pattern):
            try:
                if p.stat().st_mtime >= cutoff:
                    out.append(p)
            except OSError:
                pass
    return sorted(out)


@dataclass
class SessionAcc:
    """Accumulates in-day activity of one AI coding session."""

    tool: str  # claude_code | codex
    session_id: str
    cwd: str | None = None
    branch: str | None = None
    title: str | None = None
    model: str | None = None
    stamps: list[datetime] = field(default_factory=list)
    prompts: list[tuple[datetime, str]] = field(default_factory=list)
    tool_counts: dict[str, int] = field(default_factory=dict)
    files: set[str] = field(default_factory=set)
    links: set[str] = field(default_factory=set)
    last_answer: str | None = None
    agent_writes: list[tuple[datetime, str, str]] = field(default_factory=list)  # (ts, target, what)
    usage: Usage = field(default_factory=Usage)  # model calls and tool-result sizes, for meta.tokens
    human: list[datetime] = field(default_factory=list)  # moments I gave input (prompt, interrupt, answer)
    automated: bool = False  # started without me (headless run, subagent): agent work, not my time
    agent_prompts: int = 0  # prompts that came from a script, an agent or the harness, not from me

    def note_command(self, ts: datetime | None, cmd: str) -> None:
        """A shell command that writes to a provider (gh pr comment …): asks each provider's agent_commands."""
        if ts is not None and cmd:
            for name, fragments in _command_writers():
                for frag in fragments(cmd):
                    self.agent_writes.append((ts, name, frag))

    def note_tool(self, ts: datetime | None, name: str) -> None:
        """An MCP tool call that writes; the target is the first provider whose agent_mcp matches the name."""
        writes, targets = _mcp_writers()
        if ts is not None and writes.search(name or ""):
            target = next((n for n, rx in targets if rx.search(name)), "other")
            self.agent_writes.append((ts, target, name.rsplit("__", 1)[-1]))

    def stamp(self, dt: datetime | None, day: Day) -> bool:
        if day.contains(dt):
            self.stamps.append(dt)  # type: ignore[arg-type]
            return True
        return False

    def count_tool(self, name: str) -> None:
        self.tool_counts[name] = self.tool_counts.get(name, 0) + 1

    def spans(self) -> list[tuple[datetime, datetime]]:
        s = sorted(self.stamps)
        out: list[tuple[datetime, datetime]] = []
        for t in s:
            if out and t - out[-1][1] <= IDLE_GAP:
                out[-1] = (out[-1][0], t)
            else:
                out.append((t, t))
        return out

    def my_spans(self, params: dict[str, Any] | None = None) -> list[tuple[datetime, datetime]]:
        p = {**MY_WINDOW, **(params or {})}
        lead, tail = timedelta(minutes=p["prompt_lead_min"]), timedelta(minutes=p["prompt_tail_min"])
        gap = timedelta(minutes=p["human_gap_min"])
        out: list[tuple[datetime, datetime]] = []
        for t in sorted(self.human):
            a, b = t - lead, t + tail
            if out and a - out[-1][1] <= gap:
                out[-1] = (out[-1][0], max(out[-1][1], b))
            else:
                out.append((a, b))
        return out

    def to_event(self, source: str, max_prompts: int, window: dict[str, Any] | None = None) -> Event | None:
        if not self.stamps or not (self.prompts or self.tool_counts):
            return None
        spans = self.spans()
        active_min = sum(max((b - a).total_seconds(), 60) for a, b in spans) / 60
        mine = [] if self.automated else self.my_spans(window)
        project = Path(self.cwd).name if self.cwd else "?"
        prompts = self.prompts[:max_prompts]
        title = self.title or (clip(prompts[0][1], 120) if prompts else "(no prompt)")
        body = "\n".join(f"[{to_local_iso(t)[11:16]}] {clip(p, 400)}" for t, p in prompts)
        if len(self.prompts) > max_prompts:
            body += f"\n… +{len(self.prompts) - max_prompts} more prompts"
        return Event(
            id=stable_id(source, self.session_id),
            source=source,
            kind="ai_session",
            ts=to_local_iso(spans[0][0]),
            end=to_local_iso(spans[-1][1]),
            title=f"[{project}] {title}",
            body=body,
            meta={
                "session_id": self.session_id,
                "cwd": self.cwd,
                "project": project,
                "branch": self.branch,
                "model": self.model,
                "n_prompts": len(self.prompts) - self.agent_prompts,
                "n_agent_prompts": self.agent_prompts,
                "automated": self.automated,
                "active_minutes": round(active_min),  # when the agent ran (not my time: see my_spans)
                "spans": [[to_local_iso(a), to_local_iso(b)] for a, b in spans],
                "my_spans": [[to_local_iso(a), to_local_iso(b)] for a, b in mine],
                "my_minutes": round(sum((b - a).total_seconds() for a, b in mine) / 60),
                "tools": dict(sorted(self.tool_counts.items(), key=lambda kv: -kv[1])),
                "files_changed": sorted(self.files)[:60],
                "links": sorted(self.links),
                "last_answer": clip(self.last_answer, 800) if self.last_answer else None,
                "agent_writes": [[to_local_iso(t), tgt, c] for t, tgt, c in sorted(self.agent_writes)],
            },
        )
