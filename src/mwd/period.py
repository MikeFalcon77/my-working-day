"""Period report (week / month / range) over the history store. Pure, deterministic aggregation."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from . import sources
from .sources.classes import BROWSER, CALENDAR, CODE_REVIEW, STATE_ROLES, TRACKER
from .store import Store


def _types(*roles: str) -> set[str]:
    return {t for t, et in sources.entity_types().items() if et.role in roles}

# Daily metrics taken from each day's stats.json, in display order.
METRICS = [
    ("active_minutes", "My active time", "min"),
    ("meeting_minutes", "Meetings (actual)", "min"),
    ("ai_minutes", "Agents time", "min"),
    ("agent_unattended_minutes", "…agents without me", "min"),
    ("mac_minutes", "At the Mac", "min"),
    ("messages_sent", "Messages", "n"),
    ("pr_actions", "PR actions", "n"),
    ("own_pr_actions", "…in my PRs", "n"),
    ("review_actions", "…in others' PRs", "n"),
    ("writes_via_agent", "Via agent", "n"),
    ("context_switches", "Context switches", "n"),
    ("ai_weighted", "AI tokens (weighted)", "tok"),
    ("ai_cache_hit", "AI: cache hit", "pct"),
]
WORK_ROLES = ("pr", "issue", "ticket")  # entity roles (Provider.entity_types) that are work items
CLOSED_PR = {"merged", "closed", "declined"}
CLOSED_TICKET = {"closed", "done", "resolved", "cancelled", "canceled", "rejected", "released", "verified",
               "won't do", "won't fix", "duplicate", "fixed", "obsolete", "can't reproduce", "incomplete"}
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]


@dataclass(frozen=True)
class Period:
    id: str
    kind: str  # week | month | range
    label: str
    start: date
    end: date  # inclusive

    @property
    def days(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range((self.end - self.start).days + 1)]

    def previous(self) -> "Period":
        if self.kind == "month":
            last = self.start - timedelta(days=1)
            return month_of(last)
        n = (self.end - self.start).days + 1
        if self.kind == "week":
            return week_of(self.start - timedelta(days=7))
        s = self.start - timedelta(days=n)
        return Period(f"period-{s}_{self.start - timedelta(days=1)}", "range", "", s, self.start - timedelta(days=1))


def week_of(d: date) -> Period:
    start = d - timedelta(days=d.weekday())
    y, w, _ = start.isocalendar()
    end = start + timedelta(days=6)
    return Period(f"week-{y}-W{w:02d}", "week", f"Week {w} · {start:%d.%m}–{end:%d.%m.%Y}", start, end)


def month_of(d: date) -> Period:
    start = d.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return Period(f"month-{start:%Y-%m}", "month", f"{MONTHS[start.month - 1].capitalize()} {start.year}", start, end)


def range_of(a: date, b: date) -> Period:
    return Period(f"period-{a}_{b}", "range", f"{a:%d.%m.%Y}–{b:%d.%m.%Y}", a, b)


def _hours(iso: str | None, day_start: str | None) -> float | None:
    """Clock time relative to the working day's calendar date: 01:20 next day -> 25.33."""
    if not iso or not day_start:
        return None
    t, d0 = datetime.fromisoformat(iso), datetime.fromisoformat(day_start)
    base = d0.replace(hour=0, minute=0, second=0, microsecond=0)
    return round((t - base).total_seconds() / 3600, 2)


