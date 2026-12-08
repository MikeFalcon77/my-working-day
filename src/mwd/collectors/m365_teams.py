"""Microsoft 365 post-processing: Teams broadcasts (messenger_common), meeting invitations, chat backfill."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from ..models import SourceResult
from .messenger_common import classify_broadcasts as _classify_broadcasts



def classify_broadcasts(res: SourceResult, src: dict[str, Any]) -> None:
    _classify_broadcasts(res, src, label="teams")


def _norm_subject(s: str) -> str:
    # "ответ"/"пересл" are the Russian Teams/Outlook reply/forward prefixes (real data, keep).
    s = re.sub(r"^\s*((re|fw|fwd|ответ|пересл)\s*:\s*)+", "", s or "", flags=re.I)
    return re.sub(r"\W+", " ", s).strip().lower()


def classify_invites(res: SourceResult) -> None:
    """Mail from a meeting's organizer with that meeting's subject is the invitation, not correspondence."""
    meetings = [(_norm_subject(e.title), (e.actor or "").lower()) for e in res.events if e.kind == "meeting"]
    n = 0
    for e in res.events:
        subj, who = _norm_subject(e.title), (e.actor or "").lower()
        # same organizer + same (or near-identical: typo fixed in an update) subject
        if e.kind == "mail_received" and any(who == o and SequenceMatcher(None, subj, m).ratio() >= 0.9 for m, o in meetings):
            e.kind = "mail_invite"
            e.meta["context_only"] = True
            n += 1
    if n:
        res.warnings.append(f"{n} mail(s) recognised as meeting invitations")


TAG_RE = re.compile(r"<[^>]+>")
CHAT_IN_LINK_RE = re.compile(r"(19(?::|%3a)[^/?#\s]+?(?:@|%40)(?:thread\.v2|thread\.tacv2|thread\.skype|unq\.gbl\.spaces))", re.I)


def chat_id_from(value: str) -> str | None:
    """Accept a raw chat id (19:...@thread.v2) or a Teams link copied from the chat."""
    from urllib.parse import unquote

    m = CHAT_IN_LINK_RE.search(value)
    return unquote(m.group(1)) if m else None


def backfill_my_messages(res: SourceResult, src: dict[str, Any], cfg: dict[str, Any], gw, day) -> None:
    """Graph search misses messages. Read history of known chats directly and add my messages of the day.

    Known chats: seen today + chats where I wrote in the last `registry_days` (local registry) +
    `extra_chats` from config (ids or Teams links). All arguments derive from data/config.
    """
    import json
    from datetime import timedelta
    from urllib.parse import quote

    from ..mcp_gateway import ToolCall, claude_server_prefix, objects_of
    from ..models import Event, clip, stable_id
    from ..people import CACHE_DIR
    from ..timeutil import parse_ts, to_local_iso

    me = cfg["identity"]["name"].lower()
    reg_path = CACHE_DIR / "teams_chats.json"
    registry: dict[str, str] = json.loads(reg_path.read_text()) if reg_path.exists() else {}
    if not registry:  # first run: seed from already collected days
        from pathlib import Path

        for f in sorted(Path(cfg["output"]["data_dir"]).expanduser().glob("*/sources/m365.json")):
            try:
                for e in json.loads(f.read_text()).get("events", []):
                    c = (e.get("meta") or {}).get("chatId")
                    if c and e.get("kind") == "msg_sent":
                        registry[c] = max(registry.get(c, ""), f.parent.parent.name)
            except (OSError, ValueError):
                continue
    keep_after = (day.start - timedelta(days=int(src.get("registry_days", 14)))).date().isoformat()
    today_chats = {e.meta.get("chatId") for e in res.events if e.meta.get("chatId")}
    for e in res.events:  # chats where I wrote today -> registry
        if e.kind == "msg_sent" and e.meta.get("chatId"):
            registry[e.meta["chatId"]] = max(registry.get(e.meta["chatId"], ""), day.iso)
    extra = {c for c in (chat_id_from(x) for x in src.get("extra_chats", [])) if c}
    chats = sorted(today_chats | {c for c, d in registry.items() if d >= keep_after} | extra)
    if not chats:
        return
    read = claude_server_prefix(src.get("claude_server", "claude.ai Microsoft 365")) + "read_resource"
    outs = gw.call_many([ToolCall(read, {"uri": f"teams:///chats/{quote(c, safe='')}/messages"}) for c in chats], batch_size=2)
    have = {str(e.meta.get("id")) for e in res.events if e.kind == "msg_sent"}
    added, failed = 0, 0
    for chat, out in zip(chats, outs):
        if not out.ok:
            failed += 1
            continue
        for m in objects_of(out.payloads):
            ts = parse_ts(m.get("createdDateTime"))
            frm = m.get("from")
            who = (frm.get("displayName") if isinstance(frm, dict) else frm) or ""
            if not day.contains(ts) or who.lower() != me or m.get("messageType", "message") != "message":
                continue
            if str(m.get("id")) in have:
                continue
            text = TAG_RE.sub(" ", m.get("bodyPreview") or m.get("summary") or "").strip()
            res.events.append(Event(
                id=stable_id("m365", "teams_sent", m.get("id")), source="m365", kind="msg_sent",
                ts=to_local_iso(ts), title=clip(text or "(no text)", 200), body=clip(text, 600),
                url=m.get("webUrl"), actor=who, meta={"chatId": chat, "id": m.get("id"), "call": "chat_backfill"},
            ))
            have.add(str(m.get("id")))
            registry[chat] = max(registry.get(chat, ""), day.iso)
            added += 1
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    reg_path.write_text(json.dumps({c: d for c, d in registry.items() if d >= keep_after}, indent=1))
    res.warnings.append(f"chat backfill: {len(chats)} chats read, +{added} of my messages missed by search"
                        + (f", {failed} chats unreadable" if failed else ""))
