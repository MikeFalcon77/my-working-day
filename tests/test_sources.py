"""The provider registry: a new source (here a fake issue-key tracker and a fake messenger)
shows up in stats, entities, linking, the prompt, checks and personal.yaml without core edits."""

from datetime import date, datetime

import pytest

from mwd import sources
from mwd.models import Event, SourceResult
from mwd.sources.classes import BROWSER, KINDS
from mwd.sources.provider import EntityType, Provider
from mwd.timeutil import Day

D = "2026-11-02"


def ev(id, source, kind, hm, title="", **meta):
    return Event(id=id, source=source, kind=kind, ts=f"{D}T{hm}:00+02:00", title=title, meta=meta)


@pytest.fixture
def fake_providers():
    collect = lambda day, src, cfg: SourceResult("faketracker")  # noqa: E731
    yt = Provider(
        name="faketracker", label="FakeTracker", collect=collect, order=25,
        kinds=["issue_created", "issue_change", "issue_comment", "issue_activity"], agent_kinds={"issue_change"},
        personal_keys={"faketracker.projects": ("sources", "faketracker", "projects")},
        service=True, defaults={"access": "api", "url": "", "projects": []},
        issue_keys=True, projects=lambda cfg: cfg["sources"].get("faketracker", {}).get("projects", []),
        entity_types={"ft_issue": EntityType("ft", "ticket", "FakeTracker", "FT")},
        agent_mcp="faketracker", agent_mcp_writes=r"faketracker_update_issue",
    )  # no entity hooks: subject, views and ABC-12 mentions come from the tracker class defaults
    fakechat = Provider(
        name="fakechat", label="FakeChat", collect=collect, order=95,
        kinds=["msg_sent", "msg_received"],
        entity_types={"fakechat_stream": EntityType("fakechat", "chat", "FakeChat stream", "FakeChat")},
    )  # the chat entity comes from meta.chat_id / chat (messenger class default)
    sources.register(yt)
    sources.register(fakechat)
    yield
    sources.unregister("faketracker")
    sources.unregister("fakechat")


def test_new_providers_flow_through_the_core(fake_providers):
    from mwd.entities import extract_day
    from mwd.linking import link_agent_writes
    from mwd.personal import mapping
    from mwd.stats import compute_stats, is_my_action, known_projects, workstream_key
    from mwd.summarize import prompt_vars

    evs = [
        ev("s1", "claude_code", "ai_session", "09:00", "[x] triage", session_id="sess-1",
           agent_writes=[[f"{D}T10:00:00+02:00", "faketracker", "faketracker_update_issue"]]),
        ev("y1", "faketracker", "issue_change", "10:01", "PRJ-7 state: Open → Fixed", issue="PRJ-7", status="Fixed"),
        ev("y2", "faketracker", "issue_activity", "10:30", "PRJ-8 others", issue="PRJ-8"),
        ev("b1", "browser", "issue_view", "10:40", "PRJ-7 bug", page="PRJ-7", site="faketracker", dwell_min=3),
        ev("z1", "fakechat", "msg_sent", "11:00", "see PRJ-7, ADR-0001", chat_id="dev", chat="dev"),
        ev("z2", "fakechat", "msg_received", "11:01", "thanks", chat_id="dev", chat="dev"),
    ]
    o = sources.order()
    assert o.index("youtrack") < o.index("faketracker") < o.index("confluence")  # order=25
    assert [is_my_action(e) for e in evs[1:]] == [True, False, True, True, False]
    evs[3].tags = ["PRJ-7"]  # the browser tags issue views with their key
    assert known_projects(evs) == {"PRJ", "ft:PRJ"}  # from the tracker's own events and views of it
    assert workstream_key(evs[4], {"PRJ"}) == "PRJ-7"

    assert link_agent_writes(evs) == 1 and evs[1].meta["agent_session"] == "s1"

    day = Day.of(date(2026, 11, 2), day_start="05:00")
    st = compute_stats(day, evs, now=datetime.fromisoformat(f"{D}T18:00:00+02:00"))
    assert st["messages_sent"] == 1 and st["issues_touched"] == 1 and st["issues_viewed"] == 1 and st["browser_minutes"] == 3

    keys = {(lk.event_id, lk.key, lk.role) for lk in extract_day(evs, {"PRJ"})}
    assert {("y1", "ft:PRJ-7", "subject"), ("b1", "ft:PRJ-7", "subject"), ("z1", "fakechat:dev", "subject"),
            ("z1", "ft:PRJ-7", "mention"), ("y1", "session:sess-1", "agent_session")} <= keys
    assert not any(k == "ft:ADR-0001" for _, k, _ in keys)  # only real projects
    assert not any(k == "jira:PRJ-7" for _, k, _ in keys)  # PRJ is the fake tracker's, not Jira's
    both = {lk.key for lk in extract_day([evs[4]], {"PRJ", "ABC", "jira:ABC"})}
    assert {"ft:PRJ-7", "jira:PRJ-7"} <= both  # a project no tracker claims counts for each

    pv = prompt_vars()
    assert "FakeTracker" in pv["tracker_list"] and "FakeChat" in pv["source_list"] and "FakeChat" not in pv["tracker_list"]
    pv = prompt_vars({"jira", "telegram"})  # only the day's sources are named
    assert pv["tracker_list"] == "Jira" and "FakeChat" not in pv["source_list"] and "Telegram" in pv["source_list"]
    assert mapping()["faketracker.projects"] == ("sources", "faketracker", "projects")