def _meta(row: Any) -> dict[str, Any]:
    try:
        return json.loads(row["meta"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


def entity_facts(rows: list[Any], me_login: str, me_name: str) -> dict[str, dict[str, Any]]:
    """Per entity, over ALL history: author, latest status, whether I opened it."""
    facts: dict[str, dict[str, Any]] = defaultdict(dict)
    me = {x.lower() for x in (me_login, me_name) if x}
    ticket_sources = {n for n, p in sources.providers().items() if any(et.role == "ticket" for et in p.entity_types.values())}
    for r in rows:  # ordered by ts
        f = facts[r["entity_key"]]
        if r["role"] != "subject":
            continue
        m = _meta(r)
        # "I opened it" is hard evidence; an author name (Bitbucket display names may be spelled
        # differently from identity.name) must not overrule it. Re-opening is not authorship.
        if r["mine"] and str(m.get("action") or "").lower() == "opened":
            f["author"], f["mine"], f["opened_by_me"] = me_login or me_name, True, True
        author = m.get("author")
        if author and not f.get("opened_by_me"):
            f["author"] = author
            f["mine"] = str(author).lower() in me
        state = None
        k = sources.kind_of(r["kind"], r["source"])
        cls, role = (k.cls, k.role) if k else ("", "")
        action = str(m.get("action") or "").lower()
        if r["source"] in ticket_sources and "resolved" in m:  # trackers that report it (YouTrack): any state name
            f["resolved"] = bool(m["resolved"])
        if r["source"] in ticket_sources and m.get("status"):
            state = str(m["status"])
        elif cls == CODE_REVIEW and role in STATE_ROLES:  # pr_merged / pr_closed
            state = STATE_ROLES[role]
        elif cls in (CODE_REVIEW, TRACKER) and role in ("opened", "created", "change") and action in ("closed", "reopened"):
            state = "open" if action == "reopened" else "closed"
        elif m.get("state"):
            state = str(m["state"])
        if state:
            f["status"] = state.lower()
            f["status_date"] = r["date"]
    return facts


def build_period(store: Store, period: Period, cfg: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    today = today or date.today()
    s, e = period.start.isoformat(), period.end.isoformat()
    ident = cfg["identity"]
    day_rows = {r["date"]: r for r in store.days_in(s, e)}
    events = store.events_in(s, e)

    # ---- entities of the period ----
    ee = store.db.execute(
        "SELECT ee.date, ee.event_id, ee.entity_key, ee.role, ev.mine, ev.via_agent, ev.source, ev.kind "
        "FROM event_entities ee JOIN events ev ON ev.date = ee.date AND ev.id = ee.event_id "
        "WHERE ee.date BETWEEN ? AND ?", (s, e)).fetchall()
    per: dict[str, dict[str, Any]] = defaultdict(lambda: {"days": defaultdict(lambda: {"act": 0, "view": 0, "ctx": 0}),
                                                          "act": 0, "view": 0, "agent": 0, "ctx": 0})
    for r in ee:
        p = per[r["entity_key"]]
        cell = p["days"][r["date"]]
        if not r["mine"]:
            cell["ctx"] += 1
            p["ctx"] += 1
        elif getattr(sources.kind_of(r["kind"], r["source"]), "cls", None) == BROWSER:
            cell["view"] += 1
            p["view"] += 1
        else:
            cell["act"] += 1
            p["act"] += 1
            p["agent"] += int(bool(r["via_agent"]))
    keys = list(per)
    work_prefixes, pr_prefixes = sources.prefixes(*WORK_ROLES), sources.prefixes("pr")
    pr_sources = {n for n, p in sources.providers().items() if any(et.role == "pr" for et in p.entity_types.values())}
    facts = entity_facts(store.entity_events(k for k in keys if k.split(":")[0] in work_prefixes),
                         ident.get("github_login", ""), ident.get("name", ""))

    # ---- own vs others' PR actions per day ----
    own_by_day: dict[str, int] = defaultdict(int)
    rev_by_day: dict[str, int] = defaultdict(int)
    seen: set[tuple[str, str]] = set()
    for r in ee:
        if r["mine"] and r["role"] == "subject" and r["source"] in pr_sources and \
                r["entity_key"].split(":")[0] in pr_prefixes and (r["date"], r["event_id"]) not in seen:
            f = facts.get(r["entity_key"], {})
            if "mine" not in f:
                continue
            seen.add((r["date"], r["event_id"]))
            (own_by_day if f["mine"] else rev_by_day)[r["date"]] += 1

    # ---- daily series ----
    days = []
    for d in period.days:
        iso = d.isoformat()
        row = day_rows.get(iso)
        st = json.loads(row["stats"]) if row and row["stats"] else {}
        sm = json.loads(row["summary"]) if row and row["summary"] else {}
        vals = {k: st.get(k) for k, *_ in METRICS if k in st}
        vals["own_pr_actions"] = own_by_day.get(iso, 0) if row else None
        vals["review_actions"] = rev_by_day.get(iso, 0) if row else None
        days.append({
            "date": iso, "weekday": WEEKDAYS[d.weekday()], "has_data": bool(row), "future": d > today,
            "worked": bool(st.get("active_minutes")), "values": vals if row else {},
            "window": [_hours(st.get("first_activity"), row["day_start"] if row else None),
                       _hours(st.get("last_activity"), row["day_start"] if row else None)] if row else [None, None],
            "headline": sm.get("headline", ""),
            "sources": json.loads(row["sources"]) if row else {},
        })

    totals = _totals(days)
    prev = period.previous()
    prev_days = [{"values": json.loads(r["stats"] or "{}") | {"own_pr_actions": None, "review_actions": None},
                  "worked": bool(json.loads(r["stats"] or "{}").get("active_minutes")), "has_data": True}
                 for r in store.days_in(prev.start.isoformat(), prev.end.isoformat())]
    prev_totals = _totals(prev_days)
    for k, t in totals.items():
        pt = prev_totals.get(k)
        t["prev_avg"] = pt["avg"] if pt else None
        t["delta_pct"] = (round((t["avg"] - pt["avg"]) / pt["avg"] * 100) if pt and pt["avg"] else None)

    # ---- entity table ----
    links = store.links_in(s, e)
    neigh: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for r in links:
        for a, b in ((r["a"], r["b"]), (r["b"], r["a"])):
            if not b.startswith("repo:"):
                neigh[a].append((r["n"], b))
    titles = {r["key"]: r for r in store.db.execute(
        f"SELECT * FROM entities WHERE key IN ({','.join('?' * len(keys))})", keys).fetchall()} if keys else {}

    def ent(k: str) -> dict[str, Any]:
        row = titles.get(k)
        p, f = per[k], facts.get(k, {})
        first, last = (row["first_date"], row["last_date"]) if row else (None, None)
        return {
            "key": k, "type": row["type"] if row else k.split(":")[0], "title": (row["title"] if row else "") or "",
            "url": (row["url"] if row else "") or "", "act": p["act"], "view": p["view"], "agent": p["agent"],
            "ctx": p["ctx"], "days": {d: dict(c) for d, c in p["days"].items()},
            "days_active": sum(1 for c in p["days"].values() if c["act"] or c["view"]),
            "first_date": first, "last_date": last,
            "lifetime_days": (date.fromisoformat(last) - date.fromisoformat(first)).days + 1 if first and last else None,
            "status": f.get("status"), "author": f.get("author"), "my_item": f.get("mine"),
            **({"resolved": f["resolved"]} if "resolved" in f else {}),
            "links": [{"key": b, "n": n, "title": (titles.get(b)["title"] if titles.get(b) else "") or ""}
                      for n, b in sorted(neigh.get(k, []), reverse=True)[:6]],
        }

    work_types = _types(*WORK_ROLES)
    work = [ent(k) for k in keys if (titles.get(k)["type"] if titles.get(k) else "") in work_types
            and (per[k]["act"] or per[k]["view"])]
    work.sort(key=lambda x: (-x["days_active"], -x["act"], -x["view"], x["key"]))

    repos = [ent(k) for k in keys if k.startswith("repo:") and per[k]["act"]]
    repos.sort(key=lambda x: (-x["days_active"], -x["act"]))
    chats = [ent(k) for k in keys if k.split(":")[0] in sources.prefixes("chat") and per[k]["act"]]
    chats.sort(key=lambda x: (-x["act"], x["key"]))

    # ---- meetings by series ----
    series: dict[str, dict[str, Any]] = {}
    for r in events:
        if getattr(sources.kind_of(r["kind"], r["source"]), "cls", None) != CALENDAR:
            continue
        m = _meta(r)
        if r["ts"] and datetime.fromisoformat(r["ts"]).date() > today:
            continue
        from .entities import meeting_key

        k = meeting_key(r["title"])
        x = series.setdefault(k, {"key": k, "title": r["title"], "n": 0, "attended": 0, "missed": 0,
                                  "unknown": 0, "minutes": 0, "dates": []})
        x["n"] += 1
        x["dates"].append(r["date"])
        att = m.get("attendance", "unknown")
        x["attended" if att == "attended" else "missed" if att == "missed" else "unknown"] += 1
        if att == "attended":
            x["minutes"] += int(float(m.get("call_minutes") or 0))
    meetings = sorted(series.values(), key=lambda x: (-x["n"], -x["minutes"]))

    # ---- tails: open items, judged at the period end ----
    ref = min(period.end, today)
    my_open, tickets_open = [], []
    pr_types, ticket_types = _types("pr"), _types("ticket")
    for x in work:
        last_mine = max((d for d, c in x["days"].items() if c["act"]), default=None)
        x["last_mine"] = last_mine
        x["idle_days"] = (ref - date.fromisoformat(last_mine)).days if last_mine else None
        st = (x["status"] or "").lower()
        if x["type"] in pr_types and x["my_item"] and st not in CLOSED_PR:
            my_open.append(x)
        elif x["type"] in ticket_types and x["act"] and st and st not in CLOSED_TICKET and not x.get("resolved"):
            tickets_open.append(x)
    my_open.sort(key=lambda x: -(x["idle_days"] or 0))
    tickets_open.sort(key=lambda x: -(x["idle_days"] or 0))

    return {
        "ai": ai_period(day_rows),
        "id": period.id, "kind": period.kind, "label": period.label,
        "start": s, "end": e, "prev": {"start": prev.start.isoformat(), "end": prev.end.isoformat(),
                                       "label": prev.label, "days_with_data": len(prev_days)},
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "metrics": [{"key": k, "label": lbl, "unit": u} for k, lbl, u in METRICS],
        "days": days, "totals": totals,
        "days_with_data": sum(d["has_data"] for d in days), "worked_days": sum(d["worked"] for d in days),
        "work_items": work, "repos": repos, "chats": chats, "meetings": meetings,
        "tails": {"my_open_prs": my_open, "tickets_open": tickets_open},
        "pr_split": {"own": sum(own_by_day.values()), "others": sum(rev_by_day.values())},
        "usual_hours": usual_hours(ident.get("usual_hours")),
    }


def ai_period(day_rows: dict[str, Any]) -> dict[str, Any] | None:
    """AI token usage over the period, merged from each day's stats.ai_usage."""
    from collections import Counter

    tot: Counter[str] = Counter()
    by_act: Counter[str] = Counter()
    nc: Counter[str] = Counter()
    subs: Counter[str] = Counter()
    by_project: Counter[str] = Counter()
    sig: Counter[str] = Counter()
    sessions, limit, cost, priced, n = [], 0.0, 0.0, False, 0
    for d, row in sorted(day_rows.items()):
        ai = (json.loads(row["stats"] or "{}") or {}).get("ai_usage")
        if not ai:
            continue
        n += 1
        tot.update({k: ai.get(k) or 0 for k in ("calls", "tokens", "weighted", "fresh", "cache_write", "cache_read", "output")})
        by_act.update(ai.get("by_activity") or {})
        nc.update(ai.get("new_context") or {})
        subs.update(ai.get("subagents") or {})
        sig.update(x["kind"] for x in ai.get("signals") or [])
        limit += ai.get("codex_limit_pct") or 0
        if ai.get("cost_usd") is not None:
            cost, priced = cost + ai["cost_usd"], True
        for r in ai.get("sessions") or []:
            m = re.match(r"\[([^\]]+)\]", r["title"])
            by_project[m[1] if m else "?"] += r["weighted"]
            sessions.append(r | {"date": d})
    if not n:
        return None
    inputs = tot["fresh"] + tot["cache_write"] + tot["cache_read"]
    return {
        "days": n, **dict(tot), "cache_hit": round(tot["cache_read"] / inputs, 3) if inputs else None,
        "cost_usd": round(cost, 2) if priced else None, "codex_limit_pct": round(limit, 1) or None,
        "by_activity": dict(by_act.most_common()), "new_context": dict(nc.most_common()),
        "subagents": dict(subs.most_common()), "by_project": dict(by_project.most_common()),
        "signals": dict(sig.most_common()),
        "top_sessions": sorted(sessions, key=lambda r: -r["weighted"])[:10],
    }


def usual_hours(spec: str | None) -> list[float] | None:
    """'09:30–01:30' -> [9.5, 25.5] (an end before the start is after midnight)."""
    m = re.match(r"\s*(\d{1,2}):(\d{2})\s*[–—-]\s*(\d{1,2}):(\d{2})", spec or "")
    if not m:
        return None
    a = int(m[1]) + int(m[2]) / 60
    b = int(m[3]) + int(m[4]) / 60
    return [a, b + 24 if b <= a else b]


def _totals(days: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Sum and per-worked-day average; days without data are excluded (missing is not zero)."""
    out: dict[str, dict[str, Any]] = {}
    worked = [d for d in days if d.get("has_data") and d.get("worked")]
    for k, *_ in METRICS:
        vals = [d["values"].get(k) for d in worked if d["values"].get(k) is not None]
        if not vals:
            continue
        out[k] = {"sum": sum(vals), "avg": round(sum(vals) / len(vals), 1), "n": len(vals)}
    return out
