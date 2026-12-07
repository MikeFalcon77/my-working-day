"""Entities of the history graph, extracted from events by exact keys only (no fuzzy matching, no LLM).

An event is linked to the things it is about (role "subject"), the things it references by URL or key
("mention"), and — for writes posted by an AI agent — to the session that made it ("agent_session").
Two entities are related when they appear in the same event; that is computed by query, not stored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .linking import NUM_RE, REPO_RE
from .models import JIRA_KEY_RE, Event

GH_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(pull|issues)/(\d+)")
BB_URL_RE = re.compile(r"https?://[\w.-]+(?:/[\w.-]+)*?/projects/([\w.-]+)/repos/([\w.-]+)/pull-requests/(\d+)"
                       r"|https?://bitbucket\.org/([\w.-]+)/([\w.-]+)/pull-requests/(\d+)", re.I)
JIRA_URL_RE = re.compile(r"/browse/([A-Z][A-Z0-9]+-\d+)")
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


class _Acc:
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


def _gh(acc: _Acc, repo: str, n: int, kind: str, title: str = "", role: str = "mention", weak: bool = False) -> None:
    url = f"https://github.com/{repo}/{'issues' if kind == 'issue' else 'pull'}/{n}"
    acc.add(f"gh:{repo.lower()}#{n}", "gh_" + kind, title, url, role, weak)


def _texts(e: Event) -> str:
    links = e.meta.get("links") or []
    return " ".join([e.title or "", e.body or "", e.url or "", *map(str, links if isinstance(links, list) else [])])


def extract_event(e: Event, jira_projects: set[str], sessions_by_label: dict[str, str]) -> list[Link]:
    acc = _Acc(e)
    m = e.meta
    repo = str(m.get("repo") or "")
    n = _num(m.get("number"))

    # --- subject: what the event is about ---
    if e.source == "github" and repo:
        acc.add(f"repo:{repo_name(repo)}", "repo", repo_name(repo), role="subject")
        if n is not None:
            is_issue = e.kind.startswith("issue") or "/issues/" in (e.url or "")
            _gh(acc, repo, n, "issue" if is_issue else "pr", str(m.get("pr_title") or "") if not is_issue
                else clean_title(e.title), "subject")
    elif e.source == "bitbucket" and repo and _num(m.get("pr")) is not None:
        acc.add(f"repo:{repo_name(repo)}", "repo", repo_name(repo), role="subject")
        acc.add(f"bb:{repo.lower()}#{_num(m.get('pr'))}", "bb_pr", clean_title(e.title), e.url or "", "subject")
    elif e.source == "git" and repo:
        acc.add(f"repo:{repo_name(repo)}", "repo", repo_name(repo), role="subject")
    elif e.source == "jira" and m.get("issue"):
        title = "" if e.kind == "jira_comment" else clean_title(e.title, m["issue"])
        acc.add(f"jira:{m['issue']}", "jira", title, e.url or "", "subject")
    elif e.kind == "meeting":
        acc.add(meeting_key(e.title), "meeting", e.title or "", role="subject")
    elif e.kind == "ai_session":
        sid = m.get("session_id")
        if sid:
            acc.add(f"session:{sid}", "session", e.title or "", role="subject")
        if m.get("project"):
            acc.add(f"repo:{repo_name(m['project'])}", "repo", repo_name(m["project"]), role="subject")
        for _ts, target, what in m.get("agent_writes") or []:
            r = REPO_RE.search(what)
            num = NUM_RE.search(what)
            if target == "github" and r and num:
                _gh(acc, r.group(1) or r.group(2), int(num.group(1) or num.group(2)),
                    "issue" if re.search(r"\bissue\b|/issues/", what) else "pr")
    elif e.source == "browser" and m.get("page"):
        page = str(m["page"])
        if e.kind == "gh_view" and "#" in page:
            r, num = page.split("#", 1)
            _gh(acc, r, int(num), "issue" if "/issues/" in (e.url or "") else "pr", clean_title(e.title),
                role="subject", weak=True)
        elif e.kind == "bb_pr_view" and "#" in page:
            r, num = page.split("#", 1)
            acc.add(f"bb:{r.lower()}#{num}", "bb_pr", clean_title(e.title), e.url or "", "subject", weak=True)
        elif e.kind == "jira_view":
            acc.add(f"jira:{page}", "jira", clean_title(e.title, page), e.url or "", "subject", weak=True)
    if m.get("chatId"):
        acc.add(f"teams:{m['chatId']}", "teams_chat", "", role="subject")
    if m.get("chat_id"):
        acc.add(f"tg:{m['chat_id']}", "tg_chat", str(m.get("chat") or ""), role="subject")

    # --- mentions: URLs and Jira keys in text ---
    text = _texts(e)
    for r, kind, num in GH_URL_RE.findall(text):
        _gh(acc, r, int(num), "issue" if kind == "issues" else "pr")
    for proj, r, num, ws, cr, cnum in BB_URL_RE.findall(text):
        acc.add(f"bb:{(proj or ws).lower()}/{(r or cr).lower()}#{num or cnum}", "bb_pr")
    keys = set(JIRA_KEY_RE.findall(f"{text} {m.get('branch') or ''}")) | set(JIRA_URL_RE.findall(text))
    for k in sorted(keys):
        if k.split("-")[0] in jira_projects:
            acc.add(f"jira:{k}", "jira", url="")

    # --- the AI session that posted this write ---
    sid = sessions_by_label.get(str(m.get("agent_session") or "")) or sessions_by_label.get(str(m.get("via_agent") or ""))
    if sid:
        acc.add(f"session:{sid}", "session", role="agent_session")
    return list(acc.links.values())


def extract_day(events: list[Event], jira_projects: set[str]) -> list[Link]:
    # Sessions are found by event id (new data: meta.agent_session) or by the via_agent label (old caches).
    sessions: dict[str, str] = {}
    for e in events:
        if e.kind == "ai_session" and e.meta.get("session_id"):
            sessions[e.id] = e.meta["session_id"]
            sessions.setdefault(f"{e.source}: {(e.title or '')[:60]}", e.meta["session_id"])
    return [link for e in events for link in extract_event(e, jira_projects, sessions)]
