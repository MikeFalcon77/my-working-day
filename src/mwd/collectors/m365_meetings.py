"""Did I actually attend a meeting? Deterministic evidence from Microsoft Teams.

The calendar only says I was invited. For Teams meetings, the meeting chat contains system
events written by Teams itself: callStarted and callEnded; callEnded lists every participant
(by Entra user id) and the call duration. Steps (all arguments come from fetched data):
  1. get_me                    -> my user id
  2. read_resource(event uri)  -> onlineMeeting.joinUrl -> meeting chat thread id, my RSVP
  3. read_resource(chat msgs)  -> callStarted/callEnded inside the meeting's time window
Zoom and other providers expose nothing comparable: attendance stays "unknown".
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, unquote

from ..mcp_gateway import Gateway, ToolCall, claude_server_prefix
from ..models import SourceResult
from ..people import CACHE_DIR
from ..timeutil import parse_ts, to_local_iso

THREAD_RE = re.compile(r"meetup-join/(19(?:%3a|:)meeting_[^/]+?(?:%40|@)thread\.v2)", re.I)
DURATION_RE = re.compile(r"P(?:T)?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?")
WINDOW = timedelta(minutes=30)

ATTENDED, NOT_ATTENDED, UNKNOWN = "attended", "not_attended", "unknown"


def iso_duration_minutes(s: str | None) -> int | None:
    m = DURATION_RE.fullmatch(s or "")
    if not m or not any(m.groups()):
        return None
    h, mi, sec = (float(x) if x else 0.0 for x in m.groups())
    return round(h * 60 + mi + sec / 60)


def thread_from_join_url(url: str | None) -> str | None:
    m = THREAD_RE.search(url or "")
    return unquote(m.group(1)) if m else None


def _objects(payloads: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in payloads:
        if isinstance(p, dict):
            out.append(p)
        elif isinstance(p, list):
            out += [x for x in p if isinstance(x, dict)]
        elif isinstance(p, str):
            try:
                v = json.loads(p)
            except json.JSONDecodeError:
                continue
            out += [v] if isinstance(v, dict) else [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []
    return out


def call_records(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pair callStarted/callEnded system messages by callId."""
    calls: dict[str, dict[str, Any]] = {}
    for m in messages:
        ed = m.get("eventDetail") or {}
        kind = ed.get("@odata.type") or ""
        cid = ed.get("callId")
        if not cid or "call" not in kind:
            continue
        rec = calls.setdefault(cid, {"call_id": cid})
        ts = parse_ts(m.get("createdDateTime"))
        if "callStarted" in kind:
            rec["started"] = ts
        elif "callEnded" in kind:
            rec["ended"] = ts
            rec["duration_min"] = iso_duration_minutes(ed.get("callDuration"))
            rec["participants"] = [
                ((p.get("participant") or {}).get("user") or {}).get("id") for p in ed.get("callParticipants") or []
            ]
            rec["participant_names"] = [
                ((p.get("participant") or {}).get("user") or {}).get("displayName") for p in ed.get("callParticipants") or []
            ]
    for rec in calls.values():  # callEnded alone still gives the start via duration
        if "started" not in rec and rec.get("ended") and rec.get("duration_min") is not None:
            rec["started"] = rec["ended"] - timedelta(minutes=rec["duration_min"])
    return [r for r in calls.values() if r.get("started")]


def attendance_for(sched_start: datetime, sched_end: datetime, calls: list[dict[str, Any]], me: str,
                   now: datetime) -> dict[str, Any]:
    """Pick the call that started within the meeting window and decide attendance."""
    cands = [c for c in calls if sched_start - WINDOW <= c["started"] <= sched_end + WINDOW]
    if not cands:
        if now < sched_end:
            return {"attendance": UNKNOWN, "attendance_reason": "встреча ещё не закончилась"}
        return {"attendance": UNKNOWN, "attendance_reason": "в чате встречи нет записи о звонке"}
    ended = [c for c in cands if "ended" in c]
    if not ended:
        return {"attendance": UNKNOWN, "attendance_reason": "звонок ещё идёт", "call_start": to_local_iso(cands[0]["started"])}
    c = min(ended, key=lambda c: abs((c["started"] - sched_start).total_seconds()))
    present = me in (c.get("participants") or [])
    return {
        "attendance": ATTENDED if present else NOT_ATTENDED,
        "attendance_reason": "есть в участниках звонка Teams" if present else "нет в участниках звонка Teams",
        "call_start": to_local_iso(c["started"]),
        "call_end": to_local_iso(c["ended"]),
        "call_minutes": c.get("duration_min"),
        "call_participants": len(c.get("participants") or []),
    }


