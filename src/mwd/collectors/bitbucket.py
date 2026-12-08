"""Bitbucket (Server/DC or Cloud; host from config: sources.bitbucket.web_host) via its REST API
or an MCP server. Cloud answers are translated to the Server shape by rest_api.BitbucketCloudAPI.

Bitbucket exposes only per-repo PR endpoints, so this collector works in deterministic rounds:
  0. resolve repos: config list ∪ <web_host> links in today's events ∪ git remotes of
     today's AI-session folders; personal forks are resolved to their origin (get_repository);
  1. list_pull_requests per repo (+ get_pull_request for PR links seen in today's events);
  2. get_pull_request_activities for PRs updated today where I'm author/reviewer/participant.
Every call's arguments are derived from config or previously fetched data — never from a model.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from typing import Any

from ..mcp_gateway import Gateway, ToolCall
from ..models import Event, SourceResult, clip, stable_id
from ..timeutil import Day, parse_ts, to_local_iso

def web_re(host: str, cloud: bool = False) -> re.Pattern[str]:
    """Groups: project, user (fork owner), repo slug, PR number. Cloud: workspace/repo."""
    if cloud:  # only PR links: bitbucket.org/<x>/<y> is also account pages, settings, ...
        return re.compile(re.escape(host) + r"/([A-Za-z0-9_.-]+)()/([A-Za-z0-9_.-]+)/pull-requests/(\d+)")
    return re.compile(
        re.escape(host) + r"/(?:projects/([A-Za-z0-9_.-]+)|users/([A-Za-z0-9_.-]+))/repos/([A-Za-z0-9_.-]+)"
        r"(?:/pull-requests/(\d+))?"
    )


def remote_re(ssh_hosts: str) -> re.Pattern[str]:
    """https://host[:port]/scm/P/r.git, ssh://git@host:7999/p/r.git and scp-style git@host:ws/r.git."""
    return re.compile(r"(?:" + ssh_hosts + r")(?::\d+/|[:/])(?:scm/)?(~?[A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")

ACTION_KIND = {
    "OPENED": ("pr_opened", "opened"),
    "MERGED": ("pr_merged", "merged"),
    "DECLINED": ("pr_closed", "declined"),
    "APPROVED": ("pr_approved", "approved"),
    "UNAPPROVED": ("pr_review", "unapproved"),
    "REVIEWED": ("pr_review", "needs work on"),
    "COMMENTED": ("pr_comment", "commented on"),
    "RESCOPED": ("pr_push", "pushed to"),
    "UPDATED": ("pr_updated", "updated"),
    "REOPENED": ("pr_opened", "reopened"),
}


def _repo_key(project: str, slug: str, cloud: bool = False) -> str:
    """Server project keys are case-insensitive (normalised upper); Cloud workspaces are lower-case slugs."""
    return f"{project.lower() if cloud else project.upper()}/{slug}"


def discover(day: Day, src: dict[str, Any], context: list[Event]) -> tuple[list[str], set[tuple[str, int]], list[str]]:
    """Return (repos ordered by relevance, explicit PR refs, notes)."""
    counts: Counter[str] = Counter()
    prs: set[tuple[str, int]] = set()
    notes: list[str] = []
    host = src.get("web_host") or ""
    cloud = src.get("flavor") == "cloud"
    WEB_RE = web_re(host, cloud) if host else None
    REMOTE_RE = remote_re(src.get("remote_hosts_re") or re.escape(host)) if host else None
    for e in context:
        blob = " ".join([e.title, e.body, e.url or "", json.dumps(e.meta, ensure_ascii=False, default=str)])
        for proj, user, slug, pr in (WEB_RE.findall(blob) if WEB_RE else []):
            key = _repo_key(proj or f"~{user}", slug, cloud)
            counts[key] += 1
            if pr:
                prs.add((key, int(pr)))
    cwds = {e.meta.get("cwd") for e in context if e.kind == "ai_session" and e.meta.get("cwd")}
    for cwd in sorted(c for c in cwds if c):
        try:
            url = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = REMOTE_RE.search(url) if REMOTE_RE else None
        if m:
            counts[_repo_key(m.group(1), m.group(2), cloud)] += 3
    configured = [_repo_key(*r.split("/", 1), cloud) for r in src.get("repos", []) if "/" in r]
    ordered = configured + [k for k, _ in counts.most_common() if k not in configured]
    cap = int(src.get("max_repos", 12))
    if len(ordered) > cap:
        notes.append(f"{len(ordered) - cap} discovered repos skipped (max_repos={cap}): {ordered[cap:][:8]}")
    return ordered[:cap], prs, notes


def _result(payloads: list[Any]) -> dict[str, Any] | None:
    for p in payloads:
        if isinstance(p, dict):
            return p.get("result", p)
    return None


def _is_me(user: dict[str, Any] | None, me: str) -> bool:
    return bool(user) and me.lower() in ((user.get("emailAddress") or "").lower(), (user.get("name") or "").lower())


