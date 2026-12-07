import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from mwd.collectors import claude_code, codex
from mwd.collectors.mcp_source import item_to_event, iter_items, next_page_args
from mwd.mcp_gateway import ToolCall, match_stream
from mwd.models import Event
from mwd.summarize import validate_evidence
from mwd.timeutil import Day, parse_ts

TZ = timezone(timedelta(hours=2))
DAY = Day.of(date(2026, 11, 10), TZ)


def write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in rows))
    return path


def test_day_bounds_and_parse_ts():
    assert DAY.start.isoformat() == "2026-11-10T00:00:00+02:00"
    assert DAY.contains(parse_ts("2026-11-09T22:30:00Z"))  # 00:30 local
    assert not DAY.contains(parse_ts("2026-11-10T22:00:00Z"))  # next day 00:00 local
    assert parse_ts("2026-11-10T08:00:00.0000000").hour == 8  # Graph 7-digit fraction


def test_claude_code_session(tmp_path):
    base = {"cwd": "/Users/x/projects/demo", "gitBranch": "feat/ABC-12", "isSidechain": False}
    p = write_jsonl(tmp_path / "s1.jsonl", [
        {"type": "ai-title", "aiTitle": "Fix flaky test"},
        {**base, "type": "user", "timestamp": "2026-11-10T08:00:00Z",
         "message": {"content": [{"type": "text", "text": "<ide_opened_file>x</ide_opened_file>"},
                                 {"type": "text", "text": "fix the test"}]}},
        {**base, "type": "assistant", "timestamp": "2026-11-10T08:05:00Z",
         "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/a/b.rs"}},
                                 {"type": "text", "text": "Done"}]}},
        {**base, "type": "user", "timestamp": "2026-11-11T08:00:00Z",  # other day: ignored
         "message": {"content": "later"}},
        {**base, "type": "user", "isSidechain": True, "timestamp": "2026-11-10T08:01:00Z",
         "message": {"content": "subagent"}},
    ])
    ev = claude_code.parse_session(p, DAY).to_event("claude_code", 10)
    assert ev.title == "[demo] Fix flaky test"
    assert ev.meta["n_prompts"] == 1 and "fix the test" in ev.body and "ide_opened" not in ev.body
    assert ev.meta["files_changed"] == ["/a/b.rs"] and ev.meta["last_answer"] == "Done"
    assert "ABC-12" in ev.tags


def test_codex_session(tmp_path):
    p = write_jsonl(tmp_path / "rollout-2026-11-10T10-00-00-01a1ad9f-0bce-7be1-b0a1-d11f316ebbab.jsonl", [
        {"timestamp": "2026-11-10T10:00:00Z", "type": "session_meta", "payload": {"id": "sid", "cwd": "/p/app"}},
        {"timestamp": "2026-11-10T10:00:01Z", "type": "event_msg", "payload": {
            "type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "add tests"}]}}},
        {"timestamp": "2026-11-10T10:01:00Z", "type": "response_item", "payload": {
            "type": "custom_tool_call", "name": "apply_patch", "input": "*** Update File: src/x.py\n"}},
        {"timestamp": "2026-11-10T10:02:00Z", "type": "event_msg", "payload": {
            "type": "task_complete", "last_agent_message": "done"}},
    ])
    acc = codex.parse_session(p, DAY)
    ev = acc.to_event("codex", 10)
    assert acc.session_id == "sid" and ev.meta["files_changed"] == ["src/x.py"]
    assert ev.meta["last_answer"] == "done" and ev.meta["n_prompts"] == 1


def _stream(*blocks):
    return "\n".join(json.dumps({"type": t, "message": {"content": [b]}}) for t, b in blocks)


def test_match_stream_accepts_only_requested_args():
    full = lambda t: "mcp__srv__" + t  # noqa: E731
    calls = [ToolCall("search", {"q": "a", "limit": 25}), ToolCall("search", {"q": "b", "limit": 25})]
    out = _stream(
        ("assistant", {"type": "tool_use", "id": "1", "name": "mcp__srv__search", "input": {"q": "a", "limit": "25"}}),
        ("user", {"type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": '{"id": 1}'}]}),
        ("assistant", {"type": "tool_use", "id": "2", "name": "mcp__srv__search", "input": {"q": "B!", "limit": 25}}),
        ("user", {"type": "tool_result", "tool_use_id": "2", "content": [{"type": "text", "text": '{"id": 2}'}]}),
    )
    a, b = match_stream(out, calls, full)
    assert a.ok and a.payloads == [{"id": 1}]  # "25" vs 25 tolerated
    assert not b.ok and "different args" in b.error  # changed value rejected


