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


def pr_kind(action: str) -> str:
    return {"opened": "pr_opened", "reopened": "pr_opened", "merged": "pr_merged", "closed": "pr_closed"}.get(
        action, "pr_updated")


def review_kind(state: str) -> str:
    return "pr_approved" if state == "approved" else "pr_review"


def issue_kind(action: str | None) -> str:
    return "issue_created" if action == "opened" else "issue_change"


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
        return [_ev("github", e["id"], "vcs_push", ts, f"push {repo}:{branch}",
                    url=f"https://github.com/{repo}/commits/{p.get('head', '')}",
                    meta={**meta, "branch": branch, "head": p.get("head")}, **base)]
    if t in ("PullRequestEvent", "PullRequestReviewEvent", "PullRequestReviewCommentEvent"):
        pr = p.get("pull_request") or {}
        action = p.get("action", "")
        if t == "PullRequestEvent" and action == "closed" and pr.get("merged"):
            action = "merged"
        kind = pr_kind(action) if t == "PullRequestEvent" else "pr_review_comment"
        body = ""
        if t == "PullRequestReviewEvent":
            rv = p.get("review") or {}
            action = (rv.get("state") or action).lower()
            kind = review_kind(action)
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
            body, kind = issue.get("body") or "", issue_kind(p.get("action"))
        else:
            title = f"commented on {'PR' if is_pr else 'issue'} #{issue.get('number')} {issue.get('title', '')}"
            body, kind = (p.get("comment") or {}).get("body") or "", "pr_comment" if is_pr else "issue_comment"
        url = (p.get("comment") or {}).get("html_url") or issue.get("html_url")
        # tracker contract: meta.issue; a PR comment already has the PR title (no extra `gh api` in fill_pr_titles)
        extra = {"pr_title": issue.get("title")} if is_pr else {"issue": f"{repo}#{issue.get('number')}"}
        return [_ev("github", e["id"], kind, ts, title, body=clip(body, 600), url=url,
                    meta={**meta, "action": p.get("action"), "number": issue.get("number"), **extra}, **base)]
    if t in ("CreateEvent", "DeleteEvent"):
        verb = "created" if t == "CreateEvent" else "deleted"
        return [_ev("github", e["id"], "vcs_ref", ts, f"{verb} {p.get('ref_type')} {p.get('ref') or ''} in {repo}",
                    url=f"https://github.com/{repo}", meta={**meta, "branch": p.get("ref")}, **base)]
    if t == "ReleaseEvent":
        rel = p.get("release") or {}
        return [_ev("github", e["id"], "vcs_release", ts, f"release {rel.get('tag_name')} {repo}",
                    url=rel.get("html_url"), meta=meta, **base)]
    return [_ev("github", e["id"], "other", ts, f"{t} {repo}", meta=meta, **base)]


TIMELINE_EVENTS = {"reviewed", "commented", "merged", "closed", "reopened", "line-commented"}


def timeline_kind(name: str, state: str, is_pr: bool) -> str:
    if name == "reviewed":
        return review_kind(state)
    if name == "line-commented":
        return "pr_review_comment"
    if name == "commented":
        return "pr_comment" if is_pr else "issue_comment"
    return pr_kind(name) if is_pr else issue_kind(name)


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
        base_meta = {"repo": repo, "number": n, "pr_title": title if is_pr else None, "backfill": True,
                     **({} if is_pr else {"issue": f"{repo}#{n}"})}
        created = parse_ts(it.get("created_at"))
        if (it.get("user") or {}).get("login", "").lower() == me and created and day.contains(created) and created < until:
            res.events.append(Event(
                id=stable_id("github", "bf", repo, n, "opened"), source="github",
                kind="pr_opened" if is_pr else "issue_created",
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
            if kind_name not in TIMELINE_EVENTS or _actor(ev) != me:
                continue
            ts = parse_ts(ev.get("submitted_at") or ev.get("created_at"))
            if not ts or not day.contains(ts) or ts >= until:
                continue
            action = (ev.get("state") or kind_name).lower()
            kind = timeline_kind(kind_name, action, is_pr)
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
                   if e.kind.startswith("pr_") and e.kind != "pr_activity" and e.meta.get("number")
                   and not e.meta.get("pr_title")})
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
                e.meta["action"], e.kind = "merged", "pr_merged"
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


