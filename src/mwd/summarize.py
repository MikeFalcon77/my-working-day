"""LLM stage: turns the deterministic event set into a structured day summary (in the configured language)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .mcp_gateway import cleanup_claude_project
from .models import Event, clip
from . import sources as registry
from .stats import known_projects, workstream_key
from .timeutil import Day

_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "details", "workstream", "evidence"],
    "properties": {
        "title": {"type": "string"},
        "details": {"type": "string"},
        "workstream": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
    },
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "summary", "done", "in_progress", "workstreams", "meetings",
                 "communications", "insights", "tomorrow", "time_allocation"],
    "properties": {
        "headline": {"type": "string", "description": "One sentence: the main result of the day"},
        "summary": {"type": "string", "description": "2–4 short paragraphs: how the day went"},
        "done": {"type": "array", "items": _ITEM, "description": "Finished results"},
        "in_progress": {"type": "array", "items": _ITEM, "description": "Started or moved forward, but not finished"},
        "workstreams": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "description", "minutes_estimate", "evidence"],
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "minutes_estimate": {"type": "integer"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "meetings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "takeaway", "evidence"],
                "properties": {
                    "title": {"type": "string"},
                    "takeaway": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "communications": {"type": "string", "description": "Who I talked or wrote to, and about what"},
        "insights": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "area", "title", "details"],
                "properties": {
                    "type": {"type": "string", "enum": ["positive", "risk", "pattern", "suggestion"]},
                    "area": {"type": "string", "enum": ["work", "ai"],
                             "description": "ai: how well AI agents were used (tokens); work: everything else"},
                    "title": {"type": "string"},
                    "details": {"type": "string"},
                },
            },
        },
        "tomorrow": {"type": "array", "items": _ITEM, "description": "Loose ends and next steps"},
        "time_allocation": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["category", "minutes"],
                "properties": {"category": {"type": "string"}, "minutes": {"type": "integer"}},
            },
        },
    },
}

INSTRUCTIONS = """You analyse a working day. Below are the events of one day of user {name} ({email}), collected
DETERMINISTICALLY from {source_list} and {ai_list} AI agent sessions, plus metrics that are already computed.

Task: write an honest report "what I did and what I got done" for the working day {date}. Rules:
- Write all text in {language}. Be short and concrete; keep names of tickets, PRs and repositories as in the data.
- The working day is the working_day interval (it may end after midnight). A time marked (+1) is after
  midnight: it is part of the SAME working day, not the start of the next one.
  Judge the length of the day by first_activity…last_activity, not by the calendar day.
- My usual working hours: {usual_hours}. This is normal, not a risk and not a "long day"; in insights
  mention only clear deviations from it (started much earlier / finished much later than usual).
- Use ONLY the events. Every item in done/in_progress/tomorrow/meetings/workstreams must point to
  event ids in evidence. Do not invent ids or facts; if a conclusion is a guess, say so.
