"""YouTrack (through a fake `youtrack` CLI) and Zulip (through a fake zulip.Client), both answering like the
documented REST APIs: one route table per test."""

import json
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlsplit

import pytest

from mwd.timeutil import Day

DAY = Day.of(date(2026, 11, 2), day_start="05:00")


def at(h: float) -> float:
    """Unix seconds, h hours after the start of the working day."""
    return (DAY.start + timedelta(hours=h)).timestamp()


class Fail(Exception):
    """A route raising this is an API error: the CLI exits 1, the Zulip client answers result=error."""


class Api:
    def __init__(self):
        self.routes: dict = {}
        self.calls: list = []  # (path, params, argv-or-None)

    def answer(self, path, params, argv=None):
        self.calls.append((path, params, argv))
        return self.routes[path](params)

    # the `youtrack` CLI: argv -> (exit code, stdout, stderr)
    def youtrack(self, argv, timeout):
        url = next(a for a in argv if a.startswith("/api"))
        parts = urlsplit(url)
        try:
            out = self.answer(parts.path.removeprefix("/api"), dict(parse_qsl(parts.query)), argv)
        except Fail as e:
            return 1, "", json.dumps({"error": {"code": "api_error", "message": str(e)}})
        return 0, json.dumps(out), ""

    # zulip.Client
    base_url = "https://chat.example.com/api/"

    def call_endpoint(self, url=None, method="POST", request=None, timeout=None):
        assert method == "GET"
        try:
            return {"result": "success", **self.answer("/" + url, dict(request or {}))}
        except Fail as e:
            return {"result": "error", "msg": str(e), "code": "BAD_REQUEST"}


@pytest.fixture
def http(monkeypatch):
    from mwd.collectors import youtrack, zulip

    api = Api()
    monkeypatch.setattr(youtrack, "_run", api.youtrack)
    monkeypatch.setattr(zulip, "_client", lambda src: api)
    return api


# ---------------------------------------------------------------- YouTrack

ME_YT = {"id": "1-7", "login": "me", "fullName": "Me Myself"}
BOB = {"id": "1-9", "login": "bob", "fullName": "Bob"}


def act(id, h, author, cat, target, **kw):
    a = {"id": id, "timestamp": int(at(h) * 1000), "author": author, "target": target, **kw}
    if cat:
        a["category"] = {"id": cat}
    return a


def issue(key, summary="S"):
    return {"idReadable": key, "summary": summary, "$type": "Issue"}


def comment(key, cid, text):
    return {"id": cid, "text": text, "issue": issue(key), "$type": "IssueComment"}


