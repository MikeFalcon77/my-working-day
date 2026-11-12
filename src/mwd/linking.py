"""Cross-source links: which of my GitHub/Bitbucket/Jira writes were posted by an AI agent.

A comment/review/transition authored by me is marked `via_agent` when one of my Claude Code / Codex
sessions issued a matching write (gh pr comment / gh api POST …/comments / MCP add_comment …) to the
same system between 30 s before and 5 min after the event. Purely time-based and deterministic; the
action is still mine (my account, my session), the mark only says who typed it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from .models import Event

TARGET_KINDS = {
    "github": {"pr_review", "pr_review_comment", "comment", "issue", "pr"},
    "bitbucket": {"bb_pr_comment", "bb_pr_approved", "bb_pr_review", "bb_pr_merged", "bb_pr_opened", "bb_pr_declined"},
    "jira": {"jira_comment", "jira_change"},
}
BEFORE, AFTER = timedelta(seconds=30), timedelta(minutes=5)


REPO_RE = re.compile(r"repos/([\w.-]+/[\w.-]+)|(?:-R|--repo)[\s=]+([\w.-]+/[\w.-]+)", re.I)


def repo_compatible(command: str, repo: str) -> bool:
    """A command naming another repo can't have produced this event; unnamed repo = current dir, allowed."""
    m = REPO_RE.search(command)
    named = (m.group(1) or m.group(2)).lower() if m else None
    return not named or not repo or named == repo


# What a write command can have produced (GitHub). Unknown shapes stay permissive.
CMD_KINDS = [
    (re.compile(r"gh\s+pr\s+review\b"), {"pr_review", "pr_review_comment"}),
    (re.compile(r"gh\s+(?:pr|issue)\s+comment\b"), {"comment"}),
    (re.compile(r"gh\s+pr\s+(?:create|close|merge|reopen|ready|edit)\b"), {"pr"}),
    (re.compile(r"gh\s+issue\s+(?:create|close|reopen|edit)\b"), {"issue"}),
    (re.compile(r"/pulls/\d+/(?:comments|reviews)|/pulls/comments/\d+/replies"), {"pr_review", "pr_review_comment"}),
    (re.compile(r"/issues/\d+/comments"), {"comment"}),
    (re.compile(r"/pulls/\d+/merge|/pulls\b(?!/)"), {"pr"}),
    (re.compile(r"/issues/\d+\b(?!/)|/issues\b(?!/)"), {"issue"}),
]
NUM_RE = re.compile(r"gh\s+(?:pr|issue)\s+\w+\s+#?(\d+)|/(?:pulls|issues)/(\d+)")


def kind_compatible(command: str, kind: str, number: int | None) -> bool:
    for rx, kinds in CMD_KINDS:
        if rx.search(command):
            if kind not in kinds:
                return False
            break
    m = NUM_RE.search(command)
    cmd_num = int(m.group(1) or m.group(2)) if m else None
    return cmd_num is None or number is None or cmd_num == number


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
        kinds = next((t for t, ks in TARGET_KINDS.items() if ev.kind in ks and ev.source in ("github", "bitbucket", "jira")), None)
        if not kinds or ev.meta.get("context_only"):
            continue
        ts = datetime.fromisoformat(ev.ts)
        repo = (ev.meta.get("repo") or "").lower()
        cands = [(abs((ts - t).total_seconds()), what, s) for t, target, what, s in writes
                 if target == kinds and t - BEFORE <= ts <= t + AFTER and repo_compatible(what, repo)
                 and (target != "github" or kind_compatible(what, ev.kind, ev.meta.get("number")))]
        if cands:
            _, what, session = min(cands, key=lambda c: c[0])
            ev.meta["via_agent"] = f"{session.source}: {session.title[:60]}"
            ev.meta["agent_command"] = what
            ev.meta["agent_session"] = session.id  # history graph: action -> session
            linked += 1
    return linked
