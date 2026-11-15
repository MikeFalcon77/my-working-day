import json
from datetime import date

from mwd.ai_usage import (
    EDIT,
    EXPLORE,
    REBUILD,
    SHELL,
    TEST,
    VCS,
    aggregate_day,
    classify_codex_script,
    classify_command,
    command_label,
    limit_delta,
)
from mwd.collectors import claude_code, codex
from mwd.stats import compute_stats
from mwd.timeutil import Day

DAY = Day.of(date(2026, 11, 2), day_start="00:00")
CFG = {"ai": {"big_result_tokens": 1000, "big_context_tokens": 60000, "repeat_n": 3}}


def ts(hm: str) -> str:
    return f"2026-11-02T{hm}:00.000Z"


def asst(req, t, usage, blocks=(), model="claude-opus-x"):
    return {"type": "assistant", "requestId": req, "timestamp": ts(t), "cwd": "/w/widgets",
            "message": {"model": model, "usage": usage, "content": list(blocks)}}


def use(read=None, cmd=None, uid="u"):
    if read:
        return {"type": "tool_use", "id": uid, "name": "Read", "input": {"file_path": read}}
    return {"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": cmd}}


def result(uid, t, text, err=False):
    return {"type": "user", "timestamp": ts(t), "message": {"content": [
        {"type": "tool_result", "tool_use_id": uid, "content": text, "is_error": err}]}}


def U(fresh=0, cw=0, cr=0, out=0, cw1h=0):
    return {"input_tokens": fresh, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
            "output_tokens": out, "cache_creation": {"ephemeral_1h_input_tokens": cw1h}}


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows))


def claude_session(tmp_path):
    rows = [
        {"type": "user", "timestamp": ts("10:00"), "cwd": "/w/widgets", "message": {"content": "fix the widget"}},
        # one request logged twice (one line per content block): counted once, last usage wins
        asst("r1", "10:01", U(fresh=10, cw=40000, out=50, cw1h=40000), [use(read="/w/a.py", uid="a")]),
        asst("r1", "10:01", U(fresh=10, cw=40000, out=100, cw1h=40000), [use(read="/w/a.py", uid="b")]),
        result("a", "10:02", "x" * 8000),
        result("b", "10:02", "y" * 8000),
        asst("r2", "10:03", U(fresh=5, cw=4000, cr=40010, out=200, cw1h=4000), [use(read="/w/a.py", uid="c")]),
        result("c", "10:04", "z" * 400),
        # 90 min pause > 1h cache TTL: the whole context is written again
        asst("r3", "11:34", U(fresh=5, cw=44300, cr=0, out=300, cw1h=44300), [use(cmd="cd /w && pytest -q", uid="d")]),
        result("d", "11:35", "boom", err=True),
        {"type": "user", "timestamp": ts("11:36"), "message": {"content": "[Request interrupted by user]"}},
    ]
    p = tmp_path / "proj" / "s1.jsonl"
    write_jsonl(p, rows)
    sub = tmp_path / "proj" / "s1" / "subagents" / "agent-x.jsonl"
    write_jsonl(sub, [asst("q1", "10:05", U(fresh=100, cw=1000, out=10)), asst("q2", "10:06", U(cr=1100, out=10))])
    sub.with_suffix(".meta.json").write_text(json.dumps({"agentType": "Explore"}))
    return p


def test_claude_tokens_dedup_subagents_and_signals(tmp_path):
    acc = claude_code.parse_session(claude_session(tmp_path), DAY)
    from mwd.ai_usage import summarize

    t = summarize(acc.usage, "claude_code", acc.prompts, CFG["ai"])
    assert t["calls"] == 3  # r1 logged twice
    assert t["output"] == 100 + 200 + 300 and t["cache_write"] == 40000 + 4000 + 44300
    assert t["subagents"] == {"Explore": {"calls": 2, "tokens": 1100 + 10 + 1100 + 10, "weighted": 100 + 1250 + 50 + 110 + 50}}
    assert t["by_activity"]["сабагенты: Explore"] == 1560
    assert EXPLORE in t["by_activity"] and TEST in t["by_activity"]
    # call r2's new context (4005) came from the two Read results (+ previous answer): split by size
    assert t["new_context"]["Read"] > 3500 and t["new_context"][REBUILD] == 44305
    kinds = {s["kind"]: s for s in t["signals"]}
    assert "пауза 91 мин > TTL кэша 60 мин" == kinds["cache_rebuild"]["label"]
    assert kinds["repeat_read"]["n"] == 3 and kinds["repeat_read"]["label"] == "a.py"
    assert kinds["big_result"]["n"] == 2000
    assert kinds["interrupt"]["n"] == 1
    assert t["cost_usd"] is None
    assert t["top_prompts"][0]["text"] == "fix the widget"