def test_youtrack_activities_to_tracker_events(http):
    from mwd.collectors import youtrack

    mine_p1 = [
        act("a1", 1, ME_YT, "IssueCreatedCategory", issue("PRJ-1", "Login fails")),
        act("a2", 2, ME_YT, "CustomFieldCategory", issue("PRJ-1", "Login fails"), field={"name": "State"},
            added=[{"name": "Fixed", "$type": "StateBundleElement"}], removed=[{"name": "Open"}]),
        act("a3", 2, ME_YT, "CustomFieldCategory", issue("PRJ-1"), field={"name": "Assignee"},
            added={"fullName": "Me Myself"}, removed=None),  # a single value, not a list
    ]
    mine_p2 = [
        act("a4", 3, ME_YT, None, comment("PRJ-2", "4-1", "done, see PR"),  # no category: $type says comment
            added=[comment("PRJ-2", "4-1", "done, see PR")], **{"$type": "CommentActivityItem"}),
        act("a5", 3.5, ME_YT, "SummaryCategory", issue("PRJ-2"), added="New title", removed="Old title"),
        act("a6", 3.6, ME_YT, "CommentsCategory", comment("PRJ-2", "4-2", ""), added=[], removed=[{"id": "4-2"}]),
    ]
    others = [
        mine_p1[1],  # the same activity again: counted once
        act("b1", 4, BOB, "CustomFieldCategory", issue("PRJ-3", "Flaky test"), field={"name": "Priority"},
            added=[{"name": "Major"}], removed=[{"name": "Normal"}]),
        act("b2", 5, BOB, "CommentsCategory", comment("PRJ-1", "4-3", "thanks"), added=[comment("PRJ-1", "4-3", "thanks")]),
        act("b3", 30, BOB, "CommentsCategory", comment("PRJ-3", "4-4", "later"), added=[comment("PRJ-3", "4-4", "x")]),
    ]

    def page(p):
        if p.get("issueQuery"):
            return {"activities": others, "hasAfter": False}
        if p.get("cursor") == "c1":
            return {"activities": mine_p2, "hasAfter": False}
        return {"activities": mine_p1, "hasAfter": True, "afterCursor": "c1"}

    states = {"PRJ-1": ("Fixed", 1), "PRJ-2": ("In Progress", None), "PRJ-3": ("Open", None)}
    http.routes = {
        "/users/me": lambda p: ME_YT,
        "/activitiesPage": page,
        **{f"/issues/{k}": (lambda p, k=k: {"idReadable": k, "summary": f"{k} now", "resolved": states[k][1],
                                            "customFields": [{"name": "State", "value": {"name": states[k][0]}},
                                                             {"name": "Assignee", "value": None}]})
           for k in states},
    }
    src = {"url": "https://yt.example.com", "candidate_query": "for: me",
           "status_field": "State", "_me_email": "me@x"}
    res = youtrack.collect(DAY, src, {"mcp_fetcher": {}})
    assert res.status == "ok", res.warnings
    ev = {(e.tags[0], e.kind): e for e in res.events}
    assert sorted(ev) == [("PRJ-1", "issue_activity"), ("PRJ-1", "issue_change"), ("PRJ-1", "issue_created"),
                          ("PRJ-2", "issue_change"), ("PRJ-2", "issue_comment"), ("PRJ-3", "issue_activity")]
    ch = ev[("PRJ-1", "issue_change")]  # State + Assignee in the same minute: one event
    assert ch.meta["status_change"] and ch.meta["status"] == "Fixed" and ch.meta["resolved"]
    assert "status Open → Fixed" in ch.body and "Assignee: ∅ → Me Myself" in ch.body
    assert ch.url == "https://yt.example.com/issue/PRJ-1" and ch.meta["issue"] == "PRJ-1"
    assert ev[("PRJ-2", "issue_comment")].body == "done, see PR"
    assert "summary changed" in ev[("PRJ-2", "issue_change")].body
    assert ev[("PRJ-3", "issue_activity")].meta["context_only"] and "Priority" in ev[("PRJ-3", "issue_activity")].body

    pages = [(p, argv) for path, p, argv in http.calls if path == "/activitiesPage"]
    assert pages[0][1][:4] == ["youtrack", "--json", "--quiet", "raw"]  # read-only `youtrack raw /api/...`
    assert pages[0][0]["author"] == "me" and pages[1][0]["cursor"] == "c1" and pages[2][0]["issueQuery"] == "for: me"
    assert pages[0][0]["start"] == str(int(DAY.start.timestamp() * 1000))
    assert pages[0][0]["end"] == str(int(DAY.end.timestamp() * 1000) - 1)


def test_youtrack_events_flow_through_the_core(http):
    from mwd.collectors import youtrack
    from mwd.entities import extract_day
    from mwd.models import Event
    from mwd.stats import compute_stats

    http.routes = {
        "/users/me": lambda p: ME_YT,
        "/activitiesPage": lambda p: {"activities": [] if p.get("issueQuery") else [
            act("a1", 1, ME_YT, "CommentsCategory", comment("PRJ-1", "4-1", "ok"), added=[comment("PRJ-1", "4-1", "ok")])]},
        "/issues/PRJ-1": lambda p: {"idReadable": "PRJ-1", "summary": "Bug", "customFields": []},
    }
    res = youtrack.collect(DAY, {"url": "https://yt.example.com", "candidate_query": "x"}, {})
    msg = Event(id="t1", source="telegram", kind="msg_sent", ts=res.events[0].ts, title="see PRJ-1 and ABC-2",
                meta={"chat_id": 1, "chat": "dev"})
    keys = {(lk.event_id, lk.key) for lk in extract_day(res.events + [msg], {"ABC", "jira:ABC"})}
    assert {(res.events[0].id, "yt:PRJ-1"), ("t1", "yt:PRJ-1"), ("t1", "jira:ABC-2")} <= keys
    assert ("t1", "jira:PRJ-1") not in keys and ("t1", "yt:ABC-2") not in keys  # each key to its own tracker
    st = compute_stats(DAY, res.events, now=DAY.end)
    assert st["issues_touched"] == 1