# ------------------------------------------------------------------ provider
import re  # noqa: E402

from ..sources.provider import EntityType, Provider  # noqa: E402

GH_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(pull|issues)/(\d+)")
# Commands that WRITE to GitHub (comments, reviews, issue/PR create/close/merge, API POST/PATCH…);
# reads (`gh pr view`, `gh api ... --jq`) don't match.
GH_WRITE_RE = re.compile(
    r"\bgh\s+(?:pr|issue)\s+(?:comment|review|create|close|merge|edit|reopen|ready)\b[^\n;|&]*"
    r"|\bgh\s+api\b[^\n;|&]*?(?:-X\s*(?:POST|PATCH|PUT|DELETE)|--method\s+(?:POST|PATCH|PUT|DELETE)"
    r"|\s-[fF]\s+\w+=|--(?:raw-)?field\s+\w+=|--input\b)[^\n;|&]*",
    re.I,
)
# What a write command can have produced. Unknown shapes stay permissive.
REVIEW_K = {"pr_review", "pr_approved", "pr_review_comment"}
COMMENT_K = {"pr_comment", "issue_comment"}
PR_K = {"pr_opened", "pr_merged", "pr_closed", "pr_updated"}
ISSUE_K = {"issue_created", "issue_change"}
CMD_KINDS = [
    (re.compile(r"gh\s+pr\s+review\b"), REVIEW_K),
    (re.compile(r"gh\s+(?:pr|issue)\s+comment\b"), COMMENT_K),
    (re.compile(r"gh\s+pr\s+(?:create|close|merge|reopen|ready|edit)\b"), PR_K),
    (re.compile(r"gh\s+issue\s+(?:create|close|reopen|edit)\b"), ISSUE_K),
    (re.compile(r"/pulls/\d+/(?:comments|reviews)|/pulls/comments/\d+/replies"), REVIEW_K),
    (re.compile(r"/issues/\d+/comments"), COMMENT_K),
    (re.compile(r"/pulls/\d+/merge|/pulls\b(?!/)"), PR_K),
    (re.compile(r"/issues/\d+\b(?!/)|/issues\b(?!/)"), ISSUE_K),
]
NUM_RE = re.compile(r"gh\s+(?:pr|issue)\s+\w+\s+#?(\d+)|/(?:pulls|issues)/(\d+)")


def write_fragments(cmd: str) -> list[str]:
    out = []
    for m in GH_WRITE_RE.finditer(cmd):
        frag = m.group(0)
        if "graphql" in frag and "mutation" not in cmd:
            continue  # GraphQL queries are reads
        if re.search(r"(?:-X\s*|--method\s+)GET\b", frag, re.I):
            continue  # explicit GET with -f params is a read
        out.append(frag.strip()[:160])
    return out


def kind_compatible(command: str, kind: str, number: int | None) -> bool:
    for rx, kinds in CMD_KINDS:
        if rx.search(command):
            if kind not in kinds:
                return False
            break
    m = NUM_RE.search(command)
    cmd_num = int(m.group(1) or m.group(2)) if m else None
    return cmd_num is None or number is None or cmd_num == number


def gh_link(acc: Any, repo: str, n: int, kind: str, title: str = "", role: str = "mention", weak: bool = False) -> None:
    url = f"https://github.com/{repo}/{'issues' if kind == 'issue' else 'pull'}/{n}"
    acc.add(f"gh:{repo.lower()}#{n}", "gh_" + kind, title, url, role, weak)