def test_session_writes_are_routed_to_the_provider(fake_providers):
    from mwd.collectors.sessions_common import SessionAcc

    acc = SessionAcc("claude_code", "s")
    ts = datetime.fromisoformat(f"{D}T10:00:00+02:00")
    acc.note_tool(ts, "mcp__ft__faketracker_update_issue")
    acc.note_tool(ts, "mcp__atlassian__jira_add_comment")
    acc.note_tool(ts, "mcp__bitbucket__approve_pull_request")
    acc.note_tool(ts, "mcp__x__search")  # a read
    acc.note_command(ts, "gh pr comment 5 --body hi")
    assert [(t, w) for _, t, w in acc.agent_writes] == [
        ("faketracker", "faketracker_update_issue"), ("jira", "jira_add_comment"),
        ("bitbucket", "approve_pull_request"), ("github", "gh pr comment 5 --body hi")]


def test_period_sees_new_ticket_and_chat_types(fake_providers, tmp_path):
    from mwd.period import build_period, week_of
    from mwd.store import Store

    evs = [ev("y1", "faketracker", "issue_change", "10:01", "PRJ-7 state: Open → In Progress", issue="PRJ-7",
              status="In Progress"),
           ev("z1", "fakechat", "msg_sent", "11:00", "hi", chat_id="dev", chat="dev")]
    s = Store(tmp_path / "h.db")
    day = Day.of(date(2026, 11, 2), day_start="05:00")
    s.save_day(day, evs, {"active_minutes": 10}, None, {"faketracker": "ok"}, set())
    assert s.projects() == {"PRJ", "ft:PRJ"}
    cfg = {"identity": {"github_login": "me", "name": "Me", "email": "m@x"}}
    p = build_period(s, week_of(date(2026, 11, 2)), cfg, today=date(2026, 11, 3))
    assert [x["key"] for x in p["tails"]["tickets_open"]] == ["ft:PRJ-7"]
    assert [x["key"] for x in p["chats"]] == ["fakechat:dev"]


def test_new_provider_config_and_doctor(fake_providers, tmp_path, monkeypatch):
    """No [sources.faketracker] block in default_config.toml: Provider.defaults make it a known, configurable source."""
    from mwd import config
    from mwd.checks import FAIL, OFF, OK, source_checks

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "USER_CONFIG", tmp_path / "none.toml")
    monkeypatch.setattr(config, "load_dotenv", lambda p: None)
    (tmp_path / "personal.yaml").write_text(
        "me: {name: Me, email: m@x, github: me}\nsources: {faketracker: true, fakechat: true}\n"
        "faketracker: {projects: [PRJ], access: api}\n")
    cfg = config.load_config(personal=str(tmp_path / "personal.yaml"))
    assert cfg["_personal_warnings"] == []
    yt = cfg["sources"]["faketracker"]
    assert yt["enabled"] and yt["projects"] == ["PRJ"] and yt["transport"] == "api"
    assert sources.configured_projects(cfg)[-2:] == ["PRJ", "ft:PRJ"]

    day = Day.of(date(2026, 11, 2))
    by = {c.key: c for c in source_checks(day, cfg, ["faketracker", "fakechat", "discord"], "none")}
    assert by["faketracker"].status == FAIL and "faketracker.url" in by["faketracker"].fix  # generic REST service check
    assert by["fakechat"].status == OK  # on, no check of its own
    assert by["discord"].status == OFF
    cfg["sources"]["fakechat"]["enabled"] = False
    assert {c.key: c for c in source_checks(day, cfg, ["fakechat"], "none")}["fakechat"].status == OFF


def test_providers_emit_only_canonical_kinds():
    """Kinds belong to classes, not products: a provider can only list kinds from classes.KINDS."""
    from mwd.config import load_config

    for p in sources.providers().values():
        assert set(p.kinds) <= set(KINDS), p.name
        assert p.agent_kinds <= set(p.kinds), p.name
        assert p.default_kind is None or KINDS[p.default_kind].cls in sources.classes_of(p)
    cfg = load_config()
    for n in ("jira", "confluence", "bitbucket"):
        cfg["sources"][n]["url"] = "https://x.example"
    rules = [(p, r) for p in sources.providers().values() if p.browser_rules for r in p.browser_rules(cfg)]
    assert len(rules) >= 3
    for p, rule in rules:
        k = KINDS[rule["kind"]]
        assert k.cls == BROWSER and (k.target_cls is None or rule.get("site") == p.name), rule