def enrich_attendance(res: SourceResult, src: dict[str, Any], cfg: dict[str, Any], gw: Gateway) -> None:
    meetings = [e for e in res.events if e.kind == "meeting"]
    if not meetings:
        return
    prefix = claude_server_prefix(src.get("claude_server", "claude.ai Microsoft 365"))
    read, get_me = prefix + "read_resource", prefix + "get_me"
    raw: dict[str, Any] = {}

    def is_zoom(e) -> bool:
        return "zoom.us" in f"{e.meta.get('location', '')} {e.body}".lower()

    teams_candidates = [e for e in meetings if not is_zoom(e) and e.meta.get("uri")]
    for e in meetings:
        if is_zoom(e):
            e.meta.update(attendance=UNKNOWN, attendance_reason="Zoom: данных о присутствии нет", provider="zoom")

    # Round 1: who am I + event details (join URL, my RSVP).
    calls = [ToolCall(get_me, {})] + [ToolCall(read, {"uri": e.meta["uri"]}) for e in teams_candidates]
    outs = gw.call_many(calls, batch_size=8)
    me_obj = next(iter(_objects(outs[0].payloads)), {}) if outs[0].ok else {}
    me = me_obj.get("id")
    cache = CACHE_DIR / "m365_me.json"
    if me:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"id": me, "mail": me_obj.get("mail")}))
    elif cache.exists():  # my Entra id never changes; a flaky get_me must not drop attendance
        me = json.loads(cache.read_text()).get("id")
        res.warnings.append(f"attendance: get_me failed ({outs[0].error}); used cached user id")
    if not me:
        res.warnings.append(f"attendance NOT checked: get_me failed ({outs[0].error})")
        res.status = "partial"
        for e in meetings:
            e.meta.setdefault("attendance", UNKNOWN)
            e.meta.setdefault("attendance_reason", "проверка присутствия не выполнена (ошибка get_me)")
        return
    threads: dict[str, list] = {}
    for e, out in zip(teams_candidates, outs[1:]):
        detail = next(iter(_objects(out.payloads)), {}) if out.ok else {}
        if not detail:
            e.meta.update(attendance=UNKNOWN, attendance_reason=f"не удалось прочитать событие: {out.error}")
            continue
        mine = [a for a in detail.get("attendees") or [] if (a.get("address") or "").lower() == cfg["identity"]["email"].lower()]
        if mine:
            e.meta["my_response"] = mine[0].get("responseStatus")
        if detail.get("isOrganizer") or e.meta.get("isOrganizer"):
            e.meta["my_response"] = "organizer"
        thread = thread_from_join_url((detail.get("onlineMeeting") or {}).get("joinUrl"))
        if detail.get("meetingTranscriptUrl"):
            e.meta["transcript_uri"] = detail["meetingTranscriptUrl"]
        if not thread:
            e.meta.update(attendance=UNKNOWN, attendance_reason="не Teams-встреча (нет joinUrl)", provider="other")
            continue
        e.meta["provider"] = "teams"
        threads.setdefault(thread, []).append(e)

    # Round 2: meeting chat histories (one per thread; recurring series share a thread).
    keys = sorted(threads)
    outs = gw.call_many([ToolCall(read, {"uri": f"teams:///chats/{quote(t, safe='')}/messages"}) for t in keys], batch_size=2)
    now = datetime.now().astimezone()
    for t, out in zip(keys, outs):
        if not out.ok:
            for e in threads[t]:
                e.meta.update(attendance=UNKNOWN, attendance_reason=f"чат встречи недоступен: {out.error}")
            continue
        recs = call_records(_objects(out.payloads))
        raw[t] = [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()} for r in recs]
        for e in threads[t]:
            e.meta.update(attendance_for(datetime.fromisoformat(e.ts), datetime.fromisoformat(e.end or e.ts), recs, me, now))
    res.raw["attendance"] = {"me": me, "calls_by_thread": raw}
    counts: dict[str, int] = {}
    for e in meetings:
        counts[e.meta.get("attendance", UNKNOWN)] = counts.get(e.meta.get("attendance", UNKNOWN), 0) + 1
    res.warnings.append("attendance: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