- "Done" = there is a sign it is finished (merged/closed/resolved/sent/published, a clear result
  in the session's last_answer). Otherwise it is "in progress".
- AI sessions: user prompts show WHAT the user did through the agent; files_changed/links are the
  result. Merge sessions and PRs/tickets into one workstream if they are the same task.
  Agents work without me: spans/active_minutes of a session are when the AGENT ran, my_spans/my_minutes are
  my own time in it (around the prompts I typed). automated=true: the session was started by a script,
  workflow or another agent, not by me — report its results, but it is not my time.
  A desk action (commit, PR, issue change) while the computer slept was made by an agent.
- Events with context_only=true, mail_notification (automated emails) and incoming messages
  (mail_received: emails from people sent to me directly in To/CC; msg_received) are context, not my actions.
  mail_received with no reply from me may go to "tomorrow" if it needs a reaction.
  Do NOT turn mail_notification (Workday, Jira, Bitbucket, HelpDesk…) into "tomorrow"/"reply" items:
  such tasks are often closed with a button in a chat bot or in the system's UI, and the data does not show that.
  mail_received with unread=true: I did not open it, so I spent no time on it; do not include it in
  communications/time_allocation; if it is from a person and seems to wait for a reply, put it in "tomorrow".
- msg_broadcast: announcements to everyone (@everyone, "hi all, …") that I did NOT reply to. Not my time:
  do not include them in time_allocation or in "done"; mention them in communications in one sentence only if
  they matter (incident, blocker). broadcast=replied: I replied in that thread, so it is my conversation.
- Estimate communication time only from my own messages/emails and threads where I replied.
- Trackers ({tracker_list}): my actions are only issue_created (I created it), issue_change (I changed
  fields/status myself; status_change=true means I changed the status) and issue_comment (my comment). issue_activity means others changed it (context,
  not "done"). Do not write "closed/updated the ticket" without a issue_change from me.
- via_agent: the comment/review/change was posted by my AI agent from the given session (it is still my
  action; in insights you may note the share of work done through agents).
- Browser: issue_view / pr_view / page_view / view events mean I opened the page; dwell_min is an
  estimate of time on the page (until the next page, 15 min max). Viewing is not changing.
- Meetings: the attendance field. attended: I was in the Teams call (call_minutes is the real length of
  the call); not_attended: I was not among the participants; unknown: can't check (Zoom, call not found).
  Do not claim I was at a meeting with attendance=unknown; write "per calendar". takeaway only
  if the messages confirm it, otherwise leave it empty.
- time_allocation: minutes per category (meetings, code/AI agents, review, communication,
  documentation, …); keep it consistent with the metrics: meeting_minutes = confirmed meetings,
  meeting_minutes_unknown = unconfirmed meetings (do not count them in full), ai_my_minutes (my time in AI
  sessions). ai_minutes is how long agents ran (agent_unattended_minutes of it without me): NOT my time.
  The time_allocation total should not be higher than active_minutes (my deterministic active time)
  without a clear reason; parallel work (agent + meeting) counts once. mac_minutes (keyboard/mouse on the Mac,
  if present) is a check that includes non-work use. In insights you may note how much agents worked without me.
- "Done" is only what MY events confirm (not context_only): my merge/opened PR,
  my commit, my issue_change/issue_comment, my message. If someone else merged a PR, it is context.
- In meetings give each meeting a status: attended, not attended (not_attended), can't check
  (unknown, Zoom), not yet happened (in the future relative to collection time).
- insights: 3–6 observations: fragmentation, context switches, blockers, what sped things up or slowed
  them down, concrete suggestions (area=work).
- AI agent efficiency (if metrics has ai_usage): 1–3 more insights with area=ai:
  highlights (positive) and lowlights (risk), and one suggestion if needed. Use only the numbers and
  signals from ai_usage, and name every number (≈ tokens, %, number of calls). How to read it:
  weighted: "weighted tokens" ≈ cost in input tokens (cache reads are cheap, cache writes and output
  are expensive); by_activity: what the cost went to (each agent step re-reads the whole context);
  new_context: what grew the context (tool outputs, my prompts, model answers, cache rebuild
  after a pause/model change, compaction); sessions: cost and result of each session (files,
  writes, links); signals: possible waste: cache_rebuild (pause longer than the TTL or model change,
  so the cache is built again), big_context (steps with a huge context), big_result (huge tool
  output), repeat_read/repeat_cmd (repeats), error_streak, compaction, interrupt, no_outcome
  (expensive session with no visible result; it may be research, do not call it useless).
  Name sessions by their title (title from ai_usage.sessions), not by id. Each signal belongs only
  to its own session (session/session_title); do not give one session's signals to another. Day totals
  (new_context, by_activity) are for all sessions, not one. A session's weighted includes its subagents
  (subagents_weighted); the share in a big_context signal is for the main thread without subagents, say so.
  top_prompts: a prompt's cost = everything the agent did from "from" to "until" (until my next
  prompt); if the interval is long, it is autonomous agent work, not one expensive question.
  Good signs: high cache_hit, a result (PR, commits, files) at moderate cost, subagents for
  exploration instead of growing the main context. Advice must be concrete and checkable: a new session or "/clear"
  between unrelated tasks, keep the context under 200k, read files in parts, limit
  test/log output, do not switch the model in the middle of a task, avoid long pauses inside a session.