def test_mcp_item_mapping_and_pagination():
    spec = {"id": "calendar", "kind": "meeting", "paginate": "offset",
            "map": {"id": ["id"], "title": ["subject"], "ts": ["start.dateTime"], "end": ["end.dateTime"]},
            "skip_if": {"isCancelled": True}, "meta": ["attendees"]}
    payloads = [
        {"id": "e1", "subject": "Daily", "start": {"dateTime": "2026-11-10T09:00:00.0000000", "timeZone": "UTC"},
         "end": {"dateTime": "2026-11-10T09:30:00.0000000", "timeZone": "UTC"}, "attendees": ["a"]},
        {"id": "e2", "subject": "Gone", "isCancelled": True, "start": {"dateTime": "2026-11-10T09:00:00", "timeZone": "UTC"}},
        {"nextOffset": 25},
    ]
    items = list(iter_items(spec, payloads))
    assert len(items) == 2
    evs = [e for e in (item_to_event("m365", spec, i, DAY) for i in items) if e]
    assert len(evs) == 1 and evs[0].ts.startswith("2026-11-10T11:00") and evs[0].meta["attendees"] == ["a"]
    assert next_page_args(spec, ToolCall("t", {"q": "*"}), payloads) == {"q": "*", "offset": 25}


def test_validate_evidence_drops_unknown_ids():
    s = {"done": [{"title": "x", "evidence": ["a", "zzz"]}]}
    dropped = validate_evidence(s, {"a"})
    assert s["done"][0]["evidence"] == ["a"] and dropped == ["zzz"]


def test_event_extracts_jira_keys():
    e = Event(id="1", source="m365", kind="teams_message", ts="2026-11-10T10:00:00+02:00",
              title="see ABC-518", body="and XYZ-1223")
    assert e.tags == ["ABC-518", "XYZ-1223"]


def test_resolve_persisted_reads_only_own_fetcher_dirs(tmp_path, monkeypatch):
    from mwd import mcp_gateway

    monkeypatch.setattr(mcp_gateway, "CLAUDE_PROJECTS", tmp_path)
    ours = tmp_path / "-private-var-T-mwd-fetch-abc" / "sess" / "tool-results"
    ours.mkdir(parents=True)
    (ours / "t.txt").write_text('{"result": {"values": [1]}}')
    stub = f"<persisted-output>\nOutput too large (120KB). Full output saved to: {ours / 't.txt'}\n\nPreview: …"
    assert mcp_gateway.parse_blocks(stub) == [{"result": {"values": [1]}}]
    other = tmp_path / "-Users-x-proj" / "s" / "tool-results"
    other.mkdir(parents=True)
    (other / "t.txt").write_text("{}")
    foreign = f"<persisted-output>\nFull output saved to: {other / 't.txt'}\n"
    assert mcp_gateway.resolve_persisted(foreign) == foreign  # untrusted location: left as-is


def test_jira_start_at_pagination():
    spec = {"id": "j", "paginate": "start_at", "items": "issues"}
    call = ToolCall("jira_search", {"jql": "x", "limit": 2})
    assert next_page_args(spec, call, [{"total": 5, "start_at": 0, "issues": [{}, {}]}]) == {"jql": "x", "limit": 2, "start_at": 2}
    assert next_page_args(spec, call, [{"total": 2, "start_at": 0, "issues": [{}, {}]}]) is None


def test_bitbucket_discovery_from_events():
    from mwd.collectors.bitbucket import discover

    evs = [Event(id="1", source="m365", kind="teams_message", ts="2026-11-10T10:00:00+02:00",
                 title="see https://git.example.com/projects/ABC/repos/widgets/pull-requests/344",
                 body="and https://git.example.com/users/john.doe/repos/tool/browse")]
    repos, prs, _ = discover(DAY, {"repos": ["acme/docs"], "web_host": "git.example.com"}, evs)
    assert repos[0] == "ACME/docs"
    assert "ABC/widgets" in repos and "~JOHN.DOE/tool" in repos
    assert prs == {("ABC/widgets", 344)}