def _subject(e: Event, acc: Any) -> None:
    from ..entities import _num, clean_title, repo_name

    repo = str(e.meta.get("repo") or "")
    if not repo:
        return
    acc.add(f"repo:{repo_name(repo)}", "repo", repo_name(repo), role="subject")
    n = _num(e.meta.get("number"))
    if n is not None:
        is_issue = e.kind.startswith("issue") or "/issues/" in (e.url or "")
        gh_link(acc, repo, n, "issue" if is_issue else "pr", str(e.meta.get("pr_title") or "") if not is_issue
                else clean_title(e.title), "subject")


def _view_subject(e: Event, page: str, acc: Any) -> None:
    from ..entities import clean_title

    if "#" in page:
        r, num = page.split("#", 1)
        gh_link(acc, r, int(num), "issue" if "/issues/" in (e.url or "") else "pr", clean_title(e.title),
                role="subject", weak=True)


def _mentions(text: str, e: Event, acc: Any, ctx: Any) -> None:
    for r, kind, num in GH_URL_RE.findall(text):
        gh_link(acc, r, int(num), "issue" if kind == "issues" else "pr")


def _agent_write_subject(what: str, acc: Any) -> None:
    from ..linking import REPO_RE

    r, num = REPO_RE.search(what), NUM_RE.search(what)
    if r and num:
        gh_link(acc, r.group(1) or r.group(2), int(num.group(1) or num.group(2)),
                "issue" if re.search(r"\bissue\b|/issues/", what) else "pr")


def _browser_rules(cfg: dict[str, Any]) -> None:
    """Which GitHub orgs/users count as work in browser history (personal.yaml github.orgs_in_browser)."""
    orgs = cfg.get("identity", {}).get("github_orgs")
    if not orgs:
        return
    rules = [r for r in cfg["sources"]["browser"].get("rules", []) if r.get("site") != "github"]
    for org in orgs:
        for part, kind in (("pull", "pr_view"), ("issues", "issue_view")):
            rules.append({"site": "github", "like": f"https://github.com/{org}/%/{part}/%",
                          "pattern": rf"github\.com/({org}/[^/]+)/{part}/(\d+)", "id": r"\1#\2",
                          "kind": kind, "label": "opened GitHub"})
    cfg["sources"]["browser"]["rules"] = rules


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import FAIL, OK, WARN, Check, _run

    code, out = _run(["gh", "auth", "status", "--hostname", "github.com"])
    if code == 127:
        return Check("github", "GitHub", FAIL, "gh not installed", "brew install gh && gh auth login")
    if code != 0:
        return Check("github", "GitHub", FAIL, "gh not signed in", "gh auth login")
    m = re.search(r"account (\S+)", out)
    login = m.group(1) if m else "?"
    want = ctx.cfg["identity"]["github_login"]
    if login.lower() != want.lower():
        return Check("github", "GitHub", WARN, f"gh is signed in as {login}, config says {want}",
                     "fix identity.github_login or run `gh auth switch`")
    return Check("github", "GitHub", OK, f"gh: {login}")


PROVIDER = Provider(
    name="github", label="GitHub", collect=collect, order=50,
    kinds=[*PR_K, *REVIEW_K, *COMMENT_K, *ISSUE_K, "pr_activity", "issue_activity", "pr_view", "issue_view",
           "vcs_push", "vcs_ref", "vcs_release"],  # commits themselves are counted from local git
    agent_kinds=REVIEW_K | COMMENT_K | PR_K | ISSUE_K,
    personal_keys={"github.search_extra": ("sources", "github", "search_extra"),
                   "github.orgs_in_browser": ("identity", "github_orgs")},
    configure_personal=_browser_rules,
    check=_check,
    entity_types={"gh_pr": EntityType("gh", "pr", "GitHub PR", "PR"),
                  "gh_issue": EntityType("gh", "issue", "GitHub issue", "issue")},
    subject=_subject, view_subject=_view_subject, mentions=_mentions,
    agent_write_subject=_agent_write_subject,
    agent_match=lambda command, ev: kind_compatible(command, ev.kind, ev.meta.get("number")),
    agent_commands=write_fragments,
    init_question="GitHub (via gh)", init_default=lambda d: d["gh"],
)