"""


LANGUAGES = {"en": "English", "ru": "Russian", "de": "German", "fr": "French", "es": "Spanish", "it": "Italian",
             "pt": "Portuguese", "nl": "Dutch", "pl": "Polish", "uk": "Ukrainian"}


def summary_language(cfg: dict[str, Any]) -> str:
    """Language name for the LLM prompt from llm.language (personal.yaml report.language); default English."""
    code = str((cfg.get("llm") or {}).get("language") or "en").strip()
    return LANGUAGES.get(code.lower(), code)


def _hm(iso: str, day_iso: str) -> str:
    return iso[11:16] + ("(+1)" if day_iso and iso[:10] > day_iso else "")


def event_line(e: Event, body_limit: int, projects: set[str] | None = None, day_iso: str = "") -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": e.id,
        "t": _hm(e.ts, day_iso) + (f"–{_hm(e.end, day_iso)}" if e.end else ""),
        "src": e.source,
        "kind": e.kind,
        "title": e.title,
        "ws": workstream_key(e, projects),
    }
    if e.body:
        d["body"] = clip(e.body, body_limit)
    if e.actor:
        d["actor"] = e.actor
    m = e.meta
    if m.get("automated"):
        d["automated"] = True
    for k in ("branch", "action", "n_prompts", "n_agent_prompts", "active_minutes", "my_minutes", "links", "state", "context_only", "isOrganizer",
              "attendance", "attendance_reason", "my_response", "call_minutes", "call_participants", "bulk_update",
              "broadcast", "my_reply_at", "unread", "dwell_min", "status_change", "by", "via_agent"):
        if m.get(k) not in (None, [], ""):
            d[k] = m[k]
    if m.get("files_changed"):
        d["files_changed"] = [Path(f).name for f in m["files_changed"][:15]] + (
            [f"+{len(m['files_changed']) - 15}"] if len(m["files_changed"]) > 15 else [])
    if m.get("commits"):
        d["commits"] = [clip(c, 120) for c in m["commits"][:20]]
    if m.get("last_answer"):
        d["last_answer"] = clip(m["last_answer"], body_limit)
    if m.get("attendees"):
        d["attendees"] = len(m["attendees"])
    if m.get("recipients"):
        d["to"] = m["recipients"][:5]
    return d


def ai_brief(ai: dict[str, Any]) -> dict[str, Any]:
    """AI usage for the model: session ids (usable as evidence) instead of repeated titles."""
    return ai | {
        "signals": [x | {"session_title": clip(x.get("session_title") or "", 60)} for x in ai.get("signals", [])][:30],
        "top_prompts": [{"session": p["session"], "session_title": clip(p.get("session_title") or "", 60),
                         "from": p["ts"][11:16], "until": (p.get("until") or "")[11:16], "weighted": p["weighted"],
                         "text": clip(p["text"], 100)} for p in ai.get("top_prompts", [])[:6]],
        "sessions": [{k: v for k, v in r.items() if k not in ("source", "tokens")} for r in ai.get("sessions", [])[:10]],
    }


def build_input(day: Day, events: list[Event], stats: dict[str, Any], sources: dict[str, str],
                max_chars: int) -> str:
    st = {k: v for k, v in stats.items() if k not in ("workstreams", "by_kind", "ai_usage")}
    if stats.get("ai_usage"):
        st["ai_usage"] = ai_brief(stats["ai_usage"])
    projects = known_projects(events)
    labels = registry.labels()
    for limit in (900, 500, 300, 160, 80):
        payload = {
            "date": day.iso,
            "timezone": str(day.start.tzinfo),
            "sources": {labels.get(k, k): v for k, v in sources.items()},
            "metrics": st,
            "working_day": {"start": day.start.isoformat(timespec="minutes"), "end": day.end.isoformat(timespec="minutes")},
            "events": [event_line(e, limit, projects, day.iso) for e in events],
        }
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(text) <= max_chars:
            return text
    return text[:max_chars]


def run_claude(prompt: str, data: str, llm: dict[str, Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
    cmd = [
        "claude", "-p",
        "--model", llm["claude_model"],
        "--effort", llm["claude_effort"],
        "--output-format", "json",
        "--json-schema", json.dumps(schema or SCHEMA),
        "--no-session-persistence",
        "--tools", "",
    ]
    with tempfile.TemporaryDirectory(prefix="mwd-sum-") as cwd:
        try:
            proc = subprocess.run(cmd, input=f"{prompt}\n\nDATA:\n{data}", capture_output=True, text=True,
                                  timeout=int(llm.get("timeout_s", 900)), cwd=cwd)
        finally:
            cleanup_claude_project(cwd)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        out = None
    # A failing SessionEnd hook (user plugins) makes claude exit non-zero after the answer is
    # already printed; a complete, non-error result is still valid.
    if not isinstance(out, dict) or (proc.returncode != 0 and out.get("type") != "result"):
        raise RuntimeError(f"claude failed: {proc.stderr.strip()[:500] or proc.stdout[:500]}")
    if out.get("is_error"):
        raise RuntimeError(f"claude error: {str(out.get('result'))[:500]}")
    if isinstance(out.get("structured_output"), dict):
        return out["structured_output"]
    return _json_from_text(out.get("result", ""))


def run_codex(prompt: str, data: str, llm: dict[str, Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mwd-sum-") as cwd:
        schema_p, out_p = Path(cwd) / "schema.json", Path(cwd) / "out.json"
        schema_p.write_text(json.dumps(schema or SCHEMA))
        cmd = [
            "codex", "exec",
            "-m", llm["codex_model"],
            "-c", f"model_reasoning_effort={llm['codex_effort']}",
            "--sandbox", "read-only",
            "--skip-git-repo-check",
            "--output-schema", str(schema_p),
            "-o", str(out_p),
            "-",
        ]
        proc = subprocess.run(cmd, input=f"{prompt}\n\nDATA:\n{data}", capture_output=True, text=True,
                              timeout=int(llm.get("timeout_s", 900)), cwd=cwd)
        if proc.returncode != 0 or not out_p.exists():
            raise RuntimeError(f"codex failed: {proc.stderr.strip()[-500:]}")
        return _json_from_text(out_p.read_text())


def _json_from_text(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start : end + 1])


def validate_evidence(summary: dict[str, Any], known_ids: set[str]) -> list[str]:
    """Drop evidence ids the model invented; report how many were dropped."""
    dropped: list[str] = []
    for section in ("done", "in_progress", "workstreams", "meetings", "tomorrow"):
        for item in summary.get(section, []) or []:
            ev = item.get("evidence") or []
            good = [i for i in ev if i in known_ids]
            dropped += [i for i in ev if i not in known_ids]
            item["evidence"] = good
    return dropped


def prompt_vars(active: "set[str] | None" = None) -> dict[str, str]:
    """Source labels by class for the prompt (sources/classes.py): rules are written per class, so a new
    provider's events get the same rules as the existing ones of its class. active: the day's collected
    sources (a Jira user's prompt does not name YouTrack); None: every registered source."""
    from .sources.classes import AI, BROWSER, TRACKER

    provs, labels = registry.providers(), registry.labels()

    def emitting(pred) -> list[str]:
        return [labels[n] for n in registry.order() if (active is None or n in active)
                and any(pred(registry.KINDS[k]) for k in provs[n].kinds if k in registry.KINDS)]

    return {
        # every source that emits events of its own (not only browser views / AI sessions)
        "source_list": ", ".join(emitting(lambda k: k.cls not in (AI, BROWSER))),
        "ai_list": " / ".join(emitting(lambda k: k.cls == AI)),
        "tracker_list": ", ".join(emitting(lambda k: k.cls == TRACKER and k.mine)),
    }


def summarize(day: Day, events: list[Event], stats: dict[str, Any], sources: dict[str, str],
              cfg: dict[str, Any], backend: str | None = None) -> tuple[dict[str, Any], str]:
    llm = cfg["llm"]
    backend = backend or llm["backend"]
    data = build_input(day, events, stats, sources, int(llm["max_input_chars"]))
    collected = {n for n, st in sources.items() if st not in ("disabled", "not_ready")} or None
    prompt = INSTRUCTIONS.format(name=cfg["identity"]["name"], email=cfg["identity"]["email"], date=day.iso,
                                 usual_hours=cfg["identity"].get("usual_hours") or "not set",
                                 language=summary_language(cfg), **prompt_vars(collected))
    if backend == "claude":
        summary = run_claude(prompt, data, llm)
        model = f"{llm['claude_model']} (effort {llm['claude_effort']})"
    elif backend == "codex":
        summary = run_codex(prompt, data, llm)
        model = f"{llm['codex_model']} (effort {llm['codex_effort']})"
    else:
        raise ValueError(f"unknown llm backend {backend}")
    dropped = validate_evidence(summary, {e.id for e in events})
    summary["_meta"] = {"backend": backend, "model": model, "input_chars": len(data), "dropped_evidence": dropped,
                        "input_sha": hashlib.sha256(data.encode()).hexdigest()[:16]}
    return summary, data


# Token-usage stats (added later than the rest): a summary built before them stays valid without them.
AI_TOKEN_KEYS = ("ai_tokens", "ai_weighted", "ai_cache_hit", "ai_cost_usd", "ai_signals", "ai_usage")


def input_fingerprint(day: Day, events: list[Event], stats: dict[str, Any], sources: dict[str, str],
                      cfg: dict[str, Any], without_ai: bool = False) -> str:
    """Fingerprint of exactly what the LLM would see — a cached summary is valid only for the same input.
    without_ai: the same input minus token-usage stats (what a summary from before them was built on)."""
    if without_ai:
        stats = {k: v for k, v in stats.items() if k not in AI_TOKEN_KEYS}
    data = build_input(day, events, stats, sources, int(cfg["llm"]["max_input_chars"]))
    return hashlib.sha256(data.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- period (week / month) summary
_P_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "details", "evidence"],
    "properties": {
        "title": {"type": "string"},
        "details": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"},
                     "description": "Item keys (gh:…, jira:…, bb:…, meeting:…) and/or dates YYYY-MM-DD"},
    },
}
PERIOD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "summary", "highlights", "trends", "stuck", "insights", "next_focus"],
    "properties": {
        "headline": {"type": "string", "description": "One sentence: the main result of the period"},
        "summary": {"type": "string", "description": "2–4 short paragraphs: how the period went"},
        "highlights": {"type": "array", "items": _P_ITEM, "description": "Main results of the period"},
        "trends": {"type": "array", "items": _P_ITEM, "description": "How the workload and the kind of work changed"},
        "stuck": {"type": "array", "items": _P_ITEM, "description": "What is dragging on, stuck or waiting"},
        "insights": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "area", "title", "details"],
                "properties": {
                    "type": {"type": "string", "enum": ["positive", "risk", "pattern", "suggestion"]},
                    "area": {"type": "string", "enum": ["work", "ai"],
                             "description": "ai: how well AI agents were used (tokens); work: everything else"},
                    "title": {"type": "string"},
                    "details": {"type": "string"},
                },
            },
        },
        "next_focus": {"type": "array", "items": _P_ITEM, "description": "What to focus on next"},
    },
}