def test_bulk_updates_become_context():
    from mwd.collectors.mcp_source import mark_bulk
    from mwd.models import SourceResult

    mk = lambda i, t: Event(id=str(i), source="jira", kind="jira_issue", ts=f"2026-11-10T{t}:00+02:00", title=f"X-{i}")  # noqa: E731
    res = SourceResult("jira", events=[mk(i, f"02:2{i % 5}") for i in range(8)] + [mk(99, "15:00")])
    mark_bulk(res, 5)
    assert sum(bool(e.meta.get("context_only")) for e in res.events) == 8
    assert not res.events[-1].meta.get("context_only")


def test_meeting_attendance_from_call_events():
    from datetime import datetime

    from mwd.collectors.m365_meetings import attendance_for, call_records, iso_duration_minutes, thread_from_join_url

    url = "https://teams.microsoft.com/l/meetup-join/19%3ameeting_OTM5N2U3%40thread.v2/0?context=%7b%7d"
    assert thread_from_join_url(url) == "19:meeting_OTM5N2U3@thread.v2"
    assert iso_duration_minutes("PT1H32M59S") == 93 and iso_duration_minutes("PT58S") == 1

    def user(i):
        return {"participant": {"user": {"id": i, "displayName": i}}}

    msgs = [
        {"createdDateTime": "2026-11-10T08:00:26Z", "eventDetail": {
            "@odata.type": "#microsoft.graph.callStartedEventMessageDetail", "callId": "c1"}},
        {"createdDateTime": "2026-11-10T09:33:24Z", "eventDetail": {
            "@odata.type": "#microsoft.graph.callEndedEventMessageDetail", "callId": "c1",
            "callDuration": "PT1H32M59S", "callParticipants": [user("me"), user("bob")]}},
        {"createdDateTime": "2026-11-09T08:00:00Z", "messageType": "message", "body": "hi"},
    ]
    recs = call_records(msgs)
    later = datetime.fromisoformat("2026-11-12T00:00:00+00:00")
    s, e = datetime.fromisoformat("2026-11-10T08:00:00+00:00"), datetime.fromisoformat("2026-11-10T08:30:00+00:00")
    got = attendance_for(s, e, recs, "me", later)
    assert got["attendance"] == "attended" and got["call_minutes"] == 93 and got["call_participants"] == 2
    assert attendance_for(s, e, recs, "alice", later)["attendance"] == "not_attended"
    other_day = datetime.fromisoformat("2026-11-11T08:00:00+00:00")
    assert attendance_for(other_day, other_day, recs, "me", later)["attendance"] == "unknown"


def test_persisted_block_list_expands_to_items(tmp_path, monkeypatch):
    from mwd import mcp_gateway

    monkeypatch.setattr(mcp_gateway, "CLAUDE_PROJECTS", tmp_path)
    d = tmp_path / "-T-mwd-fetch-x" / "s" / "tool-results"
    d.mkdir(parents=True)
    (d / "r.json").write_text(json.dumps([{"type": "text", "text": '{"id": 1}'}, {"type": "text", "text": '{"id": 2}'}]))
    for stub in (f"Error: result (76,919 characters) exceeds maximum allowed tokens. Output has been saved to {d / 'r.json'}.\n",
                 f"<persisted-output>\nOutput too large (75.1KB). Full output saved to: {d / 'r.json'}\n\nPreview: …"):
        assert mcp_gateway.parse_blocks(stub) == [{"id": 1}, {"id": 2}]


def test_teams_broadcasts_split_by_my_reply():
    from mwd.collectors.m365_teams import classify_broadcasts
    from mwd.models import SourceResult

    def ev(i, kind, ts, text, chat):
        return Event(id=i, source="m365", kind=kind, ts=f"2026-11-10T{ts}:00+02:00", title=text, meta={"chatId": chat})

    # Russian text below is real-world sample data for the Russian broadcast pattern ("colleagues", "everyone").
    res = SourceResult("m365", events=[
        ev("1", "teams_received", "10:00", "Коллеги, стенд упал", "A"),
        ev("2", "teams_message", "10:05", "looking", "A"),
        ev("3", "teams_received", "11:00", "Everyone please update deps", "B"),
        ev("4", "teams_received", "12:00", "can you review my PR?", "C"),
    ])
    classify_broadcasts(res, {"broadcast_patterns": ["everyone", "(^|\\W)(коллеги|всем)(\\W|$)"]})
    k = {e.id: (e.kind, e.meta.get("broadcast")) for e in res.events}
    assert k["1"] == ("teams_received", "replied")
    assert k["3"] == ("teams_broadcast", "ignored") and res.events[2].meta["context_only"]
    assert k["4"] == ("teams_received", None)


