"""REST transport: adapters return the payload shapes the collectors parse; config derivation; checks."""

from __future__ import annotations

import copy
import tomllib
from importlib import resources

import pytest

from mwd import checks, rest_api
from mwd.collectors import bitbucket, jira
from mwd.collectors.bitbucket import BB_URL_RE
from mwd.mcp_gateway import Gateway, ToolCall
from mwd.personal import _apply_services
from mwd.timeutil import Day


class FakeHttp:
    """Path -> response (callable gets params). Records requests."""

    def __init__(self, routes):
        self.routes = routes
        self.seen = []

    def get(self, path, params=None, raw=False):
        self.seen.append((path, params))
        r = self.routes[path]
        return r(params) if callable(r) else r


def _base_cfg():
    return tomllib.loads(resources.files("mwd").joinpath("default_config.toml").read_text())


# --------------------------------------------------------------------------- Jira

JIRA_ISSUE = {
    "key": "ABC-1",
    "fields": {"summary": "Fix login", "status": {"name": "In Progress"},
               "comment": {"total": 1, "comments": [{"created": "2026-11-10T10:00:00.000+0000", "body": "done",
                                                      "author": {"name": "ivan", "displayName": "Ivan"}}]}},
    "changelog": {"total": 1, "histories": [{"created": "2026-11-10T09:00:00.000+0000",
                                             "author": {"name": "ivan", "displayName": "Ivan"},
                                             "items": [{"field": "status", "fromString": "Open", "toString": "In Progress"}]}]},
}


def test_jira_server_shapes_and_me_by_login():
    http = FakeHttp({
        "/rest/api/2/myself": {"name": "ivan", "key": "ivan", "displayName": "Ivan"},
        "/rest/api/2/search": {"total": 1, "startAt": 0, "issues": [{"key": "ABC-1", "fields": {"summary": "Fix login"}}]},
        "/rest/api/2/issue/ABC-1": JIRA_ISSUE,
    })
    api = rest_api.JiraAPI({"url": "https://jira.example.com", "_me_email": "ivan@example.com"}, http=http)
    s, i = api.call_many([ToolCall("jira_search", {"jql": "x", "limit": 50, "start_at": 0}),
                          ToolCall("jira_get_issue", {"issue_key": "ABC-1"})])
    assert s.ok and s.payloads[0]["issues"][0] == {"key": "ABC-1", "summary": "Fix login", "status": {}, "updated": None}
    issue = i.payloads[0]
    assert issue["changelogs"][0]["items"] == [{"field": "status", "from_string": "Open", "to_string": "In Progress"}]
    # email hidden on the server: the adapter marks my own entries with my e-mail so `_me()` works
    assert issue["changelogs"][0]["author"]["email"] == "ivan@example.com"
    assert issue["comments"][0]["body"] == "done"


def test_jira_cloud_token_paging_and_changelog_paging():
    pages = {None: {"issues": [{"key": "ABC-1", "fields": {}}], "nextPageToken": "t2", "isLast": False},
             "t2": {"issues": [{"key": "ABC-2", "fields": {}}], "isLast": True}}
    issue = copy.deepcopy(JIRA_ISSUE)
    issue["changelog"]["total"] = 2
    http = FakeHttp({
        "/rest/api/2/myself": {"accountId": "acc-me", "displayName": "Ivan"},
        "/rest/api/2/search/jql": lambda p: pages[p.get("nextPageToken")],
        "/rest/api/2/issue/ABC-1": issue,
        "/rest/api/2/issue/ABC-1/changelog": {"isLast": True, "values": [
            {"created": "2026-11-10T11:00:00.000+0000", "author": {"accountId": "acc-me"}, "items": []}]},
    })
    api = rest_api.JiraAPI({"url": "https://example.atlassian.net", "_me_email": "me@x"}, http=http)
    s = api.t_jira_search("x", limit=50, start_at=0)
    assert [x["key"] for x in s["issues"]] == ["ABC-1", "ABC-2"] and s["total"] == 2
    got = api.t_jira_get_issue("ABC-1")
    assert len(got["changelogs"]) == 2 and got["changelogs"][1]["author"]["email"] == "me@x"


def test_jira_collector_over_api(monkeypatch):
    http = FakeHttp({
        "/rest/api/2/myself": {"name": "ivan"},
        "/rest/api/2/search": {"total": 1, "startAt": 0, "issues": [{"key": "ABC-1", "fields": {}}]},
        "/rest/api/2/issue/ABC-1": JIRA_ISSUE,
    })
    monkeypatch.setattr(rest_api, "Http", lambda *a, **k: http)
    src = {"_name": "jira", "transport": "api", "url": "https://jira.example.com", "_me_email": "ivan@example.com",
           "candidate_jql": "x", "url_template": "https://jira.example.com/browse/{key}"}
    cfg = {"identity": {"email": "ivan@example.com"}, "mcp_fetcher": {}, "_context_events": []}
    res = jira.collect(Day.parse("2026-11-10"), src, cfg)
    kinds = sorted(e.kind for e in res.events)
    assert kinds == ["issue_change", "issue_comment"], res.warnings
    assert res.events[0].url == "https://jira.example.com/browse/ABC-1"


