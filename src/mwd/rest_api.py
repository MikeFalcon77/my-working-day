"""Direct REST access to Jira, Confluence and Bitbucket (no MCP server, no LLM).

Each adapter answers the same fixed tool calls the collectors make over MCP (`jira_search`,
`list_pull_requests`, ...) and returns payloads in the shape those collectors already parse, so
`transport = "api"` is a drop-in for `transport = "claude" | "direct"`.

Supported servers:
  Jira        Cloud (email + API token) and Server/Data Center (personal access token)
  Confluence  Cloud and Server/Data Center
  Bitbucket   Server/Data Center (REST 1.0) and Cloud (API 2.0, translated to the Server shape)

Credentials come only from the environment (or ~/.config/mwd/.env):
  MWD_<SOURCE>_TOKEN  token / PAT / API token
  MWD_<SOURCE>_USER   login or e-mail, for basic auth (Cloud)
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

from .mcp_gateway import CallOutcome, ToolCall, TransportError

CLOUD_HOSTS = ("atlassian.net", "bitbucket.org")


class RestError(TransportError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


def env_names(source: str, src: dict[str, Any]) -> tuple[str, str]:
    up = source.upper()
    return src.get("token_env") or f"MWD_{up}_TOKEN", src.get("user_env") or f"MWD_{up}_USER"


def flavor_of(src: dict[str, Any]) -> str:
    """cloud | server: explicit setting, else guessed from the host."""
    if src.get("flavor") in ("cloud", "server"):
        return src["flavor"]
    host = urllib.parse.urlparse(src.get("url") or "").hostname or ""
    return "cloud" if host.endswith(CLOUD_HOSTS) else "server"


def auth_mode(src: dict[str, Any]) -> str:
    if src.get("auth") in ("basic", "bearer"):
        return src["auth"]
    return "basic" if flavor_of(src) == "cloud" else "bearer"


class Http:
    """Minimal JSON-over-HTTPS client: auth header, retries on 429/5xx, readable errors."""

    def __init__(self, base: str, source: str, src: dict[str, Any], fetcher: dict[str, Any] | None = None):
        self.base = base.rstrip("/")
        self.source = source
        self.timeout = float(src.get("timeout_s", 60))
        self.retries = int((fetcher or {}).get("retries", 3))
        self.backoff = float(src.get("backoff_s", 5))
        token_env, user_env = env_names(source, src)
        token, user = os.environ.get(token_env, ""), os.environ.get(user_env, "")
        if not token:
            raise RestError(f"no token: variable {token_env} (in ~/.config/mwd/.env)")
        mode = auth_mode(src)
        if mode == "basic":
            if not user:
                raise RestError(f"no login for basic auth: variable {user_env}")
            self.auth = "Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()
        else:
            self.auth = f"Bearer {token}"

    def get(self, path: str, params: dict[str, Any] | list[tuple[str, Any]] | None = None, raw: bool = False) -> Any:
        url = path if path.startswith("http") else self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, headers={"Authorization": self.auth, "Accept": "application/json"})
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    body = r.read().decode("utf-8", errors="replace")
                return body if raw else json.loads(body or "null")
            except urllib.error.HTTPError as e:
                text = e.read().decode("utf-8", errors="replace")[:300]
                if (e.code == 429 or e.code >= 500) and attempt < self.retries:
                    delay = float(e.headers.get("Retry-After") or self.backoff * (attempt + 1))
                    time.sleep(min(delay, 60))
                    continue
                hint = {401: " — wrong or expired token", 403: " — no permission"}.get(e.code, "")
                raise RestError(f"HTTP {e.code} {path}{hint}: {text}", e.code) from e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < self.retries:
                    time.sleep(self.backoff * (attempt + 1))
                    continue
                reason = getattr(e, "reason", e)
                raise RestError(f"{self.base}: no connection ({reason})") from e
            except json.JSONDecodeError as e:
                raise RestError(f"{path}: response is not JSON (wrong address?)") from e
        raise RestError(f"{path}: retries exhausted")  # pragma: no cover


class RestAPI:
    """Base adapter: tool name -> method `t_<tool>`; one CallOutcome per call."""

    source = ""

    def __init__(self, src: dict[str, Any], fetcher: dict[str, Any] | None = None, http: Http | None = None):
        self.src = src
        self.me_email = (src.get("_me_email") or "").lower()
        self.parallel = max(1, int(src.get("parallel", (fetcher or {}).get("parallel", 4))))
        self.http = http or Http(self.api_base(), self.source, src, fetcher)
        self._me: dict[str, Any] | None = None

    def api_base(self) -> str:
        return (self.src.get("url") or "").rstrip("/")

    def whoami(self) -> dict[str, Any]:  # pragma: no cover - per adapter
        raise NotImplementedError

    def me(self) -> dict[str, Any]:
        if self._me is None:
            self._me = self.whoami()
        return self._me

    def call_many(self, calls: list[ToolCall]) -> list[CallOutcome]:
        self.me()  # fail fast (auth/network) before fanning out
        def one(c: ToolCall) -> CallOutcome:
            fn: Callable[..., Any] | None = getattr(self, "t_" + c.tool, None)
            if fn is None:
                return CallOutcome(c, False, error=f"tool {c.tool} is not supported by the REST adapter")
            try:
                return CallOutcome(c, True, [fn(**c.args)])
            except RestError as e:
                return CallOutcome(c, False, error=str(e))
            except (KeyError, TypeError, ValueError) as e:
                return CallOutcome(c, False, error=f"{c.tool}: {type(e).__name__}: {e}")
        with ThreadPoolExecutor(max_workers=self.parallel) as pool:
            return list(pool.map(one, calls))


# --------------------------------------------------------------------------- Jira


class JiraAPI(RestAPI):
    source = "jira"

    def whoami(self) -> dict[str, Any]:
        d = self.http.get("/rest/api/2/myself")
        return {"id": d.get("accountId") or d.get("key") or d.get("name"), "name": d.get("displayName"),
                "ids": {x for x in (d.get("accountId"), d.get("key"), d.get("name")) if x}}

    def _user(self, u: dict[str, Any] | None) -> dict[str, Any]:
        u = u or {}
        ids = {x for x in (u.get("accountId"), u.get("key"), u.get("name")) if x}
        mine = bool(ids & self.me()["ids"])
        # an id match is definitive: my e-mail even if the server shows another (or none)
        return {"email": self.me_email if mine and self.me_email else (u.get("emailAddress") or ""),
                "name": u.get("name") or u.get("accountId") or "", "display_name": u.get("displayName") or ""}

    def t_jira_search(self, jql: str, fields: str = "summary,status,updated", limit: int = 50, start_at: int = 0,
                      **_: Any) -> dict[str, Any]:
        def short(it: dict[str, Any]) -> dict[str, Any]:
            f = it.get("fields") or {}
            return {"key": it.get("key"), "summary": f.get("summary"), "status": f.get("status") or {},
                    "updated": f.get("updated")}
        if flavor_of(self.src) == "cloud":
            # Cloud removed offset search; /search/jql pages by token. Fetch all here (capped), slice.
            issues, token = [], None
            cap = int(self.src.get("max_issues", 150)) * 2
            while len(issues) < cap:
                params = {"jql": jql, "fields": fields, "maxResults": 100}
                if token:
                    params["nextPageToken"] = token
                d = self.http.get("/rest/api/2/search/jql", params)
                issues += [short(i) for i in d.get("issues") or []]
                token = d.get("nextPageToken")
                if d.get("isLast", True) or not token:
                    break
            page = issues[start_at:start_at + int(limit)]
            return {"total": len(issues), "start_at": start_at, "issues": page}
        d = self.http.get("/rest/api/2/search", {"jql": jql, "fields": fields, "startAt": start_at, "maxResults": limit})
        return {"total": d.get("total", 0), "start_at": d.get("startAt", start_at),
                "issues": [short(i) for i in d.get("issues") or []]}

    def t_jira_get_issue(self, issue_key: str, fields: str = "summary,status,updated", expand: str = "changelog",
                         comment_limit: int = 100, update_history: bool = False, **_: Any) -> dict[str, Any]:
        path = f"/rest/api/2/issue/{urllib.parse.quote(issue_key)}"
        d = self.http.get(path, {"fields": fields, "expand": expand, "updateHistory": str(bool(update_history)).lower()})
        f = d.get("fields") or {}
        cl = d.get("changelog") or {}
        histories = list(cl.get("histories") or [])
        if cl.get("total", 0) > len(histories) and flavor_of(self.src) == "cloud":
            start = len(histories)
            while start < cl["total"]:
                page = self.http.get(f"{path}/changelog", {"startAt": start, "maxResults": 100})
                histories += page.get("values") or []
                if page.get("isLast", True) or not page.get("values"):
                    break
                start = len(histories)
        cm = f.get("comment") or {}
        comments = list(cm.get("comments") or [])
        if cm.get("total", 0) > len(comments):
            start = len(comments)
            while start < min(cm["total"], int(comment_limit) * 5):
                page = self.http.get(f"{path}/comment", {"startAt": start, "maxResults": 100})
                comments += page.get("comments") or []
                if not page.get("comments"):
                    break
                start = len(comments)
        return {
            "key": d.get("key", issue_key),
            "summary": f.get("summary"),
            "status": f.get("status") or {},
            "changelogs": [{"created": h.get("created"), "author": self._user(h.get("author")),
                            "items": [{"field": i.get("field"), "from_string": i.get("fromString"),
                                       "to_string": i.get("toString")} for i in h.get("items") or []]}
                           for h in histories],
            "comments": [{"created": c.get("created"), "body": c.get("body") if isinstance(c.get("body"), str) else "",
                          "author": self._user(c.get("author"))} for c in comments],
        }


# --------------------------------------------------------------------------- Confluence


class ConfluenceAPI(RestAPI):
    source = "confluence"

    def whoami(self) -> dict[str, Any]:
        d = self.http.get("/rest/api/user/current")
        return {"id": d.get("accountId") or d.get("username"), "name": d.get("displayName") or d.get("publicName")}

    def t_confluence_search(self, query: str, limit: int = 50, **_: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            d = self.http.get("/rest/api/content/search", {"cql": query, "limit": min(int(limit), 50), "start": start,
                                                            "expand": "space,version,history"})
            base = ((d.get("_links") or {}).get("base") or self.api_base()).rstrip("/")
            for r in d.get("results") or []:
                links = r.get("_links") or {}
                out.append({
                    "id": r.get("id"), "title": r.get("title"), "type": r.get("type"),
                    "space": {k: (r.get("space") or {}).get(k) for k in ("key", "name")},
                    "updated": (r.get("version") or {}).get("when"),
                    "created": (r.get("history") or {}).get("createdDate"),
                    "url": base + links["webui"] if links.get("webui") else None,
                })
            got = len(d.get("results") or [])
            if not got or len(out) >= int(limit) or not (d.get("_links") or {}).get("next"):
                return out[: int(limit)]
            start += got


# --------------------------------------------------------------------------- Bitbucket Server / DC


class BitbucketServerAPI(RestAPI):
    source = "bitbucket"

    def whoami(self) -> dict[str, Any]:
        name = (self.http.get("/plugins/servlet/applinks/whoami", raw=True) or "").strip()
        if not name:
            raise RestError("Bitbucket: token not accepted (whoami is empty)", 401)
        return {"id": name, "name": name}

    @staticmethod
    def _repo(project_key: str, repo_slug: str) -> str:
        return f"/rest/api/1.0/projects/{urllib.parse.quote(project_key)}/repos/{urllib.parse.quote(repo_slug)}"

    def t_get_repository(self, project_key: str, repo_slug: str, **_: Any) -> dict[str, Any]:
        return {"result": self.http.get(self._repo(project_key, repo_slug))}

    def t_list_pull_requests(self, project_key: str, repo_slug: str, state: str = "ALL", limit: int = 25,
                             start: int = 0, **_: Any) -> dict[str, Any]:
        return {"result": self.http.get(self._repo(project_key, repo_slug) + "/pull-requests",
                                        {"state": state, "limit": limit, "start": start, "order": "NEWEST"})}

    def t_get_pull_request(self, project_key: str, repo_slug: str, pr_id: int, **_: Any) -> dict[str, Any]:
        return {"result": self.http.get(self._repo(project_key, repo_slug) + f"/pull-requests/{int(pr_id)}")}

    def t_get_pull_request_activities(self, project_key: str, repo_slug: str, pr_id: int, limit: int = 50,
                                      **_: Any) -> dict[str, Any]:
        return {"result": self.http.get(self._repo(project_key, repo_slug) + f"/pull-requests/{int(pr_id)}/activities",
                                        {"limit": limit})}


# --------------------------------------------------------------------------- Bitbucket Cloud


def _ms(ts: str | None) -> int | None:
    if not ts:
        return None
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)


class BitbucketCloudAPI(RestAPI):
    """Bitbucket Cloud API 2.0, translated to the Bitbucket Server shapes the collector parses.
    `project_key` is the workspace."""

    source = "bitbucket"
    STATES = ("OPEN", "MERGED", "DECLINED", "SUPERSEDED")

    def api_base(self) -> str:
        return (self.src.get("api_url") or "https://api.bitbucket.org/2.0").rstrip("/")

    def whoami(self) -> dict[str, Any]:
        d = self.http.get("/user")
        return {"id": d.get("uuid"), "name": d.get("display_name") or d.get("nickname")}

    def _user(self, u: dict[str, Any] | None) -> dict[str, Any]:
        u = u or {}
        mine = bool(u.get("uuid")) and u.get("uuid") == self.me().get("id")
        return {"displayName": u.get("display_name") or "", "name": u.get("nickname") or u.get("account_id") or "",
                "emailAddress": self.me_email if mine else ""}

    @staticmethod
    def _repo(ws: str, repo: str) -> str:
        return f"/repositories/{urllib.parse.quote(ws.lower())}/{urllib.parse.quote(repo)}"

    def _pr(self, p: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": p.get("id"), "title": p.get("title") or "", "description": p.get("description") or "",
            "state": p.get("state"), "updatedDate": _ms(p.get("updated_on")), "createdDate": _ms(p.get("created_on")),
            "author": {"user": self._user(p.get("author"))},
            "reviewers": [{"user": self._user(r)} for r in p.get("reviewers") or []],
            "participants": [{"user": self._user(x.get("user"))} for x in p.get("participants") or []],
            "fromRef": {"displayId": ((p.get("source") or {}).get("branch") or {}).get("name")},
            "links": {"self": [{"href": ((p.get("links") or {}).get("html") or {}).get("href")}]},
        }

    def t_get_repository(self, project_key: str, repo_slug: str, **_: Any) -> dict[str, Any]:
        d = self.http.get(self._repo(project_key, repo_slug))
        parent = (d.get("parent") or {}).get("full_name")
        if parent and "/" in parent:
            ws, slug = parent.split("/", 1)
            return {"result": {"slug": repo_slug, "origin": {"project": {"key": ws}, "slug": slug}}}
        return {"result": {"slug": repo_slug}}

    def t_list_pull_requests(self, project_key: str, repo_slug: str, state: str = "ALL", limit: int = 25,
                             start: int = 0, **_: Any) -> dict[str, Any]:
        pagelen = max(1, min(int(limit), 50))
        states = self.STATES if state.upper() == "ALL" else (state.upper(),)
        params: list[tuple[str, Any]] = [("state", s) for s in states] + [
            ("pagelen", pagelen), ("page", int(start) // pagelen + 1), ("sort", "-updated_on"),
            ("fields", "+values.participants,+values.reviewers")]  # "+" = add to defaults
        d = self.http.get(self._repo(project_key, repo_slug) + "/pullrequests", params)
        values = [self._pr(p) for p in d.get("values") or []]
        return {"result": {"values": values, "isLastPage": not d.get("next"), "nextPageStart": int(start) + len(values)}}

    def t_get_pull_request(self, project_key: str, repo_slug: str, pr_id: int, **_: Any) -> dict[str, Any]:
        return {"result": self._pr(self.http.get(self._repo(project_key, repo_slug) + f"/pullrequests/{int(pr_id)}"))}

    def t_get_pull_request_activities(self, project_key: str, repo_slug: str, pr_id: int, limit: int = 50,
                                      **_: Any) -> dict[str, Any]:
        d = self.http.get(self._repo(project_key, repo_slug) + f"/pullrequests/{int(pr_id)}/activity",
                          {"pagelen": min(int(limit), 50)})
        raw = d.get("values") or []
        first_update = max((i for i, a in enumerate(raw) if "update" in a), default=None)  # newest first: last = opening
        out = []
        for i, a in enumerate(raw):
            if "comment" in a:
                c = a["comment"]
                out.append({"id": f"c{c.get('id')}", "action": "COMMENTED", "createdDate": _ms(c.get("created_on")),
                            "user": self._user(c.get("user")), "comment": {"text": (c.get("content") or {}).get("raw") or ""}})
            elif "approval" in a:
                ap = a["approval"]
                out.append({"id": f"a{ap.get('date')}", "action": "APPROVED", "createdDate": _ms(ap.get("date")),
                            "user": self._user(ap.get("user"))})
            elif "changes_requested" in a:
                cr = a["changes_requested"]
                out.append({"id": f"r{cr.get('date')}", "action": "REVIEWED", "createdDate": _ms(cr.get("date")),
                            "user": self._user(cr.get("user"))})
            elif "update" in a:
                u = a["update"]
                st = (u.get("state") or "").upper()
                action = "OPENED" if i == first_update else st if st in ("MERGED", "DECLINED") else "UPDATED"
                out.append({"id": f"u{u.get('date')}", "action": action, "createdDate": _ms(u.get("date")),
                            "user": self._user(u.get("author"))})
        return {"result": {"values": out}}


def make_api(source: str, src: dict[str, Any], fetcher: dict[str, Any] | None = None) -> RestAPI:
    """The REST adapter of a provider (Provider.api_client): answers the same tool calls as its MCP server."""
    from . import sources

    p = sources.get(source)
    if p and p.api_client:
        return p.api_client(src, fetcher)
    supported = ", ".join(n for n, q in sources.providers().items() if q.api_client)
    raise RestError(f"{source}: direct API is not supported (only {supported})")
