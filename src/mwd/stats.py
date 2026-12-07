"""Deterministic day metrics and work-stream grouping (no LLM)."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from .ai_usage import aggregate_day
from .models import Event
from .timeutil import Day

SOURCE_ORDER = ["m365", "jira", "confluence", "git", "github", "bitbucket", "claude_code", "codex", "telegram", "browser", "discord"]
SOURCE_LABELS = {
    "m365": "Teams / Outlook", "jira": "Jira", "confluence": "Confluence", "github": "GitHub",
    "bitbucket": "Bitbucket", "git": "Git (локально)", "claude_code": "Claude Code", "codex": "Codex",
    "telegram": "Telegram", "browser": "Браузер", "discord": "Discord",
}


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


def merge_intervals(iv: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _minutes(iv: list[tuple[datetime, datetime]]) -> int:
    return round(sum((b - a).total_seconds() for a, b in merge_intervals(iv)) / 60)


# Things others did or sent me: context, never "my activity".
INCOMING_KINDS = {"email_received", "email_notification", "email_invite", "email_calendar_reply", "teams_received", "teams_broadcast", "tg_received",
                  "jira_activity", "bb_pr_activity", "pr_activity", "issue_activity", "confluence_page"}


def is_my_action(e: Event) -> bool:
    if e.meta.get("context_only") or e.meta.get("ts_missing") or e.kind in INCOMING_KINDS:
        return False
    if e.kind == "meeting":
        return e.meta.get("attendance") == "attended"
    return True


def workstream_key(e: Event, jira_projects: set[str] | None = None) -> str:
    """Jira issue > repo/project > chat > source. Browser views map to the same keys as actions."""
    page = e.meta.get("page")
    if e.kind in ("gh_view", "bb_pr_view") and page:
        return str(page).split("#")[0].split("/")[-1]  # "acme/widgets#5853" -> widgets
    keys = [t for t in e.tags if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", t)]
    if jira_projects is not None:  # only real Jira projects; ADR-0011, RFC-2119, ISO-8601 are not issues
        keys = [k for k in keys if k.split("-")[0] in jira_projects]
    if keys:
        return keys[0]
    for k in ("project", "repo"):
        v = e.meta.get(k)
        if v:
            return str(v).split("/")[-1]
    if e.meta.get("chat"):
        return f"chat:{e.meta['chat']}"
    if e.meta.get("chatId"):
        return f"chat:{str(e.meta['chatId'])[-12:]}"
    return e.source


def known_jira_projects(events: list[Event], extra: list[str] | None = None) -> set[str]:
    found = {t.split("-")[0] for e in events if e.source == "jira" or e.kind == "jira_view" for t in e.tags}
    return found | set(extra or [])


def subtract(iv: list[tuple[datetime, datetime]], cut: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for a, b in merge_intervals(iv):
        pieces = [(a, b)]
        for c, d in merge_intervals(cut):
            pieces = [p for x, y in pieces for p in ((x, min(y, c)), (max(x, d), y)) if p[1] > p[0]]
        out += pieces
    return out


def compute_stats(day: Day, events: list[Event], now: datetime | None = None,
                  jira_projects: list[str] | None = None, point_minutes: float = 3) -> dict[str, Any]:
    now = now or datetime.now().astimezone()
    meetings = [e for e in events if e.kind == "meeting" and e.end and not skipped(e)]
    attended = [e for e in meetings if e.meta.get("attendance") == "attended"]
    unknown = [e for e in meetings if e.meta.get("attendance", "unknown") == "unknown"]
    upcoming = [e for e in unknown if _dt(e.ts) >= now]
    unknown = [e for e in unknown if _dt(e.ts) < now]
    missed = [e for e in events if e.kind == "meeting" and (e.meta.get("attendance") == "not_attended" or
                                                          e.meta.get("my_response") == "declined")]
    meeting_iv = [iv for iv in (_clip(day, *_actual(e)) for e in attended) if iv]
    # Unverified slots: only the part already passed, minus time confirmed in another call.
    unknown_iv = [iv for iv in (_clip(day, _dt(e.ts), min(_dt(e.end), now)) for e in unknown) if iv]  # type: ignore[arg-type]
    unknown_iv = subtract(unknown_iv, meeting_iv)
    ai_iv = [
        (_dt(a), max(_dt(b), _dt(a) + timedelta(minutes=1)))
        for e in events if e.kind == "ai_session"
        for a, b in e.meta.get("spans", [])
    ]
    by_kind = Counter(e.kind for e in events)
    by_source = Counter(e.source for e in events)
    mine = [e for e in events if is_my_action(e)]
    # Deterministic active time: union (no double counting) of AI-session spans, confirmed calls,
    # work-page views and a short slot per point action (message, commit, comment, Jira change).
    point = timedelta(minutes=point_minutes)
    active_iv = list(ai_iv) + list(meeting_iv)
    for e in mine:
        if e.kind in ("ai_session", "meeting"):
            continue
        a = _dt(e.ts)
        b = _dt(e.end) if e.end and e.source == "browser" else a + point
        if b > a:
            active_iv.append((a, min(b, now)))
    active_iv = [iv for iv in (_clip(day, a, b) for a, b in active_iv if b > a) if iv]
    spans = [_actual(e) if e.kind == "meeting" else (_dt(e.ts), _dt(e.end) if e.end else _dt(e.ts)) for e in mine]
    active = [t for a, b in spans for t in (a, b)]
    active = [t for t in active if day.contains(t) and t <= now]
    projects = known_jira_projects(events, jira_projects)
    streams: dict[str, list[str]] = defaultdict(list)
    for e in events:
        streams[workstream_key(e, projects)].append(e.id)
    # Context switches: changes of work stream between consecutive events of mine.
    seq = [workstream_key(e, projects) for e in sorted(mine, key=lambda e: e.ts) if e.kind != "meeting"]
    switches = sum(1 for a, b in zip(seq, seq[1:]) if a != b)
    pr_kinds = ("pr", "pr_review", "pr_review_comment")
    bb_kinds = ("bb_pr_opened", "bb_pr_merged", "bb_pr_declined", "bb_pr_approved", "bb_pr_review", "bb_pr_comment",
                "bb_pr_push", "bb_pr_updated")
    my_prs = {(e.meta.get("repo"), e.meta.get("number") or e.meta.get("pr")) for e in mine if e.kind in pr_kinds + bb_kinds}
    out = {
        "meeting_minutes": _minutes(meeting_iv),
        "meeting_minutes_unknown": _minutes(unknown_iv),
        "meetings": len(meetings),
        "meetings_attended": len(attended),
        "meetings_unknown": len(unknown),
        "meetings_upcoming": len(upcoming),
        "meetings_missed": len(missed),
        "active_minutes": _minutes(active_iv),
        "ai_minutes": _minutes(ai_iv),
        "ai_sessions": by_kind.get("ai_session", 0),
        "ai_prompts": sum(e.meta.get("n_prompts", 0) for e in events if e.kind == "ai_session"),
        "messages_sent": by_kind.get("teams_message", 0) + by_kind.get("tg_sent", 0),
        "emails_sent": by_kind.get("email_sent", 0),
        "emails_received": by_kind.get("email_received", 0),
        "emails_received_unread": sum(1 for e in events if e.kind == "email_received" and e.meta.get("unread")),
        "email_notifications": by_kind.get("email_notification", 0),
        "teams_broadcasts": by_kind.get("teams_broadcast", 0),
        "teams_broadcasts_replied": sum(1 for e in events if e.meta.get("broadcast") == "replied"),
        "commits": by_kind.get("commit", 0),
        "prs": len(my_prs),
        "pr_actions": sum(1 for e in mine if e.kind in pr_kinds + bb_kinds),
        "writes_via_agent": sum(1 for e in mine if e.meta.get("via_agent")),
        "jira_issues": len({e.meta.get("issue") for e in events if e.kind in ("jira_change", "jira_comment")}),
        "jira_viewed": len({e.meta.get("page") for e in events if e.kind == "jira_view"}),
        "browser_minutes": round(sum(e.meta.get("dwell_min", 0) for e in events if e.source == "browser")),
        "pages": by_kind.get("confluence_page", 0),
        "first_activity": min(active).isoformat(timespec="minutes") if active else None,
        "last_activity": max(active).isoformat(timespec="minutes") if active else None,
        "context_switches": switches,
        "by_kind": dict(by_kind),
        "by_source": dict(by_source),
        "workstreams": {k: v for k, v in sorted(streams.items(), key=lambda kv: -len(kv[1]))},
    }
    # Token usage of AI sessions (only when the session logs carried it: old caches stay unchanged).
    ai = aggregate_day(events)
    if ai:
        out.update(ai_tokens=ai["tokens"], ai_weighted=ai["weighted"], ai_cache_hit=ai["cache_hit"],
                   ai_cost_usd=ai["cost_usd"], ai_signals=len(ai["signals"]), ai_usage=ai)
    return out


def skipped(e: Event) -> bool:
    """All-day/free blocks, declined invitations, and Teams calls I wasn't in."""
    if e.meta.get("isAllDay") or e.meta.get("showAs") in ("free", "workingElsewhere"):
        return True
    return e.meta.get("my_response") == "declined" or e.meta.get("attendance") == "not_attended"


def _actual(e: Event) -> tuple[datetime, datetime]:
    """Real Teams call interval when known, else the scheduled slot."""
    if e.meta.get("call_start") and e.meta.get("call_end"):
        return _dt(e.meta["call_start"]), _dt(e.meta["call_end"])
    return _dt(e.ts), _dt(e.end)  # type: ignore[arg-type]


def _clip(day: Day, a: datetime, b: datetime) -> tuple[datetime, datetime] | None:
    a, b = max(a, day.start), min(b, day.end)
    return (a, b) if b > a and b - a < timedelta(hours=12) else None