def test_gateway_api_without_token_fails_every_call(monkeypatch):
    monkeypatch.delenv("MWD_JIRA_TOKEN", raising=False)
    gw = Gateway({"_name": "jira", "transport": "api", "url": "https://jira.example.com"}, {})
    out = gw.call_many([ToolCall("jira_search", {"jql": "x"}), ToolCall("jira_get_issue", {"issue_key": "A-1"})])
    assert gw.used == "api" and all(not o.ok and "MWD_JIRA_TOKEN" in o.error for o in out)


# --------------------------------------------------------------------------- Confluence


def test_confluence_search_shape():
    http = FakeHttp({
        "/rest/api/user/current": {"accountId": "a"},
        "/rest/api/content/search": {"_links": {"base": "https://example.atlassian.net/wiki"}, "results": [
            {"id": "1", "title": "Design", "type": "page", "space": {"key": "ENG", "name": "Eng"},
             "version": {"when": "2026-11-10T10:00:00Z"}, "history": {"createdDate": "2026-11-01T10:00:00Z"},
             "_links": {"webui": "/spaces/ENG/pages/1"}}]},
    })
    api = rest_api.ConfluenceAPI({"url": "https://example.atlassian.net/wiki"}, http=http)
    [page] = api.t_confluence_search("contributor = currentUser()", limit=50)
    assert page["url"] == "https://example.atlassian.net/wiki/spaces/ENG/pages/1"
    assert page["space"] == {"key": "ENG", "name": "Eng"} and page["updated"] == "2026-11-10T10:00:00Z"


# --------------------------------------------------------------------------- Bitbucket


def test_bitbucket_server_wraps_native_answers():
    http = FakeHttp({"/plugins/servlet/applinks/whoami": "ivan",
                     "/rest/api/1.0/projects/ABC/repos/web/pull-requests": {"values": [{"id": 1}], "isLastPage": True}})
    api = rest_api.BitbucketServerAPI({"url": "https://git.example.com"}, http=http)
    [o] = api.call_many([ToolCall("list_pull_requests", {"project_key": "ABC", "repo_slug": "web", "state": "ALL",
                                                         "limit": 25, "start": 0})])
    assert o.ok and o.payloads[0]["result"]["values"] == [{"id": 1}]


def test_bitbucket_cloud_translated_to_server_shape():
    me = {"uuid": "{me}", "display_name": "Ivan"}
    other = {"uuid": "{o}", "display_name": "Olga", "nickname": "olga"}
    pr = {"id": 7, "title": "Add cache", "state": "OPEN", "updated_on": "2026-11-10T10:00:00+00:00",
          "author": other, "reviewers": [me], "participants": [{"user": me}],
          "source": {"branch": {"name": "feat/ABC-1"}}, "links": {"html": {"href": "https://bitbucket.org/acme/web/pull-requests/7"}}}
    http = FakeHttp({
        "/user": me,
        "/repositories/acme/web/pullrequests": {"values": [pr]},
        "/repositories/acme/web/pullrequests/7/activity": {"values": [
            {"approval": {"date": "2026-11-10T10:05:00+00:00", "user": me}},
            {"comment": {"id": 5, "created_on": "2026-11-10T10:01:00+00:00", "user": me, "content": {"raw": "LGTM"}}},
            {"update": {"date": "2026-11-09T09:00:00+00:00", "state": "OPEN", "author": other}},
        ]},
    })
    api = rest_api.BitbucketCloudAPI({"url": "https://bitbucket.org", "_me_email": "me@x"}, http=http)
    lst = api.t_list_pull_requests("ACME", "web", state="ALL", limit=25, start=0)["result"]
    assert lst["isLastPage"] and lst["values"][0]["fromRef"]["displayId"] == "feat/ABC-1"
    assert lst["values"][0]["reviewers"][0]["user"]["emailAddress"] == "me@x"  # me, by uuid
    assert lst["values"][0]["author"]["user"]["emailAddress"] == ""
    acts = api.t_get_pull_request_activities("acme", "web", 7)["result"]["values"]
    assert [a["action"] for a in acts] == ["APPROVED", "COMMENTED", "OPENED"]
    assert acts[1]["comment"]["text"] == "LGTM" and isinstance(acts[0]["createdDate"], int)
    params = next(p for path, p in http.seen if path.endswith("/pullrequests"))
    states = [v for k, v in params if k == "state"]
    assert states == ["OPEN", "MERGED", "DECLINED", "SUPERSEDED"]


