"""Cross-source links: which of my writes (GitHub/Bitbucket/Jira/…) were posted by an AI agent.

Which kinds an agent can post is Provider.agent_kinds; the write target of a session command is the provider
name (sessions_common.py); a provider may narrow the match with agent_match (GitHub: command vs kind/number).

A comment/review/transition authored by me is marked `via_agent` when one of my Claude Code / Codex
sessions issued a matching write (gh pr comment / gh api POST …/comments / MCP add_comment …) to the
same system between 30 s before and 5 min after the event. Purely time-based and deterministic; the
action is still mine (my account, my session), the mark only says who typed it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import sources
from .models import Event

BEFORE, AFTER = timedelta(seconds=30), timedelta(minutes=5)


REPO_RE = re.compile(r"repos/([\w.-]+/[\w.-]+)|(?:-R|--repo)[\s=]+([\w.-]+/[\w.-]+)", re.I)


def repo_compatible(command: str, repo: str) -> bool:
    """A command naming another repo can't have produced this event; unnamed repo = current dir, allowed."""
    m = REPO_RE.search(command)
    named = (m.group(1) or m.group(2)).lower() if m else None
    return not named or not repo or named == repo


def link_agent_writes(events: list[Event]) -> int:
    writes = [
        (datetime.fromisoformat(t), target, what, e)
        for e in events if e.kind == "ai_session"
        for t, target, what in e.meta.get("agent_writes", [])
    ]
    if not writes:
        return 0
    linked = 0
    for ev in events:
        prov = sources.get(ev.source)
        if not (prov and ev.kind in prov.agent_kinds) or ev.meta.get("context_only"):
            continue
        ts = datetime.fromisoformat(ev.ts)
        repo = (ev.meta.get("repo") or "").lower()
        cands = [(abs((ts - t).total_seconds()), what, s) for t, target, what, s in writes
                 if target == prov.name and t - BEFORE <= ts <= t + AFTER and repo_compatible(what, repo)
                 and (not prov.agent_match or prov.agent_match(what, ev))]
        if cands:
            _, what, session = min(cands, key=lambda c: c[0])
            ev.meta["via_agent"] = f"{session.source}: {session.title[:60]}"
            ev.meta["agent_command"] = what
            ev.meta["agent_session"] = session.id  # history graph: action -> session
            linked += 1
    return linked
