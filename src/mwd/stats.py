"""Deterministic day metrics and work-stream grouping (no LLM)."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from . import sources
from .ai_usage import aggregate_day
from .models import Event
from .sources.classes import AI, BROWSER, CALENDAR, CODE_REVIEW, KINDS, MAIL, MESSENGER, TRACKER, VCS, WIKI, kinds
from .timeutil import Day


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


def is_my_action(e: Event) -> bool:
    """Things others did or sent me (Kind.mine = False) are context, never "my activity"."""
    k = sources.kind_of(e)
    if e.meta.get("context_only") or e.meta.get("ts_missing") or (k is not None and not k.mine):
        return False
    if e.meta.get("automated"):  # an AI session started without me (headless run, subagent): agent work
        return False
    if k is not None and k.cls == CALENDAR:
        return e.meta.get("attendance") == "attended"
    return True


def workstream_key(e: Event, projects: set[str] | None = None) -> str:
    """Tracker issue key > repo/project > chat > source. Browser views map to the same keys as actions."""
    page = e.meta.get("page")
    k = sources.kind_of(e)
    if k and k.cls == BROWSER and page and (k.target_cls == CODE_REVIEW or re.fullmatch(r"[^#\s]+/[^#\s]+#\d+", str(page))):
        return str(page).split("#")[0].split("/")[-1]  # PR or repo issue "acme/widgets#5853" -> widgets
    keys = [t for t in e.tags if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", t)]
    if projects is not None:  # only real tracker projects; ADR-0011, RFC-2119, ISO-8601 are not issues
        keys = [k for k in keys if k.split("-")[0] in projects]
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


def known_projects(events: list[Event], extra: list[str] | None = None) -> set[str]:
    """Project keys of issue-key trackers (Jira, YouTrack…): from their events and browser views of them.
    Bare ("ABC") and qualified by the tracker's entity prefix ("jira:ABC"), see sources.owns."""
    trackers = sources.issue_key_sources()

    def tracker_of(e: Event) -> str | None:
        if e.source in trackers:
            return e.source
        k = sources.kind_of(e)
        site = e.meta.get("site")
        return site if k and k.cls == BROWSER and site in trackers else None

    found: set[str] = set()
    for e in events:
        t = tracker_of(e)
        if t is None:
            continue
        pre = sources.ticket_prefix(t)
        # the issue the event is about — not keys mentioned in its text ("blocked by PRJ-7" in a Jira comment)
        key = str(e.meta.get("issue") if e.source == t else e.meta.get("page") or "")
        if re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", key):
            proj = key.split("-")[0]
            found |= {proj, f"{pre}:{proj}"} if pre else {proj}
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
                  projects: list[str] | None = None, point_minutes: float = 3) -> dict[str, Any]:
    now = now or datetime.now().astimezone()
    meeting_k, session_k = kinds(cls=CALENDAR), kinds(cls=AI)

    def is_view(e: Event) -> bool:
        k = sources.kind_of(e)
        return bool(k and k.cls == BROWSER)
    meetings = [e for e in events if e.kind in meeting_k and e.end and not skipped(e)]
    attended = [e for e in meetings if e.meta.get("attendance") == "attended"]
    unknown = [e for e in meetings if e.meta.get("attendance", "unknown") == "unknown"]
    upcoming = [e for e in unknown if _dt(e.ts) >= now]
    unknown = [e for e in unknown if _dt(e.ts) < now]
    missed = [e for e in events if e.kind in meeting_k and (e.meta.get("attendance") == "not_attended" or
                                                          e.meta.get("my_response") == "declined")]
    meeting_iv = [iv for iv in (_clip(day, *_actual(e)) for e in attended) if iv]
    # Unverified slots: only the part already passed, minus time confirmed in another call.
    unknown_iv = [iv for iv in (_clip(day, _dt(e.ts), min(_dt(e.end), now)) for e in unknown) if iv]  # type: ignore[arg-type]
    unknown_iv = subtract(unknown_iv, meeting_iv)
    sessions = [e for e in events if e.kind in session_k]
    # When agents ran (any session, mine or automated) — agents time, not my time.
    ai_iv = [(_dt(a), max(_dt(b), _dt(a) + timedelta(minutes=1))) for e in sessions for a, b in e.meta.get("spans", [])]
    # Keyboard/mouse use and sleep of the computer (presence class), when collected.
    presence = [e for e in events if e.kind == "presence"]
    mac_iv = [(_dt(a), _dt(b)) for e in presence for a, b in e.meta.get("spans", [])]
    asleep = [(_dt(a), _dt(b)) for e in presence for a, b in e.meta.get("asleep", [])]
    # My time in AI sessions: around my own inputs (meta.my_spans), never while the computer slept.
    # Caches written before my_spans existed fall back to the agent's spans (the old behavior).
    def away(e: Event) -> bool:
        """A desk action (commit, PR, issue, page…) while the computer slept or its screen was off:
        an agent's, not mine. Messages, mail and calls may come from the phone: they always count."""
        k = sources.kind_of(e)
        if not asleep or (k is not None and k.cls in (MESSENGER, MAIL, CALENDAR)):
            return False
        t = _dt(e.ts)
        return any(a <= t < b for a, b in asleep)

    my_ai_iv = subtract([iv for e in sessions if not e.meta.get("automated") for iv in _my_spans(e)], asleep)
    by_kind = Counter(e.kind for e in events)
    by_source = Counter(e.source for e in events)
    mine = [e for e in events if is_my_action(e)]
    # Deterministic active time: union (no double counting) of AI-session spans, confirmed calls,
    # work-page views and a short slot per point action (message, commit, comment, Jira change).
    point = timedelta(minutes=point_minutes)
    active_iv = list(my_ai_iv) + list(meeting_iv)
    for e in mine:
        if e.kind in session_k | meeting_k or away(e):
            continue
        a = _dt(e.ts)
        b = _dt(e.end) if e.end and is_view(e) else a + point
        if b > a:
            active_iv.append((a, min(b, now)))
    active_iv = [iv for iv in (_clip(day, a, b) for a, b in active_iv if b > a) if iv]
    spans = [_actual(e) if e.kind in meeting_k else (_dt(e.ts), _dt(e.end) if e.end else _dt(e.ts))
             for e in mine if e.kind not in session_k and not away(e)] + subtract([iv for e in mine if e.kind in session_k
                                                                   for iv in _my_spans(e)], asleep)
    active = [t for a, b in spans for t in (a, b)]
    active = [t for t in active if day.contains(t) and t <= now]
    known = known_projects(events, projects)
    streams: dict[str, list[str]] = defaultdict(list)
    for e in events:
        streams[workstream_key(e, known)].append(e.id)
    # Context switches: changes of work stream between consecutive events of mine.
    seq = [workstream_key(e, known) for e in sorted(mine, key=lambda e: e.ts) if e.kind not in meeting_k]
    switches = sum(1 for a, b in zip(seq, seq[1:]) if a != b)
    pr_k = {k.name for k in KINDS.values() if k.pr_action}
    my_prs = {(e.meta.get("repo"), e.meta.get("number") or e.meta.get("pr")) for e in mine if e.kind in pr_k}

    def count(*roles: str, cls: str) -> int:
        return sum(by_kind.get(k, 0) for k in kinds(*roles, cls=cls))

    out = {
        "meeting_minutes": _minutes(meeting_iv),
        "meeting_minutes_unknown": _minutes(unknown_iv),
        "meetings": len(meetings),
        "meetings_attended": len(attended),
        "meetings_unknown": len(unknown),
        "meetings_upcoming": len(upcoming),
        "meetings_missed": len(missed),
        "active_minutes": _minutes(active_iv),
        "ai_minutes": _minutes(ai_iv),  # agents time: wall-clock while any agent ran
        "ai_my_minutes": _minutes([iv for iv in (_clip(day, a, b) for a, b in my_ai_iv) if iv]),
        "agent_minutes_total": round(sum((b - a).total_seconds() for e in sessions
                                         for a, b in merge_intervals([(_dt(x), _dt(y)) for x, y in e.meta.get("spans", [])]))
                                     / 60),  # summed over sessions: parallel agents count each
        "agent_unattended_minutes": _minutes(subtract(ai_iv, active_iv)),  # agents ran, I did not
        "actions_while_away": sum(1 for e in mine if e.kind not in session_k | meeting_k and away(e)),
        "ai_sessions": count("session", cls=AI),
        "ai_sessions_automated": sum(1 for e in sessions if e.meta.get("automated")),
        "ai_prompts": sum(e.meta.get("n_prompts", 0) for e in sessions),  # typed by me
        "ai_agent_prompts": sum(e.meta.get("n_agent_prompts", 0) for e in sessions),
        "messages_sent": count("sent", cls=MESSENGER),
        "emails_sent": count("sent", cls=MAIL),
        "emails_received": count("received", cls=MAIL),
        "emails_received_unread": sum(1 for e in events if e.kind == "mail_received" and e.meta.get("unread")),
        "email_notifications": count("notification", cls=MAIL),
        "broadcasts": count("broadcast", cls=MESSENGER),
        "broadcasts_replied": sum(1 for e in events if e.meta.get("broadcast") == "replied"),
        "commits": count("commit", cls=VCS),
        "prs": len(my_prs),
        "pr_actions": sum(1 for e in mine if e.kind in pr_k),
        "writes_via_agent": sum(1 for e in mine if e.meta.get("via_agent")),
        "issues_touched": len({(e.source, e.meta.get("issue")) for e in events
                               if e.kind in kinds("created", "change", "comment", cls=TRACKER)}),
        "issues_viewed": len({(e.meta.get("site"), e.meta.get("page")) for e in events if e.kind == "issue_view"}),
        "browser_minutes": round(sum(e.meta.get("dwell_min", 0) for e in events if is_view(e))),
        "pages": count("edit", "comment", "activity", cls=WIKI),
        "first_activity": min(active).isoformat(timespec="minutes") if active else None,
        "last_activity": max(active).isoformat(timespec="minutes") if active else None,
        "context_switches": switches,
        "by_kind": dict(by_kind),
        "by_source": dict(by_source),
        "workstreams": {k: v for k, v in sorted(streams.items(), key=lambda kv: -len(kv[1]))},
    }
    if presence:
        out["mac_minutes"] = _minutes([iv for iv in (_clip(day, a, b) for a, b in mac_iv) if iv])
    # Token usage of AI sessions (only when the session logs carried it: old caches stay unchanged).
    ai = aggregate_day(events)
    if ai:
        out.update(ai_tokens=ai["tokens"], ai_weighted=ai["weighted"], ai_cache_hit=ai["cache_hit"],
                   ai_cost_usd=ai["cost_usd"], ai_signals=len(ai["signals"]), ai_usage=ai)
    return out


def _my_spans(e: Event) -> list[tuple[datetime, datetime]]:
    """My intervals in an AI session; caches older than meta.my_spans: the agent's spans."""
    raw = e.meta["my_spans"] if "my_spans" in e.meta else e.meta.get("spans", [])
    return [(_dt(a), max(_dt(b), _dt(a) + timedelta(minutes=1))) for a, b in raw]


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