def test_unread_mail_is_context_only():
    spec = {"id": "mail_to_me", "kind": "email_received",
            "map": {"id": ["id"], "title": ["subject"], "ts": ["receivedDateTime"]},
            "reclassify": [{"field": "sender", "match": "^sa_", "kind": "email_notification", "context_only": True},
                           {"field": "isRead", "equals": False, "context_only": True, "meta": {"unread": True}}]}
    base = {"subject": "s", "receivedDateTime": "2026-11-10T10:00:00Z"}
    unread = item_to_event("m365", spec, {**base, "id": "1", "sender": "bob@x", "isRead": False}, DAY)
    read = item_to_event("m365", spec, {**base, "id": "2", "sender": "bob@x", "isRead": True}, DAY)
    bot = item_to_event("m365", spec, {**base, "id": "3", "sender": "sa_bb@x", "isRead": False}, DAY)
    assert unread.kind == "email_received" and unread.meta["unread"] and unread.meta["context_only"]
    assert read.kind == "email_received" and not read.meta.get("context_only")
    assert bot.kind == "email_notification" and "unread" not in bot.meta


def test_people_matching():
    from mwd.people import Person, match_person

    people = [Person("crab42", None), Person(None, "Ivan Petrov"), Person("user-ok", "Oleg Kovalenko"),
              Person("user-as", "Alexey Sidorov")]
    assert match_person(None, None, "Crab42", "IPetrov", people)[0].login == "crab42"  # username = login
    assert match_person(None, None, None, "IPetrov", people)[0].name == "Ivan Petrov"   # initial+surname
    assert match_person("Олег", "Коваленко", None, None, people)[0].login == "user-ok"         # translit + spelling
    assert match_person("Maksim", "Sidorov", None, None, people) is None                  # other first name
    assert match_person("Anna", "Smirnova", None, None, people) is None


def test_jira_only_my_changes_and_comments(monkeypatch):
    from mwd.collectors import jira
    from mwd.mcp_gateway import CallOutcome

    issue = {"key": "ABC-518", "summary": "Review", "status": {"name": "Open"}, "updated": "2026-11-10T12:56:00.000+0100",
             "changelogs": [
                 {"created": "2026-11-10 11:53:10+01:00", "author": {"email": "me@x"},
                  "items": [{"field": "duedate", "to_string": "2026-11-13"}]},
                 {"created": "2026-11-10 11:56:00+01:00", "author": {"email": "bob@x", "display_name": "Bob"},
                  "items": [{"field": "status", "from_string": "Open", "to_string": "Done"}]},
                 {"created": "2026-11-09 10:00:00+01:00", "author": {"email": "me@x"}, "items": [{"field": "labels"}]},
             ],
             "comments": [{"created": "2026-11-10T13:00:00.000+0100", "author": {"email": "me@x"}, "body": "ok"}]}

    class FakeGw:
        used, notes = "claude", []

        def __init__(self, *a):
            pass

        def call_many(self, calls, batch_size=None):
            if calls[0].tool == "jira_search":
                return [CallOutcome(calls[0], True, [{"total": 1, "start_at": 0, "issues": [{"key": "ABC-518"}]}])]
            assert all(c.args["update_history"] is False for c in calls)  # never pollute my view history
            return [CallOutcome(c, True, [issue]) for c in calls]

    monkeypatch.setattr(jira, "Gateway", FakeGw)
    cfg = {"identity": {"email": "me@x"}, "mcp_fetcher": {}, "_context_events": []}
    res = jira.collect(DAY, {"candidate_jql": "x", "url_template": "u/{key}"}, cfg)
    kinds = sorted(e.kind for e in res.events)
    assert kinds == ["jira_activity", "jira_change", "jira_comment"]
    change = next(e for e in res.events if e.kind == "jira_change")
    assert "duedate" in change.body and not change.meta["status_change"]
    assert next(e for e in res.events if e.kind == "jira_activity").meta["context_only"]


