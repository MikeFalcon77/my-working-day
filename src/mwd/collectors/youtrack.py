"""YouTrack (Cloud and Server), through JetBrains' `youtrack` CLI. Class: Tracker — events via tracker_common.

The CLI holds the sign-in (`youtrack auth login <url>`: browser OAuth or a permanent token, kept in the OS
keychain); mwd only runs `youtrack raw /api/...` read-only (YOUTRACK_RO=1) and parses the REST JSON it prints.
Rounds (read-only; every argument comes from config or the previous answer):
  1. GET /api/activitiesPage, author=me, the day's window (ms): my field changes, comments, created issues.
  2. GET /api/activitiesPage, issueQuery=candidate_query: others' activity on issues that involve me.
  3. GET /api/issues/<id> per touched issue: summary, State (status_field) and resolved.
Which YouTrack: the CLI's active instance, or youtrack.server (an alias from `youtrack instance list`).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from ..models import SourceResult
from ..sources.provider import EntityType, Provider
from ..timeutil import Day
from .tracker_common import Change, Comment, issue_events

INSTALL = "brew install jetbrains/utils/youtrack  (or: curl -fsSL https://jb.gg/youtrack-cli/install | bash)"

CATEGORIES = "CustomFieldCategory,CommentsCategory,IssueCreatedCategory,SummaryCategory,DescriptionCategory"
ACTIVITY_FIELDS = ("id,timestamp,author(id,login,fullName,name),category(id),field(name),"
                   "added(id,name,login,fullName,presentation,text,idReadable),"
                   "removed(id,name,login,fullName,presentation,text,idReadable),"
                   "target(id,idReadable,summary,text,issue(idReadable,summary))")
ISSUE_FIELDS = "idReadable,summary,resolved,customFields(name,value(name,login,fullName,presentation))"
FIELD_OF_CATEGORY = {"SummaryCategory": "summary", "DescriptionCategory": "description"}


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _ts(ms: Any) -> datetime:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)


def value_text(v: Any) -> str | None:
    """An activity's added/removed value as text: a string, a value object (state, user, …) or a list of them."""
    if v is None or v == [] or v == "":
        return None
    if isinstance(v, list):
        parts = [t for t in (value_text(x) for x in v) if t]
        return ", ".join(parts) or None
    if isinstance(v, dict):
        for k in ("name", "fullName", "presentation", "login", "idReadable", "text", "id"):
            if v.get(k):
                return str(v[k])
        return None
    return str(v)


class YouTrackError(Exception):
    def __init__(self, msg: str, code: str | None = None):
        super().__init__(msg)
        self.code = code  # the CLI's error code: unauthorized, forbidden, not_found, unavailable, …


Runner = Any  # (argv, timeout) -> (returncode, stdout, stderr); tests pass a fake


def _run(argv: list[str], timeout: float) -> tuple[int, str, str]:
    env = {**os.environ, "YOUTRACK_RO": "1", "YOUTRACK_NO_UPDATE": "1"}  # read-only safety net, no update prompts
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    return p.returncode, p.stdout, p.stderr


class YouTrack:
    """`youtrack raw` over the CLI's stored credentials; answers are YouTrack REST JSON."""

    def __init__(self, src: dict[str, Any], run: Runner | None = None):
        self.server = src.get("server") or None
        self.timeout = float(src.get("timeout_s", 60))
        self.run = run or _run
        self._me: dict[str, Any] | None = None

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        from urllib.parse import urlencode

        full = "/api" + path + ("?" + urlencode(params, doseq=True) if params else "")
        argv = ["youtrack", *(["--server", self.server] if self.server else []), "--json", "--quiet", "raw", full]
        try:
            rc, out, err = self.run(argv, self.timeout)
        except FileNotFoundError as e:
            raise YouTrackError(f"youtrack CLI not found — {INSTALL}") from e
        except subprocess.TimeoutExpired as e:
            raise YouTrackError(f"youtrack raw {path}: no answer in {self.timeout:.0f} s") from e
        if rc != 0:
            try:
                e = json.loads(err or "{}").get("error") or {}
            except ValueError:
                e = {}
            msg = e.get("message") or (err or out).strip()[:300] or f"exit code {rc}"
            hint = f" ({e['suggestion']})" if e.get("suggestion") else ""
            raise YouTrackError(f"{path}: {msg}{hint}", e.get("code"))
        try:
            return json.loads(out or "null")
        except ValueError as e:
            raise YouTrackError(f"{path}: the CLI did not print JSON: {out[:150]!r}") from e

    def me(self) -> dict[str, Any]:
        if self._me is None:
            d = self.get("/users/me", {"fields": "id,login,fullName,email"}) or {}
            self._me = {"id": d.get("id"), "login": d.get("login"), "name": d.get("fullName") or d.get("login"),
                        "ids": {x for x in (d.get("id"), d.get("login")) if x}}
        return self._me

    def activities(self, start: datetime, end: datetime, *, author: str | None = None,
                   issue_query: str | None = None, max_pages: int = 20) -> tuple[list[dict[str, Any]], bool]:
        """Activities in [start, end), oldest first, through the cursor pages. -> (items, complete)."""
        params: dict[str, Any] = {"fields": f"afterCursor,hasAfter,activities({ACTIVITY_FIELDS})",
                                  "categories": CATEGORIES, "start": _ms(start), "end": _ms(end) - 1,
                                  "reverse": "false", "$top": 100}
        if author:
            params["author"] = author
        if issue_query:
            params["issueQuery"] = issue_query
        out: list[dict[str, Any]] = []
        for _ in range(max_pages):
            page = self.get("/activitiesPage", params) or {}
            out += page.get("activities") or []
            if not page.get("hasAfter") or not page.get("afterCursor"):
                return out, True
            params["cursor"] = page["afterCursor"]
        return out, False

    def issue(self, key: str) -> dict[str, Any]:
        return self.get(f"/issues/{key}", {"fields": ISSUE_FIELDS}) or {}


