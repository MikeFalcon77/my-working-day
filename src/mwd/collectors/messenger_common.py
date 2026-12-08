"""Shared logic of Messenger-class collectors (Telegram, Teams chats, Zulip, …).

  ChatPolicy           which chats count (allowlist of groups / project people, or all but excluded)
  classify_broadcasts  announcements to everyone that I did not reply to -> msg_broadcast (context)
  message_event        one msg_sent / msg_received event in the class shape (meta.chat_id / chat)
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from ..models import Event, SourceResult, clip, stable_id
from ..people import match_person, project_people
from ..timeutil import to_local_iso


class ChatPolicy:
    """Which chats count. Allowlist mode when include_groups / people_* are configured:
    only listed groups + 1:1 chats with project people (see mwd.people); everything else is skipped
    before any message is downloaded. Otherwise: every chat except exclude_chats."""

    def __init__(self, src: dict[str, Any]):
        self.excluded = {str(x).casefold() for x in src.get("exclude_chats", [])}
        self.groups = {str(x).casefold() for x in src.get("include_groups", [])}
        self.people_explicit = {str(x).casefold().lstrip("@") for x in src.get("include_people", [])}
        repos, local = src.get("people_from_repos", []), src.get("people_local_repos", [])
        self.allowlist = bool(self.groups or self.people_explicit or repos or local)
        self.people = project_people(repos, local) if (repos or local) else []

    def decide(self, title: str, chat_id: Any, is_group: bool, *, is_bot: bool = False, first: str | None = None,
               last: str | None = None, username: str | None = None) -> tuple[bool, str]:
        if title.casefold() in self.excluded or str(chat_id) in self.excluded:
            return False, "exclude_chats"
        if not self.allowlist:
            return True, "all chats mode"
        if is_group:
            ok = title.casefold() in self.groups
            return ok, "include_groups" if ok else "group not in include_groups"
        if is_bot:
            return False, "bot"
        names = {title.casefold(), (username or "").casefold()}
        if names & self.people_explicit:
            return True, "include_people"
        m = match_person(first, last, username, title, self.people)
        return (True, f"project person: {m[1]}") if m else (False, "not a project person")


def chat_of(e: Event) -> str:
    """The chat of a message event: meta.chat_id (class contract) or Teams' chatId."""
    return str(e.meta.get("chat_id") or e.meta.get("chatId") or "")


def is_broadcast(text: str, meta: dict[str, Any], patterns: list[str]) -> bool:
    return bool(meta.get("channelUri")) or any(re.search(p, text, re.I) for p in patterns)


def classify_broadcasts(res: SourceResult, src: dict[str, Any], label: str = "") -> None:
    """Broadcasts (@everyone / "colleagues, …" / channel posts) are not my time unless I replied in that chat
    within broadcast_reply_window_h: unreplied ones become msg_broadcast (context)."""
    patterns = src.get("broadcast_patterns") or []
    if not patterns:
        return
    window = timedelta(hours=float(src.get("broadcast_reply_window_h", 3)))
    my_ts_by_chat: dict[str, list[str]] = {}
    for e in res.events:
        if e.kind == "msg_sent" and chat_of(e):
            my_ts_by_chat.setdefault(chat_of(e), []).append(e.ts)
    replied = ignored = 0
    for e in res.events:
        if e.kind != "msg_received" or not is_broadcast(f"{e.title} {e.body}", e.meta, patterns):
            continue
        limit = (datetime.fromisoformat(e.ts) + window).isoformat()
        mine_after = [t for t in my_ts_by_chat.get(chat_of(e), []) if e.ts < t <= limit]
        if mine_after:
            e.meta["broadcast"] = "replied"  # I engaged: a normal conversation, counts as my time
            e.meta["my_reply_at"] = min(mine_after)
            replied += 1
        else:
            e.kind = "msg_broadcast"
            e.meta["broadcast"] = "ignored"
            e.meta["context_only"] = True
            ignored += 1
    for e in res.events:  # my own messages in broadcast threads are mine: mark for the summary
        if e.kind == "msg_sent" and is_broadcast(f"{e.title} {e.body}", e.meta, patterns):
            e.meta["broadcast"] = "mine"
    if replied or ignored:
        res.warnings.append(f"{label + ' ' if label else ''}broadcasts: {ignored} without my reply (separate slot), "
                            f"{replied} replied")


def message_event(source: str, chat_id: Any, msg_id: Any, ts: datetime, text: str, mine: bool, chat: str,
                  url: str | None = None, actor: str | None = None, **meta: Any) -> Event:
    """A chat message in the Messenger class shape: title "<chat>: <text>", meta.chat_id / chat."""
    return Event(
        id=stable_id(source, chat_id, msg_id), source=source, kind="msg_sent" if mine else "msg_received",
        ts=to_local_iso(ts), title=f"{chat}: {clip(text, 100)}", body=clip(text, 600), url=url,
        actor="me" if mine else actor, meta={"chat": chat, "chat_id": chat_id, **meta},
    )
