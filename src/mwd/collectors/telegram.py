"""Telegram messages I sent today (Telethon user client).

First run is interactive (phone + code) — do it once via `mwd telegram-login`.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from ..models import Event, SourceResult, clip, stable_id
from ..people import match_person, project_people
from ..timeutil import Day, to_local_iso


def _client(src: dict[str, Any]):
    try:
        from telethon import TelegramClient
    except ImportError as e:
        raise RuntimeError("telethon not installed: `uv sync --extra telegram`") from e
    api_id = os.environ.get("MWD_TELEGRAM_API_ID")
    api_hash = os.environ.get("MWD_TELEGRAM_API_HASH")
    if not api_id or not api_hash:
        raise RuntimeError("set MWD_TELEGRAM_API_ID / MWD_TELEGRAM_API_HASH (see .env.example)")
    session = Path(src["session_file"]).expanduser()
    session.parent.mkdir(parents=True, exist_ok=True)
    return TelegramClient(str(session), int(api_id), api_hash)


def login(src: dict[str, Any]) -> None:
    """Interactive one-time login: phone number, code sent to Telegram, 2FA password if enabled."""

    async def run() -> None:
        client = _client(src)
        await client.start()  # prompts on stdin for phone / code / password
        try:
            me = await client.get_me()
            print(f"OK: signed in as {me.first_name or ''} (@{me.username}). Session: {src['session_file']}.session")
        finally:
            await client.disconnect()

    asyncio.run(run())
    session = Path(src["session_file"]).expanduser().with_suffix(".session")
    if session.exists():
        session.chmod(0o600)  # the session grants full access to the account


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

    def decide(self, dialog) -> tuple[bool, str]:
        title = dialog.name or str(dialog.id)
        if title.casefold() in self.excluded or str(dialog.id) in self.excluded:
            return False, "exclude_chats"
        if not self.allowlist:
            return True, "all chats mode"
        if not dialog.is_user:
            ok = title.casefold() in self.groups
            return ok, "include_groups" if ok else "group not in include_groups"
        ent = dialog.entity
        if getattr(ent, "bot", False):
            return False, "bot"
        username = getattr(ent, "username", None)
        names = {title.casefold(), (username or "").casefold()}
        if names & self.people_explicit:
            return True, "include_people"
        m = match_person(getattr(ent, "first_name", None), getattr(ent, "last_name", None), username, title, self.people)
        return (True, f"project person: {m[1]}") if m else (False, "not a project person")


async def _collect(day: Day, src: dict[str, Any]) -> SourceResult:
    res = SourceResult("telegram", raw={"dialogs_seen": 0, "included": {}, "skipped": 0})
    include_incoming = bool(src.get("include_incoming"))
    policy = ChatPolicy(src)
    client = _client(src)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("not logged in — run `mwd telegram-login` once")
        async for dialog in client.iter_dialogs():
            if dialog.date and dialog.date < day.start:
                if dialog.pinned:
                    continue  # pinned chats come first regardless of activity
                break  # the rest is ordered by last activity
            res.raw["dialogs_seen"] += 1
            ok, reason = policy.decide(dialog)
            if not ok:
                res.raw["skipped"] += 1  # names of skipped (personal) chats are deliberately not stored
                continue
            title = dialog.name or str(dialog.id)
            todays = []
            async for msg in client.iter_messages(dialog, offset_date=day.end, limit=int(src.get("max_messages_per_chat", 2000))):
                if msg.date < day.start:
                    break
                todays.append(msg)
            if not any(m.out for m in todays):
                continue  # only chats where I actually wrote something that day
            res.raw["included"][title] = reason
            for msg in todays:
                if not (msg.out or include_incoming):
                    continue
                text = msg.message or ("[media]" if msg.media else "")
                res.events.append(Event(
                    id=stable_id("telegram", dialog.id, msg.id),
                    source="telegram",
                    kind="tg_sent" if msg.out else "tg_received",
                    ts=to_local_iso(msg.date),
                    title=f"{title}: {clip(text, 100)}",
                    body=clip(text, 600),
                    actor="me" if msg.out else None,
                    meta={"chat": title, "chat_id": dialog.id, "is_group": not dialog.is_user, "included_because": reason},
                ))
    finally:
        await client.disconnect()
    if policy.allowlist:
        res.warnings.append(f"allowlist: {len(res.raw['included'])} chats included, {res.raw['skipped']} skipped")
    return res


async def _preview(src: dict[str, Any], days: int) -> list[tuple[bool, str, str, str]]:
    from datetime import datetime, timedelta, timezone

    policy = ChatPolicy(src)
    since = datetime.now(timezone.utc) - timedelta(days=days)
    out = []
    client = _client(src)
    await client.connect()
    try:
        async for dialog in client.iter_dialogs():
            if dialog.date and dialog.date < since:
                if dialog.pinned:
                    continue
                break
            ok, reason = policy.decide(dialog)
            kind = "user" if dialog.is_user else "group"
            out.append((ok, kind, dialog.name or str(dialog.id), reason))
    finally:
        await client.disconnect()
    return out


def preview(src: dict[str, Any], days: int) -> list[tuple[bool, str, str, str]]:
    return asyncio.run(_preview(src, days))


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    return asyncio.run(_collect(day, src))