PERIOD_INSTRUCTIONS = """You analyse a working period ({label}) of user {name} ({email}).
Below are DETERMINISTICALLY computed per-day totals, work items (PRs, issues, Jira issues) with
the days they were touched, statuses and links, meeting series, loose ends and the headlines of the daily summaries.

Rules:
- Write all text in {language}. Be short and concrete. Do not invent anything: use only what is in the data.
- Take all numbers from the data as they are, do not recompute them. Days without data mean "no data", not zero.
- evidence: only item keys from the data (gh:…, bb:…, jira:…, meeting:…) or dates YYYY-MM-DD.
- "Done" = merged/closed by status, or clearly stated in the daily summaries. An open PR is not a result.
- act = my actions, view = views in the browser, ctx = activity by others. An item with only view
  is reading, not working on it.
- trends: compare days inside the period, and averages with the previous period (delta_pct) if there is one.
- stuck: my open PRs and issues with idle_days ≥ 2, long lifetime_days without closing.
- Usual working hours: {usual_hours}; mention only deviations from them. A working day may
  end after midnight (hours > 24 in window are the night of the next calendar day).
- insights: area=work is about the work; if there is ai_usage, add 1–3 items with area=ai: highlights/lowlights
  of AI agent efficiency, only from its numbers (weighted: weighted tokens ≈ cost in
  input tokens; by_activity: what the cost went to; by_project; subagents; signals: how many times
  in the period: cache_rebuild, big_context, big_result, repeat_*, compaction, no_outcome; top_sessions:
  the most expensive sessions and their result). Put the ai_weighted/ai_cache_hit trend in trends if it is clear.
"""