def test_bitbucket_cloud_discovery_links_and_scp_remote():
    cloud = bitbucket.web_re("bitbucket.org", cloud=True)
    assert cloud.findall("see https://bitbucket.org/Acme/web/pull-requests/7 and https://bitbucket.org/account/signin") \
        == [("Acme", "", "web", "7")]
    rr = bitbucket.remote_re(r"bitbucket\.org")
    assert rr.search("git@bitbucket.org:acme/web.git").groups() == ("acme", "web")
    srv = bitbucket.remote_re(r"git\.example\.com")
    assert srv.search("ssh://git@git.example.com:7999/abc/web.git").groups() == ("abc", "web")
    assert srv.search("https://git.example.com/scm/ABC/web.git").groups() == ("ABC", "web")
    assert bitbucket._repo_key("Acme", "web", cloud=True) == "acme/web"
    m = BB_URL_RE.findall("https://bitbucket.org/acme/web/pull-requests/7")
    assert m == [("", "", "", "acme", "web", "7")]


# --------------------------------------------------------------------------- config derivation


def test_services_derive_transport_links_and_browser_rules():
    cfg = _base_cfg()
    cfg["identity"]["email"] = "me@x"
    cfg["sources"]["jira"].update(url="https://example.atlassian.net/")
    cfg["sources"]["confluence"].update(url="https://wiki.example.com", access="mcp", mcp_url="https://mcp.example.com/c")
    cfg["sources"]["bitbucket"].update(url="https://bitbucket.org")
    _apply_services(cfg)
    j, c, b = (cfg["sources"][n] for n in ("jira", "confluence", "bitbucket"))
    assert j["transport"] == "api" and j["url_template"] == "https://example.atlassian.net/browse/{key}"
    assert c["transport"] == "claude"
    assert b["flavor"] == "cloud" and b["web_host"] == "bitbucket.org" and b["remote_hosts_re"] == r"bitbucket\.org"
    rules = {r["site"]: r for r in cfg["sources"]["browser"]["rules"]}
    import re
    assert re.search(rules["jira"]["pattern"], "https://example.atlassian.net/browse/ABC-12").group(1) == "ABC-12"
    assert re.search(rules["bitbucket"]["pattern"], "https://bitbucket.org/acme/web/pull-requests/3")
    assert rules["confluence"]["like"] == "https://wiki.example.com/%"
    assert rest_api.auth_mode(j) == "basic" and rest_api.auth_mode({"url": "https://jira.example.com"}) == "bearer"


def test_no_vendor_hosts_in_defaults():
    text = resources.files("mwd").joinpath("default_config.toml").read_text().lower()
    cfg = _base_cfg()
    _apply_services(cfg)
    assert cfg["sources"]["browser"]["rules"] == []  # nothing until the user sets addresses
    assert all(not cfg["sources"][n]["enabled"] and not cfg["sources"][n]["url"] for n in ("jira", "confluence", "bitbucket"))
    assert "mcp_url = \"\"" in text  # no server addresses shipped


# --------------------------------------------------------------------------- checks / VPN


@pytest.mark.parametrize("vpn, expect", [(True, "VPN"), (False, "address")])
def test_vpn_hint_only_when_configured(monkeypatch, vpn, expect):
    cfg = _base_cfg()
    cfg.update(_config_files=[], _personal_file="/p.yaml", _personal_warnings=[])
    cfg["identity"].update(email="me@x", name="Me", github_login="me")
    cfg["output"]["data_dir"] = "/tmp"
    cfg["sources"]["jira"].update(enabled=True, url="https://jira.example.com", vpn=vpn)
    _apply_services(cfg)
    monkeypatch.setattr(checks, "_reachable", lambda h, p, timeout=4.0: "DNS does not resolve")
    out, unreachable = checks.run_prereqs(cfg, ["jira"], "none")
    net = next(c for c in out if c.key == "net")
    assert net.status == checks.FAIL and expect in net.fix and ("VPN" in net.fix) == vpn
    assert set(unreachable) == {"jira"}
    assert ("VPN" in checks._unreachable_check("jira", cfg["sources"]["jira"], "x").fix) == vpn


def test_api_check_names_missing_env(monkeypatch):
    monkeypatch.delenv("MWD_JIRA_TOKEN", raising=False)
    monkeypatch.delenv("MWD_JIRA_USER", raising=False)
    c = checks._api_check("jira", {"url": "https://example.atlassian.net"})
    assert c.status == checks.FAIL and "MWD_JIRA_TOKEN" in c.detail and "MWD_JIRA_USER" in c.detail
    assert checks._api_check("jira", {"url": ""}).status == checks.FAIL