def test_browser_dwell_and_privacy(tmp_path):
    import sqlite3

    from mwd.collectors import browser

    prof = tmp_path / "Default"
    prof.mkdir()
    db = sqlite3.connect(prof / "History")
    db.executescript("CREATE TABLE urls(id INTEGER PRIMARY KEY, url TEXT, title TEXT);"
                     "CREATE TABLE visits(id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER);")
    t0 = browser.to_chrome(DAY.start + timedelta(hours=10))
    m = 60_000_000
    db.executemany("INSERT INTO urls VALUES (?,?,?)", [
        (1, "https://jira.example.com/browse/ABC-1", "[ABC-1] Thing"), (2, "https://youtube.com/watch?v=x", "private"),
        (3, "https://jira.example.com/login.jsp", "")])
    db.executemany("INSERT INTO visits(url, visit_time) VALUES (?,?)", [(1, t0), (3, t0 + m), (2, t0 + 3 * m), (1, t0 + 60 * m)])
    db.commit()
    db.close()
    rules = [{"like": "https://jira.example.com/%", "pattern": r"jira\.example\.com/browse/([A-Z]+-\d+)", "id": r"\1",
              "kind": "jira_view", "site": "jira"}]
    res = browser.collect(DAY, {"chrome_dir": str(tmp_path), "rules": rules, "max_dwell_min": 15,
                                "skip_pattern": "login"}, {})
    assert [e.meta["page"] for e in res.events] == ["ABC-1", "ABC-1"]
    assert res.events[0].meta["dwell_min"] == 1.0          # until the next navigation (login page)
    assert res.events[1].meta["dwell_min"] == 15.0         # capped
    assert all("youtube" not in (e.url or "") for e in res.events)


def _ev(i, kind, ts, end=None, source="x", **meta):
    return Event(id=i, source=source, kind=kind, ts=f"2026-11-10T{ts}:00+02:00",
                 end=f"2026-11-10T{end}:00+02:00" if end else None, title=i, meta=meta)


def test_meeting_minutes_no_double_count_and_no_future():
    from mwd.stats import compute_stats

    now = datetime.fromisoformat("2026-11-10T15:00:00+02:00")
    evs = [
        _ev("teams", "meeting", "10:00", "10:30", attendance="attended",
            call_start="2026-11-10T10:00:00+02:00", call_end="2026-11-10T11:40:00+02:00"),
        _ev("zoom", "meeting", "11:00", "11:30", attendance="unknown"),        # inside the attended call
        _ev("ongoing", "meeting", "14:30", "15:30", attendance="unknown"),     # only 30 min passed
        _ev("future", "meeting", "19:00", "19:15", attendance="unknown"),
    ]
    st = compute_stats(DAY, evs, now=now)
    assert st["meeting_minutes"] == 100
    assert st["meeting_minutes_unknown"] == 30          # zoom fully covered; ongoing clipped to now
    assert st["meetings_upcoming"] == 1
    assert st["last_activity"].startswith("2026-11-10T11:40")  # unknown/future meetings aren't my activity


def test_prs_counted_distinct_and_jira_noise_keys_ignored():
    from mwd.stats import compute_stats, workstream_key

    evs = [_ev(str(i), "pr_review_comment", "10:0%d" % i, repo="o/r", number=5900) for i in range(6)]
    evs += [_ev("m", "pr", "11:00", repo="o/r", number=5853), _ev("o", "pr_activity", "11:05", repo="o/r", number=1, context_only=True)]
    st = compute_stats(DAY, evs, now=datetime.fromisoformat("2026-11-11T00:00:00+02:00"))
    assert st["prs"] == 2 and st["pr_actions"] == 7
    e = Event(id="t", source="m365", kind="teams_message", ts="2026-11-10T10:00:00+02:00", title="see ADR-0007 and ABC-1")
    assert workstream_key(e, {"ABC"}) == "ABC-1"
    e2 = Event(id="t2", source="m365", kind="teams_message", ts="2026-11-10T10:00:00+02:00", title="ADR-0007", meta={"chatId": "19:abc"})
    assert workstream_key(e2, {"ABC"}) == "chat:19:abc"


