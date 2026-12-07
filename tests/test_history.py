import json
from datetime import date

from mwd.entities import clean_title, extract_day, meeting_key
from mwd.models import Event
from mwd.period import build_period, range_of, usual_hours, week_of
from mwd.store import Store, import_all
from mwd.timeutil import Day

CFG = {"identity": {"github_login": "jdoe", "name": "John Doe", "email": "j@example.com", "usual_hours": "10:00–01:00"}}


def ev(id, source, kind, ts, title="", **meta):
    return Event(id=id, source=source, kind=kind, ts=ts, title=title, meta=meta,
                 url=meta.pop("url", None) if "url" in meta else None)


def day_events(d: str, pr_action: str = "commented") -> list[Event]:
    return [
        ev(f"s-{d}", "claude_code", "ai_session", f"{d}T10:00:00+02:00", "[widgets] OIDC refactor",
           session_id="sess-1", project="widgets", branch="feat/ABC-12-oidc",
           agent_writes=[[f"{d}T10:05:00+02:00", "github", "gh pr comment 42 -R acme/widgets --body x"]]),
        ev(f"c-{d}", "github", "comment", f"{d}T10:05:10+02:00", "commented on PR #42", repo="acme/widgets",
           number=42, pr_title="feat: OIDC via toolkit", action=pr_action, agent_session=f"s-{d}",
           via_agent="claude_code: [widgets] OIDC refactor"),
        ev(f"a-{d}", "github", "pr_activity", f"{d}T09:00:00+02:00", "PR #42", repo="acme/widgets", number=42,
           state="open", author="jdoe", context_only=True),
        ev(f"r-{d}", "github", "pr_review", f"{d}T11:00:00+02:00", "approved PR #7", repo="acme/widgets", number=7,
           pr_title="fix: other", action="approved"),
        ev(f"o-{d}", "github", "pr_activity", f"{d}T11:00:00+02:00", "PR #7", repo="acme/widgets", number=7,
           state="open", author="someone", context_only=True),
        ev(f"t-{d}", "m365", "teams_message", f"{d}T12:00:00+02:00",
           "see https://github.com/acme/widgets/pull/42 and ABC-12, ADR-0009", chatId="19:abc@thread.v2"),
        ev(f"j-{d}", "jira", "jira_change", f"{d}T13:00:00+02:00", "ABC-12 OIDC epic — status: Open → In Progress",
           issue="ABC-12", status="In Progress"),
        ev(f"m-{d}", "m365", "meeting", f"{d}T14:00:00+02:00", "RE: Team sync", attendance="attended", call_minutes=30),
    ]


def test_clean_title_and_meeting_key():
    assert clean_title("opened Jira: [ABC-1] Scanner - Example JIRA", "ABC-1") == "Scanner"
    assert clean_title("открыл Jira: [ABC-1] Scanner", "ABC-1") == "Scanner"  # old Russian label in old history DBs
    assert clean_title("ABC-1 Summary — Fix Version: ∅ → 1.0", "ABC-1") == "Summary"
    assert clean_title("closed issue #5 Broken build") == "Broken build"
    assert clean_title("opened GitHub: ci: jobs by someone · Pull Request #9 · acme/widgets") == "ci: jobs"
    assert meeting_key("RE: Team  Sync") == meeting_key("team sync")


def test_extract_entities_exact_keys_only():
    links = extract_day(day_events("2026-11-02"), {"ABC"})
    by_event: dict[str, set[str]] = {}
    for lk in links:
        by_event.setdefault(lk.event_id, set()).add(lk.key)
    assert by_event["t-2026-11-02"] == {"teams:19:abc@thread.v2", "gh:acme/widgets#42", "jira:ABC-12"}  # no ADR-0009
    assert "session:sess-1" in by_event["c-2026-11-02"]  # write posted from the session
    assert {"session:sess-1", "repo:widgets", "gh:acme/widgets#42", "jira:ABC-12"} <= by_event["s-2026-11-02"]
    # old caches without agent_session: matched by the via_agent label
    old = day_events("2026-11-03")
    old[1].meta.pop("agent_session")
    assert any(lk.key == "session:sess-1" and lk.role == "agent_session" for lk in extract_day(old, {"ABC"})
               if lk.event_id == "c-2026-11-03")


def test_save_day_idempotent_and_links(tmp_path):
    s = Store(tmp_path / "h.db")
    d = Day.of(date(2026, 11, 2), day_start="05:00")
    for _ in range(2):
        s.save_day(d, day_events("2026-11-02"), {"active_minutes": 100}, None, {"github": "ok"}, {"ABC"})
    assert s.info()["events"] == 8 and s.info()["days"] == 1
    e = s.entity("gh:acme/widgets#42")
    assert e["title"] == "feat: OIDC via toolkit" and e["first_date"] == "2026-11-02"
    assert s.entity("jira:ABC-12")["title"] == "OIDC epic"
    pairs = {(r["a"], r["b"]) for r in s.links_in("2026-11-01", "2026-11-30")}
    assert ("gh:acme/widgets#42", "session:sess-1") in pairs


