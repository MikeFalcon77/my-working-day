"""GitHub activity via the `gh` CLI (already authenticated)."""

from __future__ import annotations

import json
import subprocess
from typing import Any

from ..models import Event, SourceResult, clip, stable_id
from ..timeutil import Day, parse_ts, to_local_iso

def gh_api(path: str, *fields: str) -> Any:
    cmd = ["gh", "api", "-X", "GET", path, *[x for f in fields for x in ("-f", f)]]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {path}: {proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout or "null")


def _ev(day_src: str, key: Any, kind: str, ts: str, title: str, **kw: Any) -> Event:
    return Event(id=stable_id(day_src, key), source=day_src, kind=kind, ts=ts, title=title, **kw)


def event_to_events(e: dict[str, Any], res: SourceResult, login: str = "") -> list[Event]:
    t, p, repo = e["type"], e.get("payload") or {}, e["repo"]["name"]
    ts = to_local_iso(parse_ts(e["created_at"]))
    meta = {"repo": repo, "gh_type": t}
    base = {"actor": e.get("actor", {}).get("login"), "tags": [repo]}
    if t == "PushEvent":
        # Commits are counted from local `git log` (source "git"): the events API omits commit
        # lists, and compare ranges drag in fork syncs, UI merges of others' PRs and re-pushes.
        branch = (p.get("ref") or "").removeprefix("refs/heads/")
        return [_ev("github", e["id"], "push", ts, f"push {repo}:{branch}",
                    url=f"https://github.com/{repo}/commits/{p.get('head', '')}",
                    meta={**meta, "branch": branch, "head": p.get("head")}, **base)]
    if t in ("PullRequestEvent", "PullRequestReviewEvent", "PullRequestReviewCommentEvent"):
        pr = p.get("pull_request") or {}
        action = p.get("action", "")
        if t == "PullRequestEvent" and action == "closed" and pr.get("merged"):
            action = "merged"
        kind = {"PullRequestEvent": "pr", "PullRequestReviewEvent": "pr_review",
                "PullRequestReviewCommentEvent": "pr_review_comment"}[t]
        body = ""
        if t == "PullRequestReviewEvent":
            rv = p.get("review") or {}
            action = (rv.get("state") or action).lower()
            body = rv.get("body") or ""
        elif t == "PullRequestReviewCommentEvent":
            c = p.get("comment") or {}
            body = f"{c.get('path', '')}: {c.get('body', '')}"
        else:
            body = pr.get("body") or ""
        # The events API now trims pull_request to {url,id,number,head,base}; title/link are
        # filled in by fill_pr_titles().
        number = pr.get("number") or p.get("number")
        return [_ev("github", e["id"], kind, ts, f"{action} PR #{number} {pr.get('title') or ''}".strip(),
                    body=clip(body, 600), url=pr.get("html_url") or f"https://github.com/{repo}/pull/{number}",
                    meta={**meta, "action": action, "number": number, "pr_title": pr.get("title"),
                          "branch": (pr.get("head") or {}).get("ref")}, **base)]
    if t in ("IssuesEvent", "IssueCommentEvent"):
        issue = p.get("issue") or {}
        is_pr = "pull_request" in issue
        if t == "IssuesEvent":
            title = f"{p.get('action')} issue #{issue.get('number')} {issue.get('title', '')}"
            body, kind = issue.get("body") or "", "issue"
        else:
            title = f"commented on {'PR' if is_pr else 'issue'} #{issue.get('number')} {issue.get('title', '')}"
            body, kind = (p.get("comment") or {}).get("body") or "", "comment"
        url = (p.get("comment") or {}).get("html_url") or issue.get("html_url")
        return [_ev("github", e["id"], kind, ts, title, body=clip(body, 600), url=url,
                    meta={**meta, "action": p.get("action"), "number": issue.get("number")}, **base)]
    if t in ("CreateEvent", "DeleteEvent"):
        verb = "created" if t == "CreateEvent" else "deleted"
        return [_ev("github", e["id"], "ref", ts, f"{verb} {p.get('ref_type')} {p.get('ref') or ''} in {repo}",
                    url=f"https://github.com/{repo}", meta={**meta, "branch": p.get("ref")}, **base)]
    if t == "ReleaseEvent":
        rel = p.get("release") or {}
        return [_ev("github", e["id"], "release", ts, f"release {rel.get('tag_name')} {repo}",
                    url=rel.get("html_url"), meta=meta, **base)]
    return [_ev("github", e["id"], "other", ts, f"{t} {repo}", meta=meta, **base)]