def test_youtrack_cli_errors(monkeypatch):
    from mwd.collectors import youtrack

    def missing(argv, timeout):
        raise FileNotFoundError("youtrack")

    monkeypatch.setattr(youtrack, "_run", missing)
    res = youtrack.collect(DAY, {"url": "https://yt.example.com"}, {})
    assert res.status == "error" and "youtrack CLI not found" in res.warnings[0] and "brew install" in res.warnings[0]

    err = {"error": {"code": "unauthorized", "message": "token expired", "suggestion": "run youtrack auth login"}}
    monkeypatch.setattr(youtrack, "_run", lambda argv, t: (1, "", json.dumps(err)))
    with pytest.raises(youtrack.YouTrackError) as e:
        youtrack.YouTrack({"server": "work"}).me()
    assert e.value.code == "unauthorized" and "token expired (run youtrack auth login)" in str(e.value)
    seen = []
    monkeypatch.setattr(youtrack, "_run", lambda argv, t: seen.append(argv) or (0, "{}", ""))
    youtrack.YouTrack({"server": "work"}).get("/issues/PRJ-1", {"fields": "idReadable"})
    assert seen[0] == ["youtrack", "--server", "work", "--json", "--quiet", "raw", "/api/issues/PRJ-1?fields=idReadable"]


def test_youtrack_value_text():
    from mwd.collectors.youtrack import value_text

    assert value_text(None) is None and value_text([]) is None and value_text("") is None
    assert value_text([{"name": "A"}, {"fullName": "B"}, {"login": "c"}]) == "A, B, c"
    assert value_text({"presentation": "2h"}) == "2h" and value_text(5) == "5" and value_text({}) is None


# ---------------------------------------------------------------- Zulip

ME_Z = {"user_id": 7, "full_name": "Me Myself", "email": "me@example.com"}
U_ME = {"id": 7, "full_name": "Me Myself", "email": "me@example.com"}
U_BOB = {"id": 9, "full_name": "Bob Builder", "email": "bob@example.com"}
U_EVE = {"id": 11, "full_name": "Eve", "email": "eve@example.com"}


def zmsg(id, h, sender, text, stream=None, topic="", dm=None):
    m = {"id": id, "timestamp": int(at(h)), "sender_id": sender["id"], "sender_full_name": sender["full_name"],
         "content": text}
    if stream:
        m.update(type="stream", stream_id=stream[0], display_recipient=stream[1], subject=topic)
    else:
        m.update(type="private", display_recipient=dm, subject="")
    return m


DEV = (5, "dev team")
MINE = [
    zmsg(101, 1, U_ME, "deploying **now**", stream=DEV, topic="release 1.2"),
    zmsg(102, 2, U_ME, "hi Bob", dm=[U_ME, U_BOB]),
    zmsg(103, 2.5, U_ME, "personal", dm=[U_ME, U_EVE]),  # not a project person: skipped
]
THREAD = [
    zmsg(100, 0.5, U_BOB, "@everyone release today", stream=DEV, topic="release 1.2"),
    MINE[0],
    zmsg(104, 26, U_BOB, "next day", stream=DEV, topic="release 1.2"),  # outside the working day
]


def narrow_of(p):
    return {x["operator"]: x["operand"] for x in p["narrow"]}  # zulip.Client JSON-encodes it