def test_prompt_filters_and_own_runs():
    from mwd.collectors.sessions_common import clean_prompt, is_excluded

    assert clean_prompt("<task-notification><task-id>x</task-id></task-notification>") == ""
    assert clean_prompt("<command-name>/model</command-name><command-args>opus</command-args>") == ""
    assert clean_prompt("<command-name>/code-review</command-name><command-args>high</command-args>") == "/code-review high"
    assert is_excluded("/private/var/folders/x/T/mwd-sum-abc123", [])


def test_claude_session_project_is_where_it_started(tmp_path):
    base = {"isSidechain": False}
    p = write_jsonl(tmp_path / "s.jsonl", [
        {**base, "type": "user", "cwd": "/Users/x/projects/widgets", "timestamp": "2026-11-09T20:00:00Z", "message": {"content": "start"}},
        {**base, "type": "user", "cwd": "/private/tmp/scratch", "timestamp": "2026-11-10T09:00:00Z", "message": {"content": "later"}},
    ])
    acc = claude_code.parse_session(p, DAY)
    assert acc.cwd == "/Users/x/projects/widgets"


def test_git_commits_by_author_date(tmp_path):
    import subprocess

    from mwd.collectors import git as gitsrc

    repo = tmp_path / "proj" / "repo"
    repo.mkdir(parents=True)

    def g(*a, env=None):
        subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, env=env)

    import os
    g("init", "-q")

    def commit(msg, date, name="Jane Doe", email="jane.doe@example.com"):
        env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": "2026-11-10T12:00:00+02:00",
               "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
        g("commit", "-q", "--allow-empty", "-m", msg, env=env)

    commit("old work re-pushed", "2026-11-09T14:55:00+02:00")
    commit("todays work", "2026-11-10T10:00:00+02:00")
    commit("someone else", "2026-11-10T11:00:00+02:00", name="Bob", email="bob@x")
    res = gitsrc.collect(DAY, {"roots": [str(tmp_path)], "max_depth": 2,
                               "author_pattern": "jane\\.doe@example\\.com"}, {})
    assert [e.title for e in res.events] == ["commit repo: todays work"]


def test_meeting_invitation_mail_from_organizer():
    from mwd.collectors.m365_teams import classify_invites
    from mwd.models import SourceResult

    res = SourceResult("m365", events=[
        Event(id="m", source="m365", kind="meeting", ts="2026-11-10T15:00:00+02:00", title="Widget sync - open qestions", actor="Ivan Petrov"),
        Event(id="a", source="m365", kind="email_received", ts="2026-11-10T09:00:00+02:00", title="Widget sync - open questions", actor="Ivan Petrov"),
        Event(id="b", source="m365", kind="email_received", ts="2026-11-10T09:30:00+02:00", title="RE: Widget sync - open questions", actor="Jane Roe"),
    ])
    classify_invites(res)
    assert [e.kind for e in res.events] == ["meeting", "email_invite", "email_received"]


def test_chat_id_from_teams_link():
    from mwd.collectors.m365_teams import chat_id_from

    link = "https://teams.microsoft.com/l/chat/19%3a0123456789abcdef0123456789abcdef%40thread.v2/conversations?context=%7b%7d"
    assert chat_id_from(link) == "19:0123456789abcdef0123456789abcdef@thread.v2"
    assert chat_id_from("19:abc_def@unq.gbl.spaces") == "19:abc_def@unq.gbl.spaces"
    assert chat_id_from("not a chat") is None


def test_agent_writes_linked_to_my_github_comments():
    from mwd.linking import link_agent_writes

    session = Event(id="s", source="claude_code", kind="ai_session", ts="2026-11-10T10:00:00+02:00", title="[widgets] review",
                    meta={"agent_writes": [["2026-11-10T10:05:00+02:00", "github", "gh pr review 5900 --comment"]]})
    by_agent = _ev("c1", "pr_review", "10:05", source="github")
    by_hand = _ev("c2", "pr_review_comment", "11:30", source="github")
    jira = _ev("j", "jira_comment", "10:05", source="jira")  # different target system: not linked
    assert link_agent_writes([session, by_agent, by_hand, jira]) == 1
    assert by_agent.meta["via_agent"].startswith("claude_code") and "via_agent" not in by_hand.meta
    assert "via_agent" not in jira.meta