TIMELINE_KIND = {"reviewed": "pr_review", "commented": "comment", "merged": "pr", "closed": None,
                 "reopened": None, "line-commented": "pr_review_comment"}


def _actor(ev: dict[str, Any]) -> str:
    return ((ev.get("actor") or ev.get("user") or ev.get("author") or {}).get("login") or "").lower()


def timeline_backfill(day: Day, login: str, until, res: SourceResult, max_items: int = 120) -> int:
    tv = day.template_vars()
    items: dict[str, dict[str, Any]] = {}
    for page in (1, 2):
        try:
            data = gh_api("search/issues", f"q=involves:{login} updated:>={tv['start_utc']}", "sort=updated",
                          "order=asc", "per_page=100", f"page={page}")
        except Exception as ex:  # noqa: BLE001
            res.warnings.append(f"backfill search: {ex}")
            break
        for it in data.get("items", []):
            items[it["html_url"]] = it
        if len(data.get("items", [])) < 100:
            break
    me = login.lower()
    added = 0
    for it in list(items.values())[:max_items]:
        repo = it.get("repository_url", "").split("/repos/")[-1]
        n, is_pr, title = it.get("number"), "pull_request" in it, it.get("title") or ""
        base_meta = {"repo": repo, "number": n, "pr_title": title if is_pr else None, "backfill": True}
        created = parse_ts(it.get("created_at"))
        if (it.get("user") or {}).get("login", "").lower() == me and created and day.contains(created) and created < until:
            res.events.append(Event(
                id=stable_id("github", "bf", repo, n, "opened"), source="github", kind="pr" if is_pr else "issue",
                ts=to_local_iso(created), title=f"opened {'PR' if is_pr else 'issue'} #{n} {title}", url=it.get("html_url"),
                actor=login, tags=[repo], meta={**base_meta, "action": "opened", "gh_type": "timeline"}))
            added += 1
        try:
            timeline = gh_api(f"repos/{repo}/issues/{n}/timeline", "per_page=100")
        except Exception as ex:  # noqa: BLE001
            res.warnings.append(f"timeline {repo}#{n}: {ex}")
            continue
        merged_at = {ev.get("created_at") for ev in timeline or [] if ev.get("event") == "merged"}
        for ev in timeline or []:
            kind_name = ev.get("event")
            if kind_name == "closed" and ev.get("created_at") in merged_at:
                continue  # a merge also emits "closed" at the same second
            if kind_name not in TIMELINE_KIND or _actor(ev) != me:
                continue
            ts = parse_ts(ev.get("submitted_at") or ev.get("created_at"))
            if not ts or not day.contains(ts) or ts >= until:
                continue
            kind = TIMELINE_KIND[kind_name] or ("pr" if is_pr else "issue")
            action = (ev.get("state") or kind_name).lower()
            body = ev.get("body") or ""
            res.events.append(Event(
                id=stable_id("github", "bf", repo, n, kind_name, ev.get("id") or ev.get("created_at")), source="github",
                kind=kind, ts=to_local_iso(ts), title=f"{action} {'PR' if is_pr else 'issue'} #{n} {title}",
                body=clip(body, 600), url=ev.get("html_url") or it.get("html_url"), actor=login, tags=[repo],
                meta={**base_meta, "action": action, "gh_type": "timeline"}))
            added += 1
    return added