TYPE_CATEGORY = {"CommentActivityItem": "CommentsCategory", "IssueCreatedActivityItem": "IssueCreatedCategory"}


def _category(a: dict[str, Any]) -> str | None:
    """category.id; if the server leaves it out, the item's $type (CommentActivityItem, …)."""
    return (a.get("category") or {}).get("id") or TYPE_CATEGORY.get(a.get("$type", ""))


def _issue_of(a: dict[str, Any]) -> tuple[str | None, str]:
    t = a.get("target") or {}
    if t.get("idReadable"):
        return t["idReadable"], t.get("summary") or ""
    i = t.get("issue") or {}  # a comment: target is the IssueComment
    return i.get("idReadable"), i.get("summary") or ""


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("youtrack", raw={"activities": 0, "issues": []})
    try:
        api = YouTrack(src)
        me = api.me()
        pages = int(src.get("max_pages", 20))
        acts, complete = api.activities(day.start, day.end, author="me", max_pages=pages)
    except YouTrackError as e:
        res.status = "error"
        res.warnings.append(f"youtrack: {e}")
        return res
    others, complete2 = [], True
    if src.get("candidate_query"):  # context only: a failure here must not cost my own events
        try:
            others, complete2 = api.activities(day.start, day.end, issue_query=src["candidate_query"], max_pages=pages)
        except YouTrackError as e:
            res.status = "partial"
            res.warnings.append(f"others' activity (candidate_query {src['candidate_query']!r}): {e}")
    if not (complete and complete2):
        res.status = "partial"
        res.warnings.append(f"activities: more than max_pages={pages} pages, the rest skipped")

    seen: set[str] = set()
    by_issue: dict[str, list[dict[str, Any]]] = defaultdict(list)
    summaries: dict[str, str] = {}
    for a in acts + others:
        if a.get("id") in seen:
            continue
        seen.add(a.get("id"))
        key, summary = _issue_of(a)
        if key:
            by_issue[key].append(a)
            summaries[key] = summaries.get(key) or summary
    res.raw["activities"] = len(seen)
    def is_me(u: dict[str, Any] | None) -> bool:
        return bool(u) and bool({u.get("id"), u.get("login")} & me["ids"])

    cap = int(src.get("max_issues", 150))
    # issues with my own activity first: over the cap, others' activity is what gets dropped
    keys = sorted(by_issue, key=lambda k: (not any(is_me(a.get("author")) for a in by_issue[k]), k))[:cap]
    if len(by_issue) > cap:
        res.warnings.append(f"{len(by_issue) - cap} issues over max_issues={cap} skipped")
    res.raw["issues"] = keys

    state_field = src.get("status_field", "State")
    base = (src.get("url") or "").rstrip("/")

    def details(key: str) -> dict[str, Any] | YouTrackError:
        try:
            return api.issue(key)
        except YouTrackError as e:
            return e

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=max(1, int(src.get("parallel", 4)))) as pool:  # one CLI process each
        fetched = dict(zip(keys, pool.map(details, keys)))
    for key in keys:
        issue = fetched[key]
        if isinstance(issue, YouTrackError):
            res.status = "partial"  # the events still come, without the current State
            res.warnings.append(f"issue {key}: {issue}")
            issue = {}
        fields = {f.get("name"): value_text(f.get("value")) for f in issue.get("customFields") or []}
        status = fields.get(state_field)
        changes: list[Change] = []
        comments: list[Comment] = []
        created: datetime | None = None
        for a in sorted(by_issue[key], key=lambda a: a.get("timestamp") or 0):
            cat = _category(a)
            ts, mine = _ts(a.get("timestamp") or 0), is_me(a.get("author"))
            who = (a.get("author") or {}).get("fullName") or (a.get("author") or {}).get("name") or "?"
            if cat == "IssueCreatedCategory":
                if mine:
                    created = ts
                continue
            if cat == "CommentsCategory":
                added = a.get("added") or []
                if not added:  # a deleted comment
                    continue
                c = added[0] if isinstance(added, list) else added
                comments.append(Comment(ts, mine, c.get("id") or a.get("id"), who, c.get("text") or ""))
                continue
            name = FIELD_OF_CATEGORY.get(cat) or (a.get("field") or {}).get("name") or "?"
            changes.append(Change(ts, mine, who, [{"field": name, "from_string": value_text(a.get("removed")),
                                                   "to_string": value_text(a.get("added"))}]))
        res.events += issue_events(
            "youtrack", day, key, issue.get("summary") or summaries.get(key) or "",
            f"{base}/issue/{key}" if base else None, status, changes, comments, status_field=state_field,
            quiet=set(), created=created, extra_meta={"resolved": bool(issue.get("resolved"))} if issue else None)
    res.warnings.insert(0, f"transport: youtrack CLI; activities: {len(seen)}, issues: {len(keys)}")
    return res