def test_confirm_partial(monkeypatch):
    import argparse

    from mwd.checks import Check
    from mwd.cli import confirm_partial

    cfg = {"sources": {"git": {"enabled": True}, "jira": {"enabled": True}}}
    checks = [Check("git", "Git", "ok"), Check("jira", "Jira", "fail")]
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert confirm_partial(checks, ["git", "jira"], cfg, argparse.Namespace(yes=False)) is False   # non-interactive
    assert confirm_partial(checks, ["git", "jira"], cfg, argparse.Namespace(yes=True)) is True
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda q: "n")
    assert confirm_partial(checks, ["git", "jira"], cfg, argparse.Namespace(yes=False)) is False
    monkeypatch.setattr("builtins.input", lambda q: "")
    assert confirm_partial(checks, ["git", "jira"], cfg, argparse.Namespace(yes=False)) is True
    none_ready = [Check("git", "Git", "fail"), Check("jira", "Jira", "fail")]
    assert confirm_partial(none_ready, ["git", "jira"], cfg, argparse.Namespace(yes=True)) is False  # nothing to do


def test_github_write_detection():
    from mwd.collectors.sessions_common import SessionAcc

    acc = SessionAcc("claude_code", "s")
    t = datetime.fromisoformat("2026-11-10T10:00:00+02:00")
    for cmd in ['F=/tmp/x\ncat > $F <<EOF\nbody\nEOF\ngh pr review 5848 --comment --body-file $F',
                "gh issue create --title Epic --body-file b.md", "gh api repos/o/r/pulls/5813/reviews --paginate --jq .",
                'gh api graphql -f query="{viewer{login}}"', "gh pr view 5", "gh api -X POST repos/o/r/issues/5/comments -f body=x"]:
        acc.note_command(t, cmd)
    acc.note_tool(t, "mcp__bitbucket__add_pull_request_comment")
    acc.note_tool(t, "mcp__bitbucket__list_pull_requests")
    assert [(w[1], w[2].split()[0:3]) for w in acc.agent_writes] == [
        ("github", ["gh", "pr", "review"]), ("github", ["gh", "issue", "create"]), ("github", ["gh", "api", "-X"]),
        ("bitbucket", ["add_pull_request_comment"])]


def test_agent_link_respects_repo_and_get():
    from mwd.collectors.sessions_common import SessionAcc
    from mwd.linking import repo_compatible

    assert not repo_compatible("gh api repos/other/lib/issues --method POST -f title=x", "acme/widgets")
    assert repo_compatible("gh pr review 5848 --approve", "acme/widgets")
    acc = SessionAcc("claude_code", "s")
    acc.note_command(datetime.fromisoformat("2026-11-10T10:00:00+02:00"), "gh api search/issues --method GET -f q=repo:x")
    assert acc.agent_writes == []


def test_agent_link_kind_and_number():
    from mwd.linking import kind_compatible

    assert kind_compatible("gh pr review 5848 --approve", "pr_review", 5848)
    assert not kind_compatible("gh pr review 5848 --approve", "pr_review", 5738)
    assert not kind_compatible("gh pr create --repo o/r --base main", "pr_review", 5738)
    assert not kind_compatible("gh pr create --repo o/r --base main", "issue", 5658)
    assert kind_compatible("gh issue create --title Epic", "issue", 5870)
    assert kind_compatible("gh api repos/o/r/pulls/5848/comments -f body=x", "pr_review_comment", 5848)


def test_active_minutes_union():
    from mwd.stats import compute_stats

    evs = [
        Event(id="s", source="claude_code", kind="ai_session", ts="2026-11-10T10:00:00+02:00", end="2026-11-10T11:00:00+02:00",
              title="s", meta={"spans": [["2026-11-10T10:00:00+02:00", "2026-11-10T11:00:00+02:00"]]}),
        _ev("m", "meeting", "10:30", "11:00", attendance="attended",
            call_start="2026-11-10T10:30:00+02:00", call_end="2026-11-10T11:30:00+02:00"),
        _ev("msg", "teams_message", "12:00", source="m365"),
        _ev("b", "jira_view", "12:01", "12:11", source="browser", dwell_min=10),
        _ev("in", "teams_received", "13:00", source="m365"),  # incoming: not my time
    ]
    st = compute_stats(DAY, evs, now=datetime.fromisoformat("2026-11-11T00:00:00+02:00"))
    assert st["active_minutes"] == 90 + 11   # 10:00–11:30 + 12:00–12:11


