"""Shared logic of Tracker-class collectors (Jira, YouTrack, …): an issue's history -> events.

An adapter only fetches and normalises; this module decides what is mine and how it is shown:
  issue_created  — I created the issue (trackers that report it)
  issue_change   — my field changes, merged per minute (one edit often writes several entries)
  issue_comment  — my comments
  issue_activity — others changed/commented the issue that day (context only, one event per issue)

Normalised input (one issue):
  Change:  ts (aware datetime), mine (bool), who (display name), items [{field, from_string, to_string}]
  Comment: ts, mine, who, body, id (stable id part: the raw created timestamp or the comment id)
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..models import Event, clip, stable_id
from ..timeutil import Day, to_local_iso

# Noise fields of Jira (rank drag-and-drop, time tracking): not shown, unless they are all a change has.
QUIET_FIELDS = {"Rank", "Workstate", "Account", "timeestimate", "timeoriginalestimate", "RemoteIssueLink"}


@dataclass
class Change:
    ts: datetime
    mine: bool
    who: str = "?"
    items: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Comment:
    ts: datetime
    mine: bool
    id: Any  # part of the stable event id (Jira: the raw `created` string)
    who: str = "?"
    body: str = ""


def describe_items(items: list[dict[str, Any]], status_field: str = "status") -> str:
    parts = []
    for it in items:
        f = it.get("field", "?")
        a, b = it.get("from_string"), it.get("to_string")
        if f == status_field:
            parts.append(f"status {a or '∅'} → {b or '∅'}")
        elif f in ("description", "summary", "Comment"):
            parts.append(f"{f} changed")
        elif a or b:
            parts.append(f"{f}: {clip(a or '∅', 40)} → {clip(b or '∅', 40)}")
        else:
            parts.append(f)
    return "; ".join(parts)


def issue_events(source: str, day: Day, key: str, summary: str, url: str | None, status: str | None,
                 changes: list[Change], comments: list[Comment], status_field: str = "status",
                 quiet: set[str] = QUIET_FIELDS, created: datetime | None = None,
                 extra_meta: dict[str, Any] | None = None) -> list[Event]:
    """Events of one issue for the day: my changes and comments, plus one context event for others' activity.
    created: when I created the issue (if the tracker reports it) -> issue_created."""
    out: list[Event] = []
    base_meta = {"issue": key, "status": status, **(extra_meta or {})}
    if created is not None and day.contains(created):
        out.append(Event(
            id=stable_id(source, key, "created"), source=source, kind="issue_created", ts=to_local_iso(created),
            title=f"{key} {clip(summary, 90)} — created", url=url, actor="me", tags=[key], meta=dict(base_meta),
        ))
    others: dict[str, set[str]] = defaultdict(set)
    others_last: datetime | None = None

    mine_by_minute: dict[str, list[tuple[datetime, list[dict[str, Any]]]]] = defaultdict(list)
    for ch in changes:
        if not day.contains(ch.ts):
            continue
        items = [i for i in ch.items if i.get("field") not in quiet] or ch.items
        if ch.mine:
            mine_by_minute[to_local_iso(ch.ts)[:16]].append((ch.ts, items))
        else:
            others[ch.who or "?"].update(i.get("field", "?") for i in items)
            others_last = max(others_last or ch.ts, ch.ts)
    for minute, group in sorted(mine_by_minute.items()):
        items = [i for _, its in group for i in its]
        desc = describe_items(items, status_field)
        out.append(Event(
            id=stable_id(source, key, "change", minute), source=source, kind="issue_change",
            ts=to_local_iso(group[0][0]), title=f"{key} {clip(summary, 90)} — {clip(desc, 140)}",
            body=desc, url=url, actor="me", tags=[key],
            meta={**base_meta, "fields": sorted({i.get('field') for i in items}),
                  "status_change": any(i.get("field") == status_field for i in items)},
        ))
    for c in comments:
        if not day.contains(c.ts):
            continue
        if c.mine:
            out.append(Event(
                id=stable_id(source, key, "comment", c.id), source=source, kind="issue_comment",
                ts=to_local_iso(c.ts), title=f"{key} comment: {clip(c.body, 100)}",
                body=clip(c.body, 600), url=url, actor="me", tags=[key], meta=dict(base_meta),
            ))
        else:
            others[c.who or "?"].add("comment")
            others_last = max(others_last or c.ts, c.ts)
    if others:
        upd = others_last or day.start  # last change by others within the day
        who = "; ".join(f"{n}: {', '.join(sorted(f))}" for n, f in sorted(others.items()))
        out.append(Event(
            id=stable_id(source, key, "others", day.iso), source=source, kind="issue_activity",
            ts=to_local_iso(max(min(upd, day.end - timedelta(seconds=1)), day.start)),
            title=f"{key} {clip(summary, 90)} — changed by others",
            body=clip(who, 400), url=url, tags=[key], meta={**base_meta, "context_only": True, "by": sorted(others)},
        ))
    return out


def viewed_in_browser(cfg: dict[str, Any], site: str) -> list[str]:
    """Issue ids of this tracker opened in the browser that day (phase-1 `browser` events, meta.site)."""
    return sorted({e.meta.get("page") for e in cfg.get("_context_events", [])
                   if e.kind == "issue_view" and e.meta.get("site") == site} - {None})