def test_import_all_and_period(tmp_path):
    data = tmp_path / "data"
    stats = {"2026-11-02": 300, "2026-11-04": 500}  # 03.11 missing on purpose
    for d, active in stats.items():
        (data / d / "sources").mkdir(parents=True)
        (data / d / "events.json").write_text(json.dumps([e.to_dict() for e in day_events(d)]))
        (data / d / "stats.json").write_text(json.dumps({"active_minutes": active, "pr_actions": 2,
                                                         "first_activity": f"{d}T10:00:00+02:00",
                                                         "last_activity": f"{d}T23:30:00+02:00"}))
        (data / d / "sources" / "github.json").write_text(json.dumps({"status": "ok"}))
    # previous week: one day
    prev = "2026-10-28"
    (data / prev).mkdir(parents=True)
    (data / prev / "events.json").write_text("[]")
    (data / prev / "stats.json").write_text(json.dumps({"active_minutes": 200}))

    s = Store(tmp_path / "h.db")
    rows = import_all(s, data, "05:00")
    assert [r[0] for r in rows] == ["2026-10-28", "2026-11-02", "2026-11-04"]

    p = build_period(s, week_of(date(2026, 11, 4)), CFG, today=date(2026, 11, 12))
    assert p["days_with_data"] == 2 and p["worked_days"] == 2
    day3 = next(d for d in p["days"] if d["date"] == "2026-11-03")
    assert not day3["has_data"] and day3["values"] == {}  # missing is not zero
    t = p["totals"]["active_minutes"]
    assert t["sum"] == 800 and t["avg"] == 400 and t["prev_avg"] == 200 and t["delta_pct"] == 100
    assert p["pr_split"] == {"own": 2, "others": 2}  # comment on my #42, review of someone's #7
    pr42 = next(x for x in p["work_items"] if x["key"] == "gh:acme/widgets#42")
    assert pr42["my_item"] is True and pr42["days_active"] == 2 and pr42["agent"] == 2
    assert [x["key"] for x in p["tails"]["my_open_prs"]] == ["gh:acme/widgets#42"]
    assert [x["key"] for x in p["tails"]["jira_open"]] == ["jira:ABC-12"]
    assert p["meetings"][0]["n"] == 2 and p["meetings"][0]["minutes"] == 60
    assert p["days"][0]["window"] == [10.0, 23.5]


def test_period_helpers():
    assert usual_hours("09:30–01:30") == [9.5, 25.5]
    assert usual_hours("") is None
    w = week_of(date(2026, 11, 4))
    assert (w.start, w.end, w.id) == (date(2026, 11, 2), date(2026, 11, 8), "week-2026-W45")
    assert w.previous().start == date(2026, 10, 26)
    r = range_of(date(2026, 11, 2), date(2026, 11, 4))
    assert (r.previous().start, r.previous().end) == (date(2026, 10, 30), date(2026, 11, 1))


def _write_day(data, d, events, stats=None):
    (data / d / "sources").mkdir(parents=True)
    (data / d / "events.json").write_text(json.dumps([e.to_dict() for e in events]))
    (data / d / "stats.json").write_text(json.dumps(stats or {"active_minutes": 10}))


def test_stale_days_and_broken_day_does_not_block(tmp_path):
    data = tmp_path / "data"
    _write_day(data, "2026-11-02", day_events("2026-11-02"))
    s = Store(tmp_path / "h.db")
    assert s.stale_days(data) == {"2026-11-02"}
    import_all(s, data, "05:00")
    assert s.stale_days(data) == set()
    _write_day(data, "2026-11-03", day_events("2026-11-03"))  # collected later: must be picked up
    (data / "2026-11-04").mkdir()
    (data / "2026-11-04" / "events.json").write_text('[{"id": "x", "unknown_field": 1}]')  # broken cache
    rows = dict((d, links) for d, _n, links in import_all(s, data, "05:00", only=s.stale_days(data)))
    assert isinstance(rows["2026-11-03"], int) and isinstance(rows["2026-11-04"], str)
    assert s.info()["days"] == 2


def test_reopen_is_not_authorship_and_opened_is_sticky(tmp_path):
    from mwd.period import entity_facts

    d = "2026-11-02"
    evs = [
        ev("o1", "bitbucket", "bb_pr_opened", f"{d}T10:00:00+02:00", "PR", repo="P/r", pr=1, action="REOPENED",
           author="Someone Else"),
        ev("o2", "bitbucket", "bb_pr_opened", f"{d}T10:00:00+02:00", "PR", repo="P/r", pr=2, action="OPENED",
           author="Джон Доу"),
        ev("o3", "bitbucket", "bb_pr_comment", f"{d}T11:00:00+02:00", "PR", repo="P/r", pr=2, action="COMMENTED",
           author="Джон Доу"),
    ]
    s = Store(tmp_path / "h.db")
    s.save_day(Day.of(date(2026, 11, 2)), evs, {}, None, {}, set())
    facts = entity_facts(s.entity_events(["bb:p/r#1", "bb:p/r#2"]), "jdoe", "John Doe")
    assert facts["bb:p/r#1"]["mine"] is False  # I re-opened someone else's PR
    assert facts["bb:p/r#2"]["mine"] is True  # I opened it; a differently spelled author name doesn't flip it
