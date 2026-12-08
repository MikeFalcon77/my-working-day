"""Jira: only what I did myself — my changelog entries and my comments — plus issues I opened.

Rounds (all arguments come from config or previously fetched data):
  1. jira_search: candidate issues (involve me, updated in a widened window) + issue keys I opened
     in the browser that day (phase-1 `browser` events).
  2. jira_get_issue per candidate with expand=changelog and comments, update_history=false
     (so this collector never shows up in my Jira "recently viewed").
Events:
  issue_change   — changelog entries authored by me that day (status, due date, assignee, …)
  issue_comment  — comments authored by me that day
  issue_activity — others changed/commented an issue of mine that day (context only)
Views come from the `browser` source (issue_view, meta.site = "jira") and are not duplicated here.
"""

from __future__ import annotations

from typing import Any

from ..config import render_template
from ..mcp_gateway import Gateway, ToolCall, objects_of as _objects_of
from ..models import Event, SourceResult
from ..timeutil import Day, parse_ts
from .tracker_common import Change, Comment, issue_events, viewed_in_browser


def _me(author: dict[str, Any] | None, me: str) -> bool:
    return bool(author) and me.lower() in ((author.get("email") or "").lower(), (author.get("name") or "").lower())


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
    viewed = viewed_in_browser(cfg, "jira")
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
        changes = [Change(parse_ts(ch.get("created")), _me(ch.get("author"), me),
                          (ch.get("author") or {}).get("display_name") or "?", ch.get("items") or [])
                   for ch in issue.get("changelogs") or []]
        comments = [Comment(parse_ts(c.get("created")), _me(c.get("author"), me), c.get("created"),
                            (c.get("author") or {}).get("display_name") or "?", c.get("body") or "")
                    for c in issue.get("comments") or []]
        res.events += issue_events("jira", day, key, summary, url_tpl.format(key=key) if url_tpl else None,
                                   (issue.get("status") or {}).get("name"), changes, comments)
    if gw.used:
        res.warnings.insert(0, f"transport: {gw.used}; candidates: {len(cand)} (JQL {from_jql}, browser {len(viewed)})")
    if res.status != "error" and any(w.startswith(("jira_get_issue", "jira_search")) for w in res.warnings):
        res.status = "partial"
    return res


# ------------------------------------------------------------------ provider
import re  # noqa: E402

from ..models import ISSUE_KEY_RE  # noqa: E402
from .. import sources  # noqa: E402
from ..sources.provider import EntityType, Provider  # noqa: E402

JIRA_URL_RE = re.compile(r"/browse/([A-Z][A-Z0-9]+-\d+)")


def browser_rules(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    from ..personal import host_path

    url = (cfg["sources"].get("jira", {}).get("url") or "").rstrip("/")
    if not url:
        return []
    return [{"site": "jira", "like": f"{url}/browse/%",
             "pattern": re.escape(host_path(url)) + r"/browse/([A-Z][A-Z0-9]+-\d+)",
             "id": r"\1", "kind": "issue_view", "label": "opened Jira"}]


def _configure(src: dict[str, Any], cfg: dict[str, Any]) -> None:
    if src.get("url") and not src.get("url_template"):
        src["url_template"] = src["url"] + "/browse/{key}"


def _api_client(src: dict[str, Any], fetcher: dict[str, Any] | None) -> Any:
    from ..rest_api import JiraAPI

    return JiraAPI(src, fetcher)


def _mentions(text: str, e: Event, acc: Any, ctx: Any) -> None:
    keys = set(ISSUE_KEY_RE.findall(f"{text} {e.meta.get('branch') or ''}")) | set(JIRA_URL_RE.findall(text))
    for k in sorted(keys):
        if sources.owns("jira", k.split("-")[0], ctx.projects):
            acc.add(f"jira:{k}", "jira", url="")


def _init_details(ask: Any, yes: Any) -> tuple[dict[str, Any], list[str]]:
    from ..setup_wizard import _list

    return {"projects": _list(ask("Your Jira project keys (comma-separated, can be empty)", ""))}, []


PROVIDER = Provider(
    name="jira", label="Jira", collect=collect, order=20, phase=2,  # phase 2: issue keys opened in the browser
    kinds=["issue_change", "issue_comment", "issue_activity", "issue_view"],
    agent_kinds={"issue_change", "issue_comment"},
    personal_keys={"jira.projects": ("sources", "jira", "projects")},
    service=True, service_example="https://jira.example.com or https://example.atlassian.net",
    configure=_configure, browser_rules=browser_rules,
    api_client=_api_client,
    issue_keys=True, projects=lambda cfg: list(cfg["sources"].get("jira", {}).get("projects", []) or []),
    entity_types={"jira": EntityType("jira", "ticket", "Jira", "Jira")},
    mentions=_mentions,  # issue keys + /browse/ links; subject and views: tracker class defaults (entities.py)
    agent_mcp="jira",
    agent_mcp_writes=r"jira_(add_comment|transition_issue|update_issue|add_worklog|create_issue)",
    init_details=_init_details, init_sections={"jira": {"projects": []}},
)
