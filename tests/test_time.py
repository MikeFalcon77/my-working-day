"""My active time vs. agents time: whose input a session line is, my windows, the Mac log, the stats."""

from __future__ import annotations

import json
from datetime import date

from mwd.collectors import claude_code, codex, mac_activity
from mwd.models import Event
from mwd.stats import compute_stats
from mwd.timeutil import Day

DAY = Day.of(date(2026, 11, 2), day_start="05:00")
T = "2026-11-02T{}:00+02:00"


def _write(path, lines):
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return path


def _user(hm, text, entry="claude-desktop", origin="human"):
    r = {"type": "user", "timestamp": T.format(hm), "entrypoint": entry, "cwd": "/w/proj",
         "message": {"role": "user", "content": text}}
    if origin is not None:
        r["origin"] = {"kind": origin}
    return r


def _assistant(hm, *blocks):
    return {"type": "assistant", "timestamp": T.format(hm), "cwd": "/w/proj",
            "message": {"model": "m", "content": list(blocks) or [{"type": "text", "text": "ok"}]}}


def test_claude_my_input_vs_agent(tmp_path):
    ask = {"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {}}
    p = _write(tmp_path / "s1.jsonl", [
        _user("10:00", "fix the bug"),
        _assistant("10:02"),
        _user("10:10", "also add a test"),
        _assistant("10:20", ask),
        {"type": "user", "timestamp": T.format("10:25"), "origin": {"kind": "human"}, "cwd": "/w/proj",
         "message": {"content": [{"type": "tool_result", "tool_use_id": "q1", "content": "option A"}]}},
        _user("10:30", "[Subagent hand-back] report …", origin="peer"),
        *[_assistant(f"{h:02d}:{m:02d}") for h in (10, 11) for m in (40, 50)],  # the agent keeps going
    ])
    acc = claude_code.parse_session(p, DAY)
    assert not acc.automated and acc.agent_prompts == 1
    ev = acc.to_event("claude_code", 10)
    assert ev.meta["n_prompts"] == 2 and ev.meta["n_agent_prompts"] == 1
    # inputs at 10:00, 10:10, 10:25 (answer): one stretch 09:55 .. 10:26; the agent ran until 11:50
    assert ev.meta["my_spans"] == [[T.format("09:55"), T.format("10:26")]]
    assert ev.meta["spans"][-1][1] == T.format("11:50")


def test_claude_headless_session_is_automated(tmp_path):
    p = _write(tmp_path / "s2.jsonl", [_user("10:00", "review the diff", entry="sdk-cli", origin=None),
                                       _assistant("10:30")])
    acc = claude_code.parse_session(p, DAY)
    ev = acc.to_event("claude_code", 10)
    assert acc.automated and ev.meta["automated"] and ev.meta["my_spans"] == [] and ev.meta["n_prompts"] == 0


def test_claude_old_log_without_origin_is_mine(tmp_path):
    p = _write(tmp_path / "s3.jsonl", [_user("10:00", "hi", origin=None), _assistant("10:01")])
    ev = claude_code.parse_session(p, DAY).to_event("claude_code", 10)
    assert not ev.meta["automated"] and ev.meta["n_prompts"] == 1 and ev.meta["my_spans"]


def _codex(tmp_path, name, meta):
    msg = {"timestamp": T.format("10:00"), "type": "event_msg",
           "payload": {"type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": "do it"}]}}}
    return _write(tmp_path / f"rollout-2026-11-02T10-00-00-{name}.jsonl",
                  [{"timestamp": T.format("10:00"), "type": "session_meta", "payload": {"id": name, "cwd": "/w", **meta}},
                   msg])


def test_codex_subagent_and_exec_are_automated(tmp_path):
    sub = codex.parse_session(_codex(tmp_path, "a", {"source": {"subagent": {"thread_spawn": {}}}}), DAY)
    ex = codex.parse_session(_codex(tmp_path, "b", {"originator": "codex_exec", "source": "exec"}), DAY)
    me = codex.parse_session(_codex(tmp_path, "c", {"originator": "Codex Desktop", "source": "vscode"}), DAY)
    assert sub.automated and ex.automated and not me.automated
    assert sub.human == [] and len(me.human) == 1


def _ev(i, kind, ts, end=None, source="x", **meta):
    return Event(id=i, source=source, kind=kind, ts=T.format(ts) if len(ts) == 5 else ts,
                 end=(T.format(end) if end and len(end) == 5 else end), title=i, meta=meta)


