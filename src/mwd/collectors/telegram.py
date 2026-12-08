"""Telegram messages I sent today (Telethon user client).

First run is interactive (phone + code) — do it once via `mwd telegram-login`.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from ..models import SourceResult
from ..timeutil import Day
from .messenger_common import ChatPolicy, message_event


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


def _decide(policy: ChatPolicy, dialog: Any) -> tuple[bool, str]:
    ent = dialog.entity
    return policy.decide(dialog.name or str(dialog.id), dialog.id, not dialog.is_user,
                         is_bot=bool(getattr(ent, "bot", False)), first=getattr(ent, "first_name", None),
                         last=getattr(ent, "last_name", None), username=getattr(ent, "username", None))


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
            ok, reason = _decide(policy, dialog)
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
                res.events.append(message_event("telegram", dialog.id, msg.id, msg.date, text, bool(msg.out), title,
                                                is_group=not dialog.is_user, included_because=reason))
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
            ok, reason = _decide(policy, dialog)
            kind = "user" if dialog.is_user else "group"
            out.append((ok, kind, dialog.name or str(dialog.id), reason))
    finally:
        await client.disconnect()
    return out


def preview(src: dict[str, Any], days: int) -> list[tuple[bool, str, str, str]]:
    return asyncio.run(_preview(src, days))


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    return asyncio.run(_collect(day, src))


# ------------------------------------------------------------------ provider
from ..sources.provider import EntityType, Provider  # noqa: E402

HOWTO = "\n".join([
    "1) https://my.telegram.org → sign in with your phone number → \"API development tools\"",
    "2) create an app (any App title/Short name, Platform: Desktop) → copy api_id and api_hash",
    "3) in ~/.config/mwd/.env: MWD_TELEGRAM_API_ID=…  MWD_TELEGRAM_API_HASH=…",
    "4) mwd telegram-login   (in a normal terminal; the login code comes in Telegram)",
    "5) in personal.yaml: sources.telegram: true and a list of allowed chats (telegram.include_groups …)",
])


async def _whoami(src: dict[str, Any]) -> str | None:
    client = _client(src)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return None
        me = await client.get_me()
        return f"{me.first_name or ''} (@{me.username})".strip() if me else "?"
    finally:
        await client.disconnect()


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import FAIL, OFF, OK, WARN, Check

    if not src.get("enabled"):
        return Check("telegram", "Telegram", OFF, "off", HOWTO)
    try:
        import telethon  # noqa: F401
    except ImportError:
        return Check("telegram", "Telegram", FAIL, "telethon not installed", "reinstall with the extra: uv tool install --force 'mwd[telegram] @ <whl>'")
    if not (os.environ.get("MWD_TELEGRAM_API_ID") and os.environ.get("MWD_TELEGRAM_API_HASH")):
        return Check("telegram", "Telegram", FAIL, "no api_id/api_hash", HOWTO)
    session = Path(src["session_file"]).expanduser().with_suffix(".session")
    if not session.exists():
        return Check("telegram", "Telegram", FAIL, "not signed in", "mwd telegram-login")
    # The file appears as soon as login starts; only Telegram can say whether it completed.
    try:
        who = asyncio.run(asyncio.wait_for(_whoami(src), 20))
    except Exception as e:  # noqa: BLE001
        return Check("telegram", "Telegram", WARN, f"could not check the session: {type(e).__name__}: {e}")
    if not who:
        return Check("telegram", "Telegram", FAIL, "session file exists, but sign-in is not finished",
                     "mwd telegram-login — enter your phone, the code from Telegram and the 2FA password (if on)")
    mode = "all chats"
    if src.get("include_groups") or src.get("include_people") or src.get("people_from_repos") or src.get("people_local_repos"):
        parts = [f"groups: {', '.join(src.get('include_groups', []))}" if src.get("include_groups") else "",
                 f"people from {', '.join(src.get('people_from_repos', []) + src.get('people_local_repos', []))}"
                 if (src.get("people_from_repos") or src.get("people_local_repos")) else ""]
        mode = "allow list — " + "; ".join(p for p in parts if p)
    return Check("telegram", "Telegram", OK, f"signed in as {who} · {mode}", "check which chats are included: mwd telegram-chats")


def cmd_chats(args: Any, cfg: dict[str, Any]) -> int:
    rows = preview(cfg["sources"]["telegram"], args.days)
    for ok, kind, title, reason in rows:
        print(f"  {'✅' if ok else '·'} {kind:<5} {title[:40]:<40} {reason}")
    print(f"  included {sum(r[0] for r in rows)} of {len(rows)} chats with activity in the last {args.days} day(s)")
    return 0


def cmd_login(args: Any, cfg: dict[str, Any]) -> int:
    login(cfg["sources"]["telegram"])
    return 0


def _commands(sub: Any) -> None:
    tc = sub.add_parser("telegram-chats", help="preview which Telegram chats the allowlist includes and why")
    tc.add_argument("--days", type=int, default=7)
    tc.set_defaults(fn=cmd_chats)
    tl = sub.add_parser("telegram-login", help="interactive one-time Telegram login")
    tl.set_defaults(fn=cmd_login)


def _init_details(ask: Any, yes: Any) -> tuple[dict[str, Any], list[str]]:
    from ..setup_wizard import _list

    section = {
        "include_groups": _list(ask("  Telegram: groups to include (exact names, comma-separated)", "")),
        "people_from_repos": _list(ask("  Telegram: \"project people\" — GitHub org/repo (comma-separated)", "")),
        "include_people": [], "exclude_chats": [], "people_local_repos": [], "include_incoming": False,
    }
    return section, ["MWD_TELEGRAM_API_ID", "MWD_TELEGRAM_API_HASH"]


PROVIDER = Provider(
    name="telegram", label="Telegram", collect=collect, order=90,
    kinds=["msg_sent", "msg_received"],
    personal_keys={f"telegram.{k}": ("sources", "telegram", k) for k in (
        "include_groups", "include_people", "exclude_chats", "people_from_repos", "people_local_repos",
        "include_incoming")},
    check=_check, check_when_off=True,
    entity_types={"tg_chat": EntityType("tg", "chat", "Telegram chat", "Telegram")},
    commands=_commands,  # entity: the chat (meta.chat_id / chat), messenger class default
    init_question="Telegram (needs api_id/api_hash from my.telegram.org)", init_default=False,
    init_details=_init_details,
    init_hint="Telegram: put api_id/api_hash in {env}, then run: mwd telegram-login",
    init_sections={"telegram": {"include_groups": [], "include_people": [], "exclude_chats": [],
                                "people_from_repos": [], "people_local_repos": [], "include_incoming": False}},
)
