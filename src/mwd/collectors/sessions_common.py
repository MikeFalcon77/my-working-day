from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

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


# Commands that WRITE to GitHub (comments, reviews, issue/PR create/close/merge, API POST/PATCH…);
# reads (`gh pr view`, `gh api ... --jq`) don't match.
GH_WRITE_RE = re.compile(
    r"\bgh\s+(?:pr|issue)\s+(?:comment|review|create|close|merge|edit|reopen|ready)\b[^\n;|&]*"
    r"|\bgh\s+api\b[^\n;|&]*?(?:-X\s*(?:POST|PATCH|PUT|DELETE)|--method\s+(?:POST|PATCH|PUT|DELETE)"
    r"|\s-[fF]\s+\w+=|--(?:raw-)?field\s+\w+=|--input\b)[^\n;|&]*",
    re.I,
)
# MCP tools that write on my behalf (Bitbucket/Jira comments, approvals, transitions).
MCP_WRITE_RE = re.compile(r"^mcp__.+__(add_\w*comment|approve_pull_request|merge_pull_request|create_pull_request|"
                          r"decline_pull_request|update_pull_request|jira_(add_comment|transition_issue|update_issue|"
                          r"add_worklog|create_issue))$")
OWN_RUN_RE = re.compile(r"mwd-(?:sum|fetch|chrome)-")  # this tool's own headless claude/codex runs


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

    def note_command(self, ts: datetime | None, cmd: str) -> None:
        if ts is not None and cmd:
            for m in GH_WRITE_RE.finditer(cmd):
                frag = m.group(0)
                if "graphql" in frag and "mutation" not in cmd:
                    continue  # GraphQL queries are reads
                if re.search(r"(?:-X\s*|--method\s+)GET\b", frag, re.I):
                    continue  # explicit GET with -f params is a read
                self.agent_writes.append((ts, "github", frag.strip()[:160]))

    def note_tool(self, ts: datetime | None, name: str) -> None:
        m = MCP_WRITE_RE.search(name or "")
        if ts is not None and m:
            target = "jira" if "jira" in name else "bitbucket" if "bitbucket" in name else "other"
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

    def to_event(self, source: str, max_prompts: int) -> Event | None:
        if not self.stamps or not (self.prompts or self.tool_counts):
            return None
        spans = self.spans()
        active_min = sum(max((b - a).total_seconds(), 60) for a, b in spans) / 60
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
                "n_prompts": len(self.prompts),
                "active_minutes": round(active_min),
                "spans": [[to_local_iso(a), to_local_iso(b)] for a, b in spans],
                "tools": dict(sorted(self.tool_counts.items(), key=lambda kv: -kv[1])),
                "files_changed": sorted(self.files)[:60],
                "links": sorted(self.links),
                "last_answer": clip(self.last_answer, 800) if self.last_answer else None,
                "agent_writes": [[to_local_iso(t), tgt, c] for t, tgt, c in sorted(self.agent_writes)],
            },
        )