def _pr_url(pr: dict[str, Any]) -> str | None:
    links = (pr.get("links") or {}).get("self") or []
    return links[0].get("href") if links else None


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("bitbucket", raw={"repos": [], "rounds": {}})
    me = cfg["identity"]["email"]
    gw = Gateway(src, cfg["mcp_fetcher"])
    repos, pr_refs, notes = discover(day, src, cfg.get("_context_events", []))
    res.warnings += notes

    # Round 0: personal forks -> origin repo (PRs live upstream).
    forks = [r for r in repos if r.startswith("~")]
    if forks:
        outs = gw.call_many([ToolCall("get_repository", {"project_key": r.split("/")[0], "repo_slug": r.split("/")[1]})
                             for r in forks])
        for r, out in zip(forks, outs):
            origin = (_result(out.payloads) or {}).get("origin") if out.ok else None
            if origin:
                up = _repo_key(origin["project"]["key"], origin["slug"], src.get("flavor") == "cloud")
                repos = [up if x == r else x for x in repos]
            elif not out.ok:
                res.warnings.append(f"get_repository {r}: {out.error}")
    repos = list(dict.fromkeys(repos))
    res.raw["repos"] = repos
    if not repos:
        res.warnings.append("no repositories to scan — add sources.bitbucket.repos in config")
        return res

    # Round 1: PR lists (+ explicitly referenced PRs).
    max_pages = int(src.get("max_pages", 3))
    prs: dict[tuple[str, int], dict[str, Any]] = {}
    pending = [(r, 0, 1) for r in repos]
    while pending:
        calls = [ToolCall("list_pull_requests", {"project_key": r.split("/")[0], "repo_slug": r.split("/")[1],
                                                 "state": "ALL", "limit": 25, "start": start}) for r, start, _ in pending]
        outs = gw.call_many(calls)
        nxt = []
        for (r, _, page), out in zip(pending, outs):
            if not out.ok:
                res.warnings.append(f"list_pull_requests {r}: {out.error}")
                continue
            data = _result(out.payloads) or {}
            values = data.get("values") or []
            for pr in values:
                prs[(r, pr["id"])] = pr
            oldest = min((parse_ts(pr.get("updatedDate")) for pr in values), default=None)
            if values and not data.get("isLastPage") and oldest and oldest >= day.start and page < max_pages:
                nxt.append((r, data.get("nextPageStart", 0), page + 1))
        pending = nxt
    missing = sorted(ref for ref in pr_refs if ref not in prs)
    if missing:
        outs = gw.call_many([ToolCall("get_pull_request", {"project_key": r.split("/")[0], "repo_slug": r.split("/")[1],
                                                           "pr_id": n}) for r, n in missing])
        for ref, out in zip(missing, outs):
            pr = _result(out.payloads) if out.ok else None
            if pr and pr.get("id"):
                prs[ref] = pr
            elif not out.ok:
                res.warnings.append(f"get_pull_request {ref[0]}#{ref[1]}: {out.error}")

    def involved(pr: dict[str, Any]) -> bool:
        people = [pr.get("author")] + (pr.get("reviewers") or []) + (pr.get("participants") or [])
        return any(_is_me((p or {}).get("user"), me) for p in people)

    todays = {k: pr for k, pr in prs.items() if day.contains(parse_ts(pr.get("updatedDate")))}
    relevant = {k: pr for k, pr in todays.items() if involved(pr) or k in pr_refs}
    res.raw["rounds"] = {"prs_listed": len(prs), "updated_today": len(todays), "relevant": len(relevant)}

    # Round 2: activities of relevant PRs.
    keys = sorted(relevant)
    outs = gw.call_many([ToolCall("get_pull_request_activities", {"project_key": r.split("/")[0], "repo_slug": r.split("/")[1],
                                                                  "pr_id": n, "limit": 50}) for r, n in keys])
    for (r, n), out in zip(keys, outs):
        pr = relevant[(r, n)]
        url = _pr_url(pr)
        branch = ((pr.get("fromRef") or {}).get("displayId"))
        base = {"repo": r, "pr": n, "branch": branch, "state": pr.get("state"),
                "author": ((pr.get("author") or {}).get("user") or {}).get("displayName")}
        if not out.ok:
            res.warnings.append(f"activities {r}#{n}: {out.error}")
            acts = []
        else:
            acts = (_result(out.payloads) or {}).get("values") or []
        others: Counter[str] = Counter()
        mine = 0
        for a in acts:
            ts = parse_ts(a.get("createdDate"))
            if not day.contains(ts):
                continue
            kind, verb = ACTION_KIND.get(a.get("action", ""), ("pr_activity", a.get("action", "").lower()))
            if not _is_me(a.get("user"), me):
                others[verb] += 1
                continue
            mine += 1
            comment = (a.get("comment") or {}).get("text") or ""
            res.events.append(Event(
                id=stable_id("bitbucket", r, n, a.get("id")), source="bitbucket", kind=kind,
                ts=to_local_iso(ts), title=f"{verb} PR #{n} {pr.get('title', '')} ({r.split('/')[1]})",
                body=clip(comment or pr.get("description") or "", 600), url=url, actor="me",
                tags=[r], meta={**base, "action": a.get("action")},
            ))
        if others or (not mine and not acts):
            ts = parse_ts(pr.get("updatedDate"))
            summary = ", ".join(f"{v}×{c}" for v, c in others.most_common()) or "updated"
            res.events.append(Event(
                id=stable_id("bitbucket", r, n, "others"), source="bitbucket", kind="pr_activity",
                ts=to_local_iso(ts), title=f"PR #{n} {pr.get('title', '')} ({r.split('/')[1]}) — others: {summary}",
                body=clip(pr.get("description") or "", 400), url=url, tags=[r],
                meta={**base, "context_only": True, "others": dict(others)},
            ))
    if gw.used:
        res.warnings.insert(0, f"transport: {gw.used}; repos: {', '.join(repos)}")
    if any(w.startswith(("list_pull_requests", "activities")) for w in res.warnings):
        res.status = "partial" if res.events else "error"
    return res