def test_repo_issue_view_workstream_and_period_types(tmp_path):
    """A GitHub issue page groups with its repo; the period page offers only the entity types it has."""
    import json
    import re

    from mwd.report.render import render_period
    from mwd.stats import workstream_key

    view = ev("b1", "browser", "issue_view", "10:00", "opened GitHub: bug", page="acme/widgets#9", site="github")
    jira_view = ev("b2", "browser", "issue_view", "10:05", "opened Jira", page="ABC-1", site="jira")
    jira_view.tags = ["ABC-1"]
    assert workstream_key(view) == "widgets" and workstream_key(jira_view, {"ABC"}) == "ABC-1"

    p = {"label": "Week", "days": [], "days_with_data": 0, "worked_days": 0, "meetings": [], "repos": [],
         "work_items": [{"type": "gh_pr"}], "chats": [{"type": "tg_chat"}],
         "tails": {"my_open_prs": [], "tickets_open": [{"type": "jira"}]}}
    out = render_period(p, None, tmp_path / "p.html")
    data = json.loads(re.search(r'<script[^>]*application/json[^>]*>(.*?)</script>', out.read_text(), re.S)
                      .group(1).replace("<\\/", "</"))
    assert data["types_present"] == ["gh_pr", "jira", "tg_chat"] and "youtrack" in data["entity_types"]


def test_mentions_in_tracker_text_do_not_make_projects(tmp_path):
    """"blocked by PRJ-7" in a Jira comment neither makes PRJ a Jira project nor sticks in history."""
    from mwd.collectors.tracker_common import Comment, issue_events
    from mwd.stats import known_projects
    from mwd.store import Store

    day = Day.of(date(2026, 11, 2), day_start="05:00")
    ts = datetime.fromisoformat(f"{D}T10:00:00+02:00")
    evs = issue_events("jira", day, "ABC-1", "Login", None, "Open", [],
                       [Comment(ts, True, "c1", "me", "blocked by PRJ-7, see ADR-0011"),
                        Comment(ts, True, "c2", "me", "second")])
    assert known_projects(evs) == {"ABC", "jira:ABC"}
    evs[0].meta["via_agent"] = "claude_code: x"  # each event has its own meta
    assert "via_agent" not in evs[1].meta
    s = Store(tmp_path / "h.db")
    s.save_day(day, evs, {"active_minutes": 1}, None, {"jira": "ok"}, {"PRJ"})  # PRJ: a bare configured key
    assert s.projects() == {"ABC", "jira:ABC"}


def test_github_pr_comment_counts_and_keeps_its_title():
    from mwd.collectors.github import event_to_events, fill_pr_titles
    from mwd.models import SourceResult
    from mwd.stats import compute_stats

    raw = {"id": "1", "type": "IssueCommentEvent", "created_at": f"{D}T08:00:00Z", "repo": {"name": "o/r"},
           "payload": {"action": "created", "issue": {"number": 5, "title": "Fix login", "pull_request": {}},
                       "comment": {"body": "LGTM", "html_url": "https://github.com/o/r/pull/5#c"}}}
    res = SourceResult("github")
    res.events = event_to_events(raw, res)
    fill_pr_titles(res, {})  # no `gh api` call: the title is known (an empty cache would raise here otherwise)
    e = res.events[0]
    assert e.kind == "pr_comment" and e.title == "commented on PR #5 Fix login" and e.meta["pr_title"] == "Fix login"
    st = compute_stats(Day.of(date(2026, 11, 2), day_start="05:00"), res.events,
                       now=datetime.fromisoformat(f"{D}T18:00:00+02:00"))
    assert st["pr_actions"] == 1 and st["prs"] == 1


def test_declined_bitbucket_pr_is_closed_in_the_period(tmp_path):
    from mwd.collectors.bitbucket import ACTION_KIND
    from mwd.period import build_period, week_of
    from mwd.store import Store

    kind = ACTION_KIND["DECLINED"][0]
    assert kind == "pr_closed" and ACTION_KIND["REOPENED"][0] == "pr_opened"
    evs = [ev("b1", "bitbucket", "pr_opened", "10:00", "opened PR #8", repo="P/r", pr=8, action="OPENED", author="me"),
           ev("b2", "bitbucket", kind, "11:00", "declined PR #8", repo="P/r", pr=8, action="DECLINED", author="me")]
    s = Store(tmp_path / "h.db")
    day = Day.of(date(2026, 11, 2), day_start="05:00")
    s.save_day(day, evs, {"active_minutes": 10}, None, {"bitbucket": "ok"}, set())
    p = build_period(s, week_of(date(2026, 11, 2)), {"identity": {"github_login": "me", "name": "Me", "email": "m@x"}},
                     today=date(2026, 11, 3))
    assert [(x["key"], x["status"]) for x in p["work_items"]] == [("bb:p/r#8", "closed")]
    assert p["tails"]["my_open_prs"] == []
