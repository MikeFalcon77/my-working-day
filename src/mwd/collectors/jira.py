"""Jira: only what I did myself — my changelog entries and my comments — plus issues I opened.

Rounds (all arguments come from config or previously fetched data):
  1. jira_search: candidate issues (involve me, updated in a widened window) + issue keys I opened
     in the browser that day (phase-1 `browser` events).
  2. jira_get_issue per candidate with expand=changelog and comments, update_history=false
     (so this collector never shows up in my Jira "recently viewed").
Events:
  jira_change   — changelog entries authored by me that day (status, due date, assignee, …)
  jira_comment  — comments authored by me that day
  jira_activity — others changed/commented an issue of mine that day (context only)
Views come from the `browser` source (jira_view) and are not duplicated here.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from ..config import render_template
from ..mcp_gateway import Gateway, ToolCall, objects_of as _objects_of
from ..models import Event, SourceResult, clip, stable_id
from ..timeutil import Day, parse_ts, to_local_iso

QUIET_FIELDS = {"Rank", "Workstate", "Account", "timeestimate", "timeoriginalestimate", "RemoteIssueLink"}


def _me(author: dict[str, Any] | None, me: str) -> bool:
    return bool(author) and me.lower() in ((author.get("email") or "").lower(), (author.get("name") or "").lower())


def describe_items(items: list[dict[str, Any]]) -> str:
    parts = []
    for it in items:
        f = it.get("field", "?")
        a, b = it.get("from_string"), it.get("to_string")
        if f == "status":
            parts.append(f"статус {a or '∅'} → {b or '∅'}")
        elif f in ("description", "summary", "Comment"):
            parts.append(f"{f} изменено")
        elif a or b:
            parts.append(f"{f}: {clip(a or '∅', 40)} → {clip(b or '∅', 40)}")
        else:
            parts.append(f)
    return "; ".join(parts)


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("jira", raw={"candidates": [], "from_browser": []})
    me = cfg["identity"]["email"]
    gw = Gateway(src, cfg["mcp_fetcher"])
    tv = day.template_vars()

    # Round 1: candidates.
    keys: dict[str, dict[str, Any]] = {}
    jql = render_template(src["candidate_jql"], tv)
    start, pages = 0, 0
    while pages < int(src.get("max_pages", 4)):
        out = gw.call_many([ToolCall("jira_search", {"jql": jql, "fields": "summary,status,updated", "limit": 50, "start_at": start})])[0]
        pages += 1
        if not out.ok:
            res.warnings.append(f"jira_search: {out.error}")
            if pages == 1:  # no candidate list at all: "nothing found" would be a lie
                res.status = "error"
            break
        data = next((d for d in _objects_of(out.payloads) if "issues" in d), None)
        res.raw.setdefault("search_pages", []).append(out.payloads if data is None else {k: data.get(k) for k in ("total", "start_at")})
        if data is None:  # never treat an unrecognised answer as "no issues"
            res.warnings.append(f"jira_search: unexpected response {str(out.payloads)[:200]}")
            res.status = "partial"
            break
        for it in data.get("issues") or []:
            keys[it["key"]] = it
        got = data.get("start_at", 0) + len(data.get("issues") or [])
        if got >= int(data.get("total", 0)) or not data.get("issues"):
            break
        start = got
    from_jql = len(keys)
    viewed = sorted({e.meta.get("page") for e in cfg.get("_context_events", []) if e.kind == "jira_view"} - {None})
    res.raw["from_browser"] = viewed
    for k in viewed:
        keys.setdefault(k, {"key": k})
    cap = int(src.get("max_issues", 150))
    browser_keys = [k for k in viewed]
    rest = [k for k in keys if k not in set(browser_keys)]
    cand = (browser_keys + rest)[:cap]  # opened-in-browser first, then JQL order
    if len(keys) > cap:
        res.warnings.append(f"{len(keys) - cap} candidate issues over max_issues={cap} skipped")
    res.raw["candidates"] = cand
    if not cand or res.status == "error":
        return res

    # Round 2: details with changelog + comments, without touching my view history.
    outs = gw.call_many([ToolCall("jira_get_issue", {
        "issue_key": k, "fields": "summary,status,updated,assignee,comment", "expand": "changelog",
        "comment_limit": 100, "update_history": False}) for k in cand], batch_size=int(src.get("batch_size", 6)))
    url_tpl = src.get("url_template", "")
    for key, out in zip(cand, outs):
        if not out.ok:
            res.warnings.append(f"jira_get_issue {key}: {out.error}")
            continue
        issue = next((d for d in _objects_of(out.payloads) if d.get("key")), None)
        if issue is None:
            res.warnings.append(f"jira_get_issue {key}: unexpected response {str(out.payloads)[:150]}")
            continue
        summary = issue.get("summary") or keys[key].get("summary") or ""
        url = url_tpl.format(key=key) if url_tpl else None
        status = (issue.get("status") or {}).get("name")
        base_meta = {"issue": key, "status": status}
        others: dict[str, set[str]] = defaultdict(set)
        others_last: datetime | None = None

        # My changelog entries, merged per minute (one edit often writes several entries).
        mine_by_minute: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ch in issue.get("changelogs") or []:
            ts = parse_ts(ch.get("created"))
            if not day.contains(ts):
                continue
            items = [i for i in ch.get("items") or [] if i.get("field") not in QUIET_FIELDS] or ch.get("items") or []
            if _me(ch.get("author"), me):
                mine_by_minute[to_local_iso(ts)[:16]].append({"ts": ts, "items": items})
            else:
                others[(ch.get("author") or {}).get("display_name") or "?"].update(i.get("field", "?") for i in items)
                others_last = max(others_last or ts, ts)
        for minute, group in sorted(mine_by_minute.items()):
            items = [i for g in group for i in g["items"]]
            status_change = any(i.get("field") == "status" for i in items)
            res.events.append(Event(
                id=stable_id("jira", key, "change", minute), source="jira", kind="jira_change",
                ts=to_local_iso(group[0]["ts"]), title=f"{key} {clip(summary, 90)} — {clip(describe_items(items), 140)}",
                body=describe_items(items), url=url, actor="me", tags=[key],
                meta={**base_meta, "fields": sorted({i.get('field') for i in items}), "status_change": status_change},
            ))
        for c in issue.get("comments") or []:
            ts = parse_ts(c.get("created"))
            if not day.contains(ts):
                continue
            if _me(c.get("author"), me):
                res.events.append(Event(
                    id=stable_id("jira", key, "comment", c.get("created")), source="jira", kind="jira_comment",
                    ts=to_local_iso(ts), title=f"{key} комментарий: {clip(c.get('body'), 100)}",
                    body=clip(c.get("body"), 600), url=url, actor="me", tags=[key], meta=base_meta,
                ))
            else:
                others[(c.get("author") or {}).get("display_name") or "?"].add("comment")
                others_last = max(others_last or ts, ts)
        if others:
            upd = others_last or day.start  # last change by others within the day
            who = "; ".join(f"{n}: {', '.join(sorted(f))}" for n, f in sorted(others.items()))
            res.events.append(Event(
                id=stable_id("jira", key, "others", day.iso), source="jira", kind="jira_activity",
                ts=to_local_iso(max(min(upd, day.end - timedelta(seconds=1)), day.start)),
                title=f"{key} {clip(summary, 90)} — изменили другие",
                body=clip(who, 400), url=url, tags=[key], meta={**base_meta, "context_only": True, "by": sorted(others)},
            ))
    if gw.used:
        res.warnings.insert(0, f"transport: {gw.used}; candidates: {len(cand)} (JQL {from_jql}, browser {len(viewed)})")
    if res.status != "error" and any(w.startswith(("jira_get_issue", "jira_search")) for w in res.warnings):
        res.status = "partial"
    return res