def test_zulip_my_messages_and_conversations(http):
    from mwd.collectors import zulip

    def messages(p):
        assert p["apply_markdown"] is False
        n = narrow_of(p)
        assert p["anchor"] == "date" and p["anchor_date"].endswith("Z")
        if "sender" in n:
            assert n["sender"] == 7  # my user id: "me" is not a documented operand
            return {"messages": MINE, "found_newest": True}
        if "stream" in n:
            assert n == {"stream": 5, "topic": "release 1.2"}
            return {"messages": THREAD, "found_newest": True}
        assert n == {"dm": [9]}
        return {"messages": [MINE[1], zmsg(105, 2.2, U_BOB, "hey", dm=[U_ME, U_BOB])], "found_newest": True}

    http.routes = {"/users/me": lambda p: ME_Z, "/messages": messages}
    src = {"url": "https://chat.example.com", "include_incoming": True,
           "include_groups": ["dev team"], "include_people": ["bob"], "broadcast_patterns": ["everyone"]}
    res = zulip.collect(DAY, src, {})
    assert res.status == "ok", res.warnings
    got = [(e.kind, e.meta["chat_id"], e.title) for e in res.events]
    assert got == [
        ("msg_received", 5, "#dev team: @everyone release today"),
        ("msg_sent", 5, "#dev team: deploying **now**"),
        ("msg_sent", "dm:9", "Bob Builder: hi Bob"),
        ("msg_received", "dm:9", "Bob Builder: hey"),
    ]
    bcast = res.events[0]
    assert bcast.meta["broadcast"] == "replied" and bcast.meta["topic"] == "release 1.2"  # I replied in that chat
    assert res.events[1].url == "https://chat.example.com/#narrow/channel/5-dev.20team/topic/release.201.2E2/near/101"
    assert res.events[2].url == "https://chat.example.com/#narrow/dm/9/near/102" and res.events[2].actor == "me"
    assert res.raw["skipped"] == 1 and "Eve" not in str(res.raw)
    assert http.calls[0][0] == "/users/me"


def test_zulip_old_server_pages_back_from_newest(http):
    from mwd.collectors import zulip

    older = [zmsg(90, -3, U_ME, "yesterday", stream=DEV, topic="t")]  # before the working day: stop here
    day_msgs = [zmsg(120, 1, U_ME, "a", stream=DEV, topic="t"), zmsg(121, 2, U_ME, "b", stream=DEV, topic="t")]

    def messages(p):
        if p["anchor"] == "date":
            raise Fail("Invalid anchor")
        if p["anchor"] == "newest":
            assert p["num_after"] == 0
            return {"messages": [zmsg(130, 27, U_ME, "tomorrow", stream=DEV, topic="t")], "found_oldest": False}
        assert p["anchor"] == 130 and p["include_anchor"] is False
        return {"messages": older + day_msgs + day_msgs[1:], "found_oldest": False}  # a repeated message

    http.routes = {"/users/me": lambda p: ME_Z, "/messages": messages}
    res = zulip.collect(DAY, {}, {})
    assert [e.body for e in res.events] == ["a", "b"] and res.status == "ok"
    assert res.events[0].kind == "msg_sent" and res.events[0].meta["chat"] == "#dev team"


def test_config_and_doctor(tmp_path, monkeypatch):
    """personal.yaml -> config (no tokens in .env: the CLI / the zuliprc hold them) -> mwd doctor."""
    from mwd import config, sources
    from mwd.checks import FAIL, OK, source_checks
    from mwd.collectors import youtrack

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "USER_CONFIG", tmp_path / "none.toml")
    monkeypatch.setattr(config, "load_dotenv", lambda p: None)
    for v in ("ZULIP_EMAIL", "ZULIP_API_KEY", "ZULIP_SITE", "ZULIP_CONFIG"):
        monkeypatch.delenv(v, raising=False)
    (tmp_path / "personal.yaml").write_text(
        "me: {name: Me, email: m@x, github: me}\nsources: {zulip: true, youtrack: true}\n"
        f"zulip: {{zuliprc: '{tmp_path}/none.zuliprc', include_groups: [dev]}}\n"
        "youtrack: {url: 'https://yt.example.com', server: work, projects: [PRJ], status_field: Stage}\n")
    cfg = config.load_config(personal=str(tmp_path / "personal.yaml"))
    assert cfg["_personal_warnings"] == []
    z, yt = cfg["sources"]["zulip"], cfg["sources"]["youtrack"]
    assert z["include_groups"] == ["dev"] and z["batch"] == 1000 and z["zuliprc"].endswith("none.zuliprc")
    assert yt["server"] == "work" and yt["status_field"] == "Stage"
    assert sources.configured_projects(cfg)[-2:] == ["PRJ", "yt:PRJ"]
    assert any(r.get("site") == "youtrack" for r in cfg["sources"]["browser"]["rules"])

    monkeypatch.setattr(youtrack, "_run", lambda argv, t: (0, json.dumps(ME_YT), ""))
    by = {c.key: c for c in source_checks(DAY, cfg, ["zulip", "youtrack"], "none")}
    assert by["youtrack"].status == OK and "signed in: Me Myself" in by["youtrack"].detail
    assert by["zulip"].status == FAIL and "ConfigNotFoundError" in by["zulip"].detail
    assert "Download zuliprc" in by["zulip"].fix