def fill_pr_titles(res: SourceResult, cache: dict[tuple[str, int], dict[str, Any]], limit: int = 60) -> None:
    need = sorted({(e.meta["repo"], e.meta["number"]) for e in res.events
                   if e.kind in ("pr", "pr_review", "pr_review_comment") and e.meta.get("number") and not e.meta.get("pr_title")})
    for repo, n in need[:limit]:
        if (repo, n) not in cache:
            try:
                cache[(repo, n)] = gh_api(f"repos/{repo}/pulls/{n}")
            except Exception as ex:  # noqa: BLE001
                res.warnings.append(f"pr {repo}#{n}: {ex}")
                cache[(repo, n)] = {}
    for e in res.events:
        pr = cache.get((e.meta.get("repo"), e.meta.get("number")))
        if pr and pr.get("title") and not e.meta.get("pr_title"):
            e.meta["pr_title"] = pr["title"]
            e.title = f"{e.title} {pr['title']}"
            if e.meta.get("action") == "closed" and pr.get("merged_at") and day_of(pr["merged_at"]) == day_of(e.ts):
                e.meta["action"] = "merged"
                e.title = e.title.replace("closed PR", "merged PR", 1)


def day_of(iso: str) -> str:
    return to_local_iso(parse_ts(iso))[:10]


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    login = cfg["identity"]["github_login"]
    res = SourceResult("github", raw={"events": [], "search": []})
    # The events API is NOT sorted by time within/between pages: always read all pages (max 300).
    for page in range(1, 4):
        batch = gh_api(f"users/{login}/events", "per_page=100", f"page={page}")
        if not batch:
            break
        res.raw["events"].extend(batch)  # pages may hold < per_page items even when more pages exist
    seen: set[str] = set()
    for e in res.raw["events"]:
        if e["id"] in seen or not day.contains(parse_ts(e["created_at"])):
            continue
        seen.add(e["id"])
        res.events.extend(event_to_events(e, res, login))
    oldest = min((parse_ts(e["created_at"]) for e in res.raw["events"]), default=None)
    if oldest is None or oldest > day.start:
        # The events API only keeps ~300 recent events. Reconstruct the uncovered part of the day
        # from PR/issue timelines (exact actor + time per action).
        until = min(oldest or day.end, day.end)
        n = timeline_backfill(day, login, until, res)
        res.warnings.append(f"events API starts at {to_local_iso(oldest)[:16] if oldest else '—'}: "
                            f"{n} actions before that restored from PR/issue timelines")
    fill_pr_titles(res, {})

    # PRs/issues I'm involved in that changed today (catches reviews requested, others' replies).
    tv = day.template_vars()
    q = f"involves:{login} updated:{tv['start_utc']}..{tv['end_utc']} {src.get('search_extra', '')}".strip()
    try:
        found = gh_api("search/issues", f"q={q}", "per_page=50").get("items", [])
    except Exception as ex:  # noqa: BLE001
        res.warnings.append(f"search: {ex}")
        found = []
    res.raw["search"] = found
    mine = {(e.meta.get("repo"), e.meta.get("number")) for e in res.events if e.meta.get("number")}
    for it in found:
        repo = it.get("repository_url", "").split("/repos/")[-1]
        if (repo, it.get("number")) in mine:
            continue  # already covered by my own events
        updated = parse_ts(it.get("updated_at"))
        if not day.contains(updated):
            continue
        is_pr = "pull_request" in it
        res.events.append(Event(
            id=stable_id("github", "search", it.get("html_url")),
            source="github", kind="pr_activity" if is_pr else "issue_activity",
            ts=to_local_iso(updated), title=f"{'PR' if is_pr else 'issue'} #{it.get('number')} {it.get('title')} — updated",
            body=f"state={it.get('state')} author={it.get('user', {}).get('login')} comments={it.get('comments')}",
            url=it.get("html_url"), actor=it.get("user", {}).get("login"), tags=[repo],
            meta={"repo": repo, "number": it.get("number"), "state": it.get("state"),
                  "author": it.get("user", {}).get("login"), "context_only": True},
        ))
    return res