# ------------------------------------------------------------------ provider
from ..sources.provider import EntityType, Provider  # noqa: E402

BB_URL_RE = re.compile(r"https?://[\w.-]+(?:/[\w.-]+)*?/projects/([\w.-]+)/repos/([\w.-]+)/pull-requests/(\d+)"
                       r"|https?://bitbucket\.org/([\w.-]+)/([\w.-]+)/pull-requests/(\d+)", re.I)


def _flavor(src: dict[str, Any]) -> str:
    from ..rest_api import flavor_of

    return flavor_of(src)


def browser_rules(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    from ..personal import host_path

    bb = cfg["sources"].get("bitbucket", {})
    url = (bb.get("url") or "").rstrip("/")
    if not url:
        return []
    cloud = _flavor(bb) == "cloud"
    tail = r"/([^/]+)/([^/]+)/pull-requests/(\d+)" if cloud else r"/projects/([^/]+)/repos/([^/]+)/pull-requests/(\d+)"
    return [{"site": "bitbucket", "like": f"{url}/%" if cloud else f"{url}/projects/%",
             "pattern": re.escape(host_path(url)) + tail, "id": r"\1/\2#\3",
             "kind": "pr_view", "label": "opened PR"}]


def _configure(src: dict[str, Any], cfg: dict[str, Any]) -> None:
    from urllib.parse import urlparse

    from ..personal import host_path

    url = src.get("url")
    if url:
        src["flavor"] = _flavor(src)
        src["web_host"] = src.get("web_host") or host_path(url)
        src["remote_hosts_re"] = src.get("remote_hosts_re") or re.escape(urlparse(url).hostname or "")


def _api_base(src: dict[str, Any]) -> str:
    if _flavor(src) == "cloud":
        return src.get("api_url") or "https://api.bitbucket.org/2.0"
    return src["url"]


def _api_client(src: dict[str, Any], fetcher: dict[str, Any] | None) -> Any:
    from ..rest_api import BitbucketCloudAPI, BitbucketServerAPI

    return (BitbucketCloudAPI if _flavor(src) == "cloud" else BitbucketServerAPI)(src, fetcher)


def _mentions(text: str, e: Event, acc: Any, ctx: Any) -> None:
    for proj, r, num, ws, cr, cnum in BB_URL_RE.findall(text):
        acc.add(f"bb:{(proj or ws).lower()}/{(r or cr).lower()}#{num or cnum}", "bb_pr")


PROVIDER = Provider(
    name="bitbucket", label="Bitbucket", collect=collect, order=60, phase=2,  # phase 2: repos from phase-1 events
    kinds=["pr_opened", "pr_merged", "pr_closed", "pr_approved", "pr_review", "pr_comment", "pr_push", "pr_updated",
           "pr_activity", "pr_view"],
    agent_kinds={"pr_opened", "pr_merged", "pr_closed", "pr_approved", "pr_review", "pr_comment"},
    personal_keys={"bitbucket.repos": ("sources", "bitbucket", "repos"),
                   "bitbucket.remote_hosts_re": ("sources", "bitbucket", "remote_hosts_re")},
    service=True, service_example="https://git.example.com or https://bitbucket.org",
    configure=_configure, browser_rules=browser_rules, api_base=_api_base, api_client=_api_client,
    entity_types={"bb_pr": EntityType("bb", "pr", "Bitbucket PR", "BB PR")},
    mentions=_mentions,  # PR links; subject and views: code-review class defaults (entities.py)
    init_sections={"bitbucket": {"repos": []}},
    agent_mcp="bitbucket",
    agent_mcp_writes=r"approve_pull_request|merge_pull_request|create_pull_request|decline_pull_request|update_pull_request",
)