def test_youtrack_others_query_failure_keeps_my_events(http):
    from mwd.collectors import youtrack

    def page(p):
        if p.get("issueQuery"):
            raise Fail("bad query")
        return {"activities": [act("a1", 1, ME_YT, "CommentsCategory", comment("PRJ-1", "4-1", "ok"),
                                   added=[comment("PRJ-1", "4-1", "ok")])]}

    http.routes = {"/users/me": lambda p: ME_YT, "/activitiesPage": page,
                   "/issues/PRJ-1": lambda p: {"idReadable": "PRJ-1", "summary": "Bug"}}
    res = youtrack.collect(DAY, {"url": "https://yt.example.com", "candidate_query": "bad:"}, {})
    assert res.status == "partial" and [e.kind for e in res.events] == ["issue_comment"]
    assert any("bad query" in w for w in res.warnings)


def test_zulip_conversation_failure_keeps_my_messages(http):
    from mwd.collectors import zulip

    def messages(p):
        if "sender" in narrow_of(p):
            return {"messages": MINE[:2], "found_newest": True}
        raise Fail("Invalid narrow operator")

    http.routes = {"/users/me": lambda p: ME_Z, "/messages": messages}
    res = zulip.collect(DAY, {"url": "https://chat.example.com", "include_incoming": True}, {})
    assert res.status == "partial" and [e.meta["chat_id"] for e in res.events] == [5, "dm:9"]


def test_resolved_ticket_is_closed_whatever_its_state_name(tmp_path):
    """YouTrack reports `resolved`: a custom or localized State ("Готово") still closes the ticket."""
    from mwd.models import Event
    from mwd.period import build_period, week_of
    from mwd.store import Store

    def ev(id, key, status, resolved):
        return Event(id=id, source="youtrack", kind="issue_change", ts=f"{DAY.iso}T11:00:00+02:00",
                     title=f"{key} x", tags=[key], meta={"issue": key, "status": status, "resolved": resolved})

    s = Store(tmp_path / "h.db")
    s.save_day(DAY, [ev("y1", "PRJ-1", "Готово", True), ev("y2", "PRJ-2", "In Progress", False)],
               {"active_minutes": 10}, None, {"youtrack": "ok"}, set())
    p = build_period(s, week_of(DAY.date), {"identity": {"github_login": "me", "name": "Me", "email": "m@x"}},
                     today=date(2026, 11, 12))
    assert [x["key"] for x in p["tails"]["tickets_open"]] == ["yt:PRJ-2"]


def test_youtrack_cap_keeps_my_issues_and_failed_details_mark_partial(http):
    from mwd.collectors import youtrack

    http.routes = {
        "/users/me": lambda p: ME_YT,
        "/activitiesPage": lambda p: {"activities": [
            act("b1", 1, BOB, "CustomFieldCategory", issue("AAA-1"), field={"name": "Priority"}, added=[{"name": "Major"}]),
        ] if p.get("issueQuery") else [
            act("a1", 2, ME_YT, "CommentsCategory", comment("ZZZ-9", "4-1", "ok"), added=[comment("ZZZ-9", "4-1", "ok")]),
        ]},
    }  # no /issues/ZZZ-9 route: the details call fails

    def failing(path, params, argv=None, real=http.answer):
        if path.startswith("/issues/"):
            raise Fail("not_found")
        return real(path, params, argv)

    http.answer = failing
    res = youtrack.collect(DAY, {"url": "https://yt.example.com", "candidate_query": "x", "max_issues": 1}, {})
    assert res.raw["issues"] == ["ZZZ-9"]  # mine first, though AAA-1 sorts before it
    assert res.status == "partial" and [e.kind for e in res.events] == ["issue_comment"]
    assert res.events[0].meta["status"] is None