def test_prices_and_weights(tmp_path):
    from mwd.ai_usage import summarize

    acc = claude_code.parse_session(claude_session(tmp_path), DAY)
    ai = CFG["ai"] | {"prices": {"claude-opus": {"input": 1, "cache_write": 1, "cache_read": 1, "output": 1}},
                      "weights": {"claude_code": {"output": 1, "cache_write_1h": 1, "cache_write": 1, "cache_read": 1}}}
    t = summarize(acc.usage, "claude_code", acc.prompts, ai)
    raw = t["fresh"] + t["cache_write"] + t["cache_read"] + t["output"]
    assert t["weighted"] == raw + 2220  # subagent calls weigh 1 too
    assert t["cost_usd"] == round((raw + 2220) / 1e6, 2)


def test_classification():
    assert classify_command("cd /x && cargo test -p a") == TEST
    assert classify_command("git log --oneline") == VCS
    assert classify_command("FOO=1 rg pattern src") == EXPLORE
    assert classify_command("docker ps") == SHELL
    assert command_label("cd /x && gh pr view 5 --json title") == "gh pr"
    assert [c for c, _ in classify_codex_script('tools.exec_command({cmd:"pytest -q"}); apply_patch')] == [TEST, EDIT]


def test_codex_usage_and_limit(tmp_path):
    def line(t, typ, payload):
        return {"timestamp": ts(t), "type": typ, "payload": payload}

    rows = [
        line("09:00", "session_meta", {"id": "c1", "cwd": "/w/widgets"}),
        line("09:00", "turn_context", {"model": "gpt-x"}),
        line("09:01", "event_msg", {"type": "item_completed", "item": {"type": "UserMessage", "content": "run tests"}}),
        line("09:02", "response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "k1",
                                        "input": 'await tools.exec_command({cmd:"pytest -q"})'}),
        line("09:02", "token_usage_record", {"response_id": "x1", "usage": {
            "input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50, "reasoning_output_tokens": 10}}),
        line("09:03", "response_item", {"type": "custom_tool_call_output", "call_id": "k1", "output": "ok" * 100}),
        line("09:03", "event_msg", {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 1050},
                                                                    "last_token_usage": {"input_tokens": 1000}},
                                    "rate_limits": {"primary": {"used_percent": 10.0, "resets_at": 99}}}),
        line("09:04", "token_usage_record", {"response_id": "x2", "usage": {
            "input_tokens": 1300, "cached_input_tokens": 1000, "output_tokens": 20}}),
        line("09:05", "event_msg", {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 2370}},
                                    "rate_limits": {"primary": {"used_percent": 13.0, "resets_at": 99}}}),
    ]
    p = tmp_path / "rollout-2026-11-02T09-00-00-c1.jsonl"
    write_jsonl(p, rows)
    acc = codex.parse_session(p, DAY)
    from mwd.ai_usage import summarize

    t = summarize(acc.usage, "codex", acc.prompts, CFG["ai"])
    assert t["calls"] == 2  # token_count is ignored when per-response records exist
    assert (t["fresh"], t["cache_read"], t["output"]) == (400 + 300, 1600, 70)
    assert TEST in t["by_activity"]
    assert limit_delta([tuple(x) for x in t["rate"]]) == 3.0
    assert limit_delta([("a", 90.0, 1), ("b", 95.0, 1), ("c", 2.0, 2), ("d", 4.0, 2)]) == 7.0  # window reset


def test_day_aggregate_and_stats_compat(tmp_path):
    acc = claude_code.parse_session(claude_session(tmp_path), DAY)
    ev = acc.to_event("claude_code", 40)
    plain = compute_stats(DAY, [ev])
    assert "ai_usage" not in plain  # caches without tokens keep the old stats (and summary fingerprint)
    from mwd.ai_usage import summarize

    ev.meta["tokens"] = summarize(acc.usage, "claude_code", acc.prompts, CFG["ai"])
    st = compute_stats(DAY, [ev])
    assert st["ai_weighted"] == ev.meta["tokens"]["weighted"] and st["ai_usage"]["sessions"][0]["no_outcome"] is True
    agg = aggregate_day([ev])
    assert agg["signals"][0]["session"] == ev.id and agg["top_prompts"][0]["session_title"] == ev.title


def test_session_split_and_prompt_window(tmp_path):
    from mwd.ai_usage import summarize

    acc = claude_code.parse_session(claude_session(tmp_path), DAY)
    t = summarize(acc.usage, "claude_code", acc.prompts, CFG["ai"])
    assert t["main_weighted"] + t["subagents_weighted"] == t["weighted"] and t["subagents_weighted"] == 1560
    assert t["top_prompts"][0]["until"].startswith("2026-11-02T")  # last call of the only prompt's run
    big = next(s for s in t["signals"] if s["kind"] == "big_context") if any(
        s["kind"] == "big_context" for s in t["signals"]) else None
    assert big is None or "основного потока" in big["label"]