# ------------------------------------------------------------------ provider


def browser_rules(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    from ..personal import host_path

    url = (cfg["sources"].get("youtrack", {}).get("url") or "").rstrip("/")
    if not url:
        return []
    return [{"site": "youtrack", "like": f"{url}/issue/%",
             "pattern": re.escape(host_path(url)) + r"/issue/([A-Z][A-Z0-9]+-\d+)",
             "id": r"\1", "kind": "issue_view", "label": "opened YouTrack"}]


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import FAIL, OK, Check

    url = src.get("url") or "<url>"
    try:
        me = YouTrack({**src, "timeout_s": 20}).me()
    except YouTrackError as e:
        fix = INSTALL if "not found" in str(e) else f"sign in once: youtrack auth login {url}"
        return Check(name, "YouTrack", FAIL, str(e)[:160], fix)
    where = f"instance {src['server']}" if src.get("server") else "the CLI's active instance"
    return Check(name, "YouTrack", OK, f"youtrack CLI ({where}), signed in: {me.get('name') or me.get('id')}")


def _init_details(ask: Any, yes: Any) -> tuple[dict[str, Any], list[str]]:
    from ..setup_wizard import _list

    url = ask("YouTrack address (https://example.youtrack.cloud or https://youtrack.example.com)", "").rstrip("/")
    return {"url": url, "projects": _list(ask("Your YouTrack project keys (comma-separated, can be empty)", ""))}, []


PROVIDER = Provider(
    name="youtrack", label="YouTrack", collect=collect, order=22,
    kinds=["issue_created", "issue_change", "issue_comment", "issue_activity", "issue_view"],
    agent_kinds={"issue_created", "issue_change", "issue_comment"},
    defaults={"url": "",        # links and browser history; the CLI decides which server it reads
              "server": "",     # a `youtrack instance list` alias; empty: the CLI's active instance
              "projects": [],
              # others' activity on these issues -> issue_activity (YouTrack search syntax; empty: only mine)
              "candidate_query": "for: me or reporter: me",
              "status_field": "State", "max_pages": 20, "max_issues": 150, "timeout_s": 60, "parallel": 4},
    personal_keys={f"youtrack.{k}": ("sources", "youtrack", k)
                   for k in ("url", "server", "projects", "candidate_query", "status_field")},
    requires_bin=("youtrack", INSTALL), check=_check,
    browser_rules=browser_rules,
    issue_keys=True, projects=lambda cfg: list(cfg["sources"].get("youtrack", {}).get("projects", []) or []),
    entity_types={"youtrack": EntityType("yt", "ticket", "YouTrack", "YT")},
    # subject, views and ABC-12 mentions: tracker class defaults (entities.py)
    # writes through a YouTrack MCP server: only the generic add_*comment for now (its tool names are not
    # verified); agent_mcp routes such a write to YouTrack when the server name contains "youtrack"
    agent_mcp="youtrack",
    init_question="YouTrack (through the `youtrack` CLI)", init_default=False,
    init_details=_init_details, init_sections={"youtrack": {"url": "", "projects": []}},
    init_hint="YouTrack: sign in once with the CLI: youtrack auth login <your YouTrack address>",
)