def test_working_day_boundary():
    tz = timezone(timedelta(hours=2))
    d = Day.of(date(2026, 11, 10), tz, day_start="05:00")
    assert d.start.isoformat() == "2026-11-10T05:00:00+02:00" and d.end.isoformat() == "2026-11-11T05:00:00+02:00"
    assert d.contains(datetime.fromisoformat("2026-11-11T01:35:00+02:00"))      # night work: same working day
    assert not d.contains(datetime.fromisoformat("2026-11-10T00:05:00+02:00"))  # previous working day
    assert d.template_vars()["after_end_date"] == "2026-11-12"


def test_server_errors_are_retryable():
    from mwd.mcp_gateway import _retryable, server_error

    graph_503 = ("[{'code': 'INTERNAL_ERROR', 'message': 'INTERNAL_ERROR: Failed to search messages', "
                 "'details': {'graphErrorCode': 'UnknownError', 'graphStatusCode': 503}}]")
    for err in (graph_503, "['The operation timed out.']",
                "[{'code': 'INTERNAL_ERROR', 'message': 'INTERNAL_ERROR: Graph API Error: no response content'}]"):
        assert server_error(err) and _retryable(err)
    # a permanent error (bad query) is not a server outage and is not retried
    assert not server_error("Graph API Error: BadRequest: invalid filter")
    assert not _retryable("Graph API Error: BadRequest: invalid filter")


def test_outage_stops_retries_early(monkeypatch):
    from mwd import mcp_gateway as g

    calls = []

    class Fake:
        def call_many(self, batch):
            calls.append(len(batch))
            return [g.CallOutcome(c, False, [], "[{'code': 'INTERNAL_ERROR', 'graphStatusCode': 503}]") for c in batch]

    gw = g.Gateway({"transport": "claude", "batch_size": 10}, {"retries": 3, "throttle_backoff_s": 0, "batch_size": 10})
    monkeypatch.setattr(gw, "_claude", lambda: Fake())
    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    out = gw.call_many([g.ToolCall("t", {"i": i}) for i in range(4)])
    assert all(not o.ok for o in out)
    assert len(calls) == 2  # first round + one retry, not 1 + 3
    assert any("outage" in n for n in gw.notes)


def test_from_cache_run_never_wipes_good_cache(tmp_path, monkeypatch):
    """A disabled source must not trigger phase-2 re-collects; a failed re-collect keeps the cached day."""
    from datetime import date as _date

    from mwd import cli
    from mwd.cache import Cache
    from mwd.models import SourceResult as SR
    from mwd.timeutil import Day as _Day

    calls = []

    def fake(name, status):
        def fn(day, src, cfg):
            calls.append(name)
            return SR(name, status=status, warnings=["boom"] if status == "error" else [])
        return fn

    monkeypatch.setattr(cli, "COLLECTORS", {"git": fake("git", "ok"), "discord": fake("discord", "ok"),
                                            "jira": fake("jira", "error")})
    cfg = {"sources": {"git": {"enabled": True}, "discord": {"enabled": False}, "jira": {"enabled": True}}}
    day = _Day.of(_date(2026, 11, 2))
    cache = Cache(str(tmp_path), "2026-11-02")
    ev = Event(id="j1", source="jira", kind="jira_change", ts="2026-11-02T10:00:00+02:00", title="ABC-1")
    cache.save_source(SR("git"))
    cache.save_source(SR("jira", events=[ev]))
    out = cli.collect_all(day, cfg, ["git", "discord", "jira"], cache, True, {})
    assert calls == []  # discord is disabled: nothing changed, jira stays cached
    out = cli.collect_all(day, cfg, ["git", "discord", "jira"], cache, True, {}, refresh={"jira"})
    assert calls == ["jira"] and len(next(r for r in out if r.source == "jira").events) == 1
    assert cache.load_source("jira").status == "ok" and len(cache.load_source("jira").events) == 1