def build_period_input(p: dict[str, Any], limit: int) -> str:
    def item(x: dict[str, Any]) -> dict[str, Any]:
        return {k: x.get(k) for k in ("key", "title", "status", "author", "my_item", "act", "view", "agent", "ctx",
                                      "days_active", "first_date", "last_date", "lifetime_days", "idle_days")} | {
            "days": sorted(d for d, c in x["days"].items() if c["act"] or c["view"]),
            "links": [lk["key"] for lk in x["links"][:4]]}

    data = {
        "period": {k: p[k] for k in ("label", "start", "end", "days_with_data", "worked_days", "prev", "pr_split")},
        "totals": p["totals"],
        "days": [{"date": d["date"], "weekday": d["weekday"], "has_data": d["has_data"], "window": d["window"],
                  "values": d["values"], "headline": d["headline"]} for d in p["days"]],
        "work_items": [item(x) for x in p["work_items"][:60]],
        "my_open_prs": [x["key"] for x in p["tails"]["my_open_prs"]],
        "tickets_open": [x["key"] for x in p["tails"]["tickets_open"]],
        "meetings": [{k: m[k] for k in ("key", "title", "n", "attended", "missed", "unknown", "minutes")}
                     for m in p["meetings"][:20]],
        "repos": [{"key": r["key"], "days_active": r["days_active"], "act": r["act"]} for r in p["repos"][:10]],
    }
    if p.get("ai"):
        data["ai_usage"] = p["ai"] | {"top_sessions": [
            {k: r.get(k) for k in ("date", "title", "weighted", "cache_hit", "peak_ctx", "files", "writes", "links",
                                   "signals", "no_outcome")} for r in p["ai"]["top_sessions"]]}
    text = json.dumps(data, ensure_ascii=False, default=str)
    while len(text) > limit and data["work_items"]:
        data["work_items"] = data["work_items"][: len(data["work_items"]) * 3 // 4]
        text = json.dumps(data, ensure_ascii=False, default=str)
    return text


def summarize_period(p: dict[str, Any], cfg: dict[str, Any], backend: str | None = None) -> dict[str, Any]:
    llm = cfg["llm"]
    backend = backend or llm["backend"]
    data = build_period_input(p, int(llm["max_input_chars"]))
    prompt = PERIOD_INSTRUCTIONS.format(label=p["label"], name=cfg["identity"]["name"], email=cfg["identity"]["email"],
                                        usual_hours=cfg["identity"].get("usual_hours") or "not set",
                                        language=summary_language(cfg))
    if backend == "claude":
        out = run_claude(prompt, data, llm, PERIOD_SCHEMA)
        model = f"{llm['claude_model']} (effort {llm['claude_effort']})"
    elif backend == "codex":
        out = run_codex(prompt, data, llm, PERIOD_SCHEMA)
        model = f"{llm['codex_model']} (effort {llm['codex_effort']})"
    else:
        raise ValueError(f"unknown llm backend {backend}")
    known = {x["key"] for x in p["work_items"]} | {m["key"] for m in p["meetings"]} | {d["date"] for d in p["days"]}
    dropped: list[str] = []
    for section in ("highlights", "trends", "stuck", "next_focus"):
        for it in out.get(section) or []:
            ev = it.get("evidence") or []
            dropped += [i for i in ev if i not in known]
            it["evidence"] = [i for i in ev if i in known]
    out["_meta"] = {"backend": backend, "model": model, "input_chars": len(data), "dropped_evidence": dropped,
                    "input_sha": _sha(data)}
    return out


def _sha(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()[:16]


def period_fingerprint(p: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Same hash as summarize_period stores: a cached summary is valid only for identical input."""
    return _sha(build_period_input(p, int(cfg["llm"]["max_input_chars"])))
