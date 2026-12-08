"""Entities of the history graph, extracted from events by exact keys only (no fuzzy matching, no LLM).

Product-specific keys (gh:…, bb:…, jira:…, chats) come from each provider's hooks (sources/provider.py);
meetings and AI sessions are handled here by class.

An event is linked to the things it is about (role "subject"), the things it references by URL or key
("mention"), and — for writes posted by an AI agent — to the session that made it ("agent_session").
Two entities are related when they appear in the same event; that is computed by query, not stored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from . import sources
from .models import ISSUE_KEY_RE, Event
from .sources.classes import AI, BROWSER, CALENDAR, CODE_REVIEW, MESSENGER, SUBJECT_ROLES, TRACKER, VCS

# "отв"/"пер" are the Russian Outlook reply/forward prefixes: they match real subjects, keep them.
MEETING_NOISE_RE = re.compile(r"^(?:(?:re|fw|fwd|отв|пер)\s*:\s*)+", re.I)
# "открыл" is the old Russian view label: kept so titles in old history DBs are still cleaned.
VIEW_PREFIX_RE = re.compile(r"^(?:opened|открыл) [^:]{1,30}:\s*")
PAGE_SUFFIX_RE = re.compile(r"\s+·\s+(?:Pull Request|Issue) #\d+.*$|\s+-\s+(?:[\w .]+\s)?(?:Jira|Bitbucket)$", re.I)


def clean_title(title: str, key: str = "") -> str:
    """'opened Jira: [ABC-1223] Scanner - Example JIRA' / 'ABC-1 Summary — Fix Version: …' -> 'Scanner'."""
    t = PAGE_SUFFIX_RE.sub("", VIEW_PREFIX_RE.sub("", title or "")).strip()
    t = re.sub(r"\s+by [\w-]+$", "", t)  # GitHub page title: "<title> by <author>"
    # Event titles: "closed issue #5671 …", "issue #5643 …", "Pull Request #298: …"
    t = re.sub(r"^(?:[a-z]+\s+){0,2}(?:issue|PR|pull request)\s+#\d+:?\s*", "", t, flags=re.I)
    if key:
        t = re.sub(rf"^\[?{re.escape(key)}\]?[:\s]*", "", t)
        t = t.split(" — ", 1)[0]  # Jira event titles append the change after an em dash
    return t.strip()


@dataclass(frozen=True)
class Link:
    event_id: str
    key: str
    type: str
    title: str
    url: str
    role: str  # subject | mention | agent_session
    weak_title: bool = False  # page titles from browser history: used only when nothing better is known


def repo_name(repo: str) -> str:
    """'org/widgets', 'fork/widgets', 'PROJ/widgets' and a local 'widgets' checkout are one repository."""
    return str(repo).rstrip("/").split("/")[-1].lower()


def meeting_key(title: str) -> str:
    t = MEETING_NOISE_RE.sub("", title or "").strip().lower()
    return "meeting:" + re.sub(r"\s+", " ", t)


def _num(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


class Acc:
    """Links of one event; a stronger role (subject > agent_session > mention) wins for the same key."""

    def __init__(self, ev: Event):
        self.ev = ev
        self.links: dict[str, Link] = {}

    def add(self, key: str, type_: str, title: str = "", url: str = "", role: str = "mention",
            weak: bool = False) -> None:
        old = self.links.get(key)
        rank = {"subject": 2, "agent_session": 1, "mention": 0}
        if old and rank[old.role] >= rank[role]:
            return
        self.links[key] = Link(self.ev.id, key, type_, title or (old.title if old else ""),
                               url or (old.url if old else ""), role, weak and bool(title))


# ---- class defaults: used when a provider has no hook of its own; they read the META contract (classes.py)
def _entity_type(p: Any, cls: str) -> tuple[str, Any] | None:
    for role in SUBJECT_ROLES.get(cls, ()):
        for t, et in p.entity_types.items():
            if et.role == role:
                return t, et
    return None


def class_subject(p: Any, k: Any, e: Event, acc: Acc) -> None:
    m = e.meta
    if k.cls == VCS and m.get("repo"):
        acc.add(f"repo:{repo_name(m['repo'])}", "repo", repo_name(m["repo"]), role="subject")
        return
    te = _entity_type(p, k.cls)
    if not te:
        return
    t, et = te
    if k.cls == TRACKER and m.get("issue"):
        title = "" if k.role == "comment" else clean_title(e.title, m["issue"])
        acc.add(f"{et.prefix}:{m['issue']}", t, title, e.url or "", "subject")
    elif k.cls == CODE_REVIEW:
        repo, n = str(m.get("repo") or ""), _num(m.get("number") if m.get("number") is not None else m.get("pr"))
        if repo and n is not None:
            acc.add(f"repo:{repo_name(repo)}", "repo", repo_name(repo), role="subject")
            acc.add(f"{et.prefix}:{repo.lower()}#{n}", t, clean_title(e.title), e.url or "", "subject")
    elif k.cls == MESSENGER and m.get("chat_id"):
        acc.add(f"{et.prefix}:{m['chat_id']}", t, str(m.get("chat") or ""), role="subject")


def class_view(tp: Any, target_cls: str, e: Event, page: str, acc: Acc) -> None:
    te = _entity_type(tp, target_cls)
    if not te:
        return
    t, et = te
    if target_cls == TRACKER:
        acc.add(f"{et.prefix}:{page}", t, clean_title(e.title, page), e.url or "", "subject", weak=True)
    elif target_cls == CODE_REVIEW and "#" in page:
        r, num = page.split("#", 1)
        acc.add(f"{et.prefix}:{r.lower()}#{num}", t, clean_title(e.title), e.url or "", "subject", weak=True)


def issue_key_mentions(p: Any, text: str, e: Event, acc: Acc, ctx: "Ctx") -> None:
    """ABC-12 in text or branch names, for projects of issue-key trackers (ADR-0011 is not an issue)."""
    te = _entity_type(p, TRACKER)
    if not te:
        return
    t, et = te
    for key in sorted(set(ISSUE_KEY_RE.findall(f"{text} {e.meta.get('branch') or ''}"))):
        if sources.owns(et.prefix, key.split("-")[0], ctx.projects):
            acc.add(f"{et.prefix}:{key}", t, url="")


def _texts(e: Event) -> str:
    links = e.meta.get("links") or []
    return " ".join([e.title or "", e.body or "", e.url or "", *map(str, links if isinstance(links, list) else [])])


@dataclass(frozen=True)
class Ctx:
    projects: set[str]  # project keys of issue-key trackers: "ABC" and "jira:ABC" (whose it is, sources.owns)


def extract_event(e: Event, projects: set[str], sessions_by_label: dict[str, str]) -> list[Link]:
    acc = Acc(e)
    m = e.meta
    k = sources.kind_of(e)
    cls = k.cls if k else None

    # --- subject: what the event is about ---
    p = sources.get(e.source)
    if p and p.subject:  # repo/PR/issue/chat of the provider's own events
        p.subject(e, acc)
    elif p and k:
        class_subject(p, k, e, acc)
    if cls == CALENDAR or e.kind == "meeting":
        acc.add(meeting_key(e.title), "meeting", e.title or "", role="subject")
    elif cls == AI or e.kind == "ai_session":
        sid = m.get("session_id")
        if sid:
            acc.add(f"session:{sid}", "session", e.title or "", role="subject")
        if m.get("project"):
            acc.add(f"repo:{repo_name(m['project'])}", "repo", repo_name(m["project"]), role="subject")
        for _ts, target, what in m.get("agent_writes") or []:
            tp = sources.get(target)
            if tp and tp.agent_write_subject:
                tp.agent_write_subject(what, acc)
    elif cls == BROWSER and m.get("page") and m.get("site"):
        tp = sources.get(str(m["site"]))
        if tp and tp.view_subject:
            tp.view_subject(e, str(m["page"]), acc)
        elif tp and k.target_cls:
            class_view(tp, k.target_cls, e, str(m["page"]), acc)

    # --- mentions: URLs and issue keys in text ---
    text = _texts(e)
    ctx = Ctx(projects)
    for prov in sources.providers().values():
        if prov.mentions:
            prov.mentions(text, e, acc, ctx)
        elif prov.issue_keys:
            issue_key_mentions(prov, text, e, acc, ctx)

    # --- the AI session that posted this write ---
    sid = sessions_by_label.get(str(m.get("agent_session") or "")) or sessions_by_label.get(str(m.get("via_agent") or ""))
    if sid:
        acc.add(f"session:{sid}", "session", role="agent_session")
    return list(acc.links.values())


def extract_day(events: list[Event], projects: set[str]) -> list[Link]:
    # Sessions are found by event id (new data: meta.agent_session) or by the via_agent label (old caches).
    sessions: dict[str, str] = {}
    for e in events:
        if e.kind == "ai_session" and e.meta.get("session_id"):
            sessions[e.id] = e.meta["session_id"]
            sessions.setdefault(f"{e.source}: {(e.title or '')[:60]}", e.meta["session_id"])
    from .stats import known_projects

    projects = set(projects) | known_projects(events)  # the day's own tracker events say whose a project is
    return [link for e in events for link in extract_event(e, projects, sessions)]