def test_overnight_agent_is_not_my_time():
    nxt = "2026-11-03T{}:00+02:00"
    session = _ev("s", "ai_session", "22:00", nxt.format("04:00"), source="claude_code", n_prompts=1,
                  spans=[[T.format("22:00"), nxt.format("04:00")]], my_spans=[[T.format("21:55"), T.format("22:01")]])
    auto = _ev("a", "ai_session", "23:00", nxt.format("01:00"), source="claude_code", automated=True,
               spans=[[T.format("23:00"), nxt.format("01:00")]], my_spans=[])
    presence = _ev("p", "presence", "21:00", "22:05", source="mac_activity", context_only=True,
                   spans=[[T.format("21:00"), T.format("22:05")]], asleep=[[T.format("22:10"), nxt.format("05:00")]])
    commit = _ev("c", "commit", nxt.format("03:00"), source="git")            # an agent's, the Mac slept
    msg = _ev("m", "msg_sent", nxt.format("03:00"), source="telegram")         # from the phone: mine
    st = compute_stats(DAY, [session, auto, presence, commit, msg], now=DAY.end)
    assert st["active_minutes"] == 6 + 3            # 21:55-22:01 + the message
    assert st["last_activity"].startswith("2026-11-03T03:00")  # the message, not the commit or the agent
    assert st["ai_minutes"] == 360 and st["agent_minutes_total"] == 360 + 120
    assert st["agent_unattended_minutes"] == 360 - 1 - 3  # 22:00-22:01 with me, 03:00-03:03 overlaps the message
    assert st["ai_sessions_automated"] == 1 and st["ai_my_minutes"] == 6
    assert st["actions_while_away"] == 1 and st["mac_minutes"] == 65


def test_old_cache_without_my_spans_keeps_agent_spans():
    session = _ev("s", "ai_session", "10:00", "11:00", source="claude_code",
                  spans=[[T.format("10:00"), T.format("11:00")]])
    st = compute_stats(DAY, [session], now=DAY.end)
    assert st["active_minutes"] == 60 and "mac_minutes" not in st


PMSET = """\
2026-11-02 09:59:00 +0200 Wake                	Wake from Deep Idle [CDNVA] : due to UserActivity Assertion
2026-11-02 09:59:00 +0200 Notification        	Display is turned on
2026-11-02 10:00:00 +0200 Assertions          	PID 733(WindowServer) Created UserIsActive "com.apple.iohideventsystem.queue.tickle" 00:00:00  id:0x0 [System: DeclUser]
2026-11-02 10:15:00 +0200 Assertions          	PID 733(WindowServer) Summary UserIsActive "x" 00:15:00 id:0x0 [System: DeclUser]
2026-11-02 10:40:00 +0200 Assertions          	PID 733(WindowServer) TimedOut UserIsActive "x" 00:40:00 id:0x0 [System: DeclUser]
2026-11-02 10:41:00 +0200 Assertions          	PID 675(powerd) Created UserIsActive "x" 00:00:00 id:0x0 [System: DeclUser]
2026-11-02 11:00:00 +0200 Assertions          	PID 733(WindowServer) TurnedOn UserIsActive "x" 00:00:00 id:0x0 [System: DeclUser]
2026-11-02 11:20:00 +0200 Notification        	Display is turned off
2026-11-02 11:21:00 +0200 Sleep               	Entering Sleep state due to 'Idle Sleep':TCPKeepAlive=active Using AC (Charge:100%) 1 secs
2026-11-02 12:00:00 +0200 DarkWake            	DarkWake from Deep Idle [CDNPB] : due to RTC/Maintenance
2026-11-02 12:00:05 +0200 Sleep               	Entering Sleep state due to 'Maintenance Sleep'
2026-11-02 13:00:00 +0200 Wake                	Wake from Deep Idle [CDNVA] : due to UserActivity Assertion
"""


def test_pmset_parser():
    res = mac_activity.collect(DAY, {}, {}, log=PMSET)
    assert res.status == "partial"  # the log starts after the day start (05:00)
    (e,) = res.events
    assert e.meta["spans"] == [[T.format("10:00"), T.format("10:40")], [T.format("11:00"), T.format("11:20")]]
    assert e.meta["asleep"] == [[T.format("11:20"), T.format("13:00")]]  # a DarkWake is not waking up
    assert e.meta["minutes"] == 60 and e.kind == "presence" and e.meta["context_only"]
