"""Microsoft 365 (Outlook mail and calendar, Teams chats) through the claude.ai connector.

Collected by the config-driven MCP collector ([sources.m365] calls in default_config.toml), then
enriched by m365_teams.py (chat backfill, broadcasts, invitations) and m365_meetings.py (attendance).
One connection, three classes: Mail, Calendar, Messenger.
"""

from __future__ import annotations

import re
from typing import Any

from ..models import Event
from ..sources.provider import EntityType, Provider
from .mcp_source import make_collector


def _automated_senders(cfg: dict[str, Any]) -> None:
    """personal.yaml mail.automated_senders -> notification rule of the mail_to_me call."""
    m365 = cfg["sources"].get("m365", {})
    senders = m365.pop("_automated_senders", None)
    if senders:
        for call in m365.get("calls", []):
            if call.get("id") == "mail_to_me":
                extra = "|".join(re.escape(s) for s in senders)
                call.setdefault("reclassify", []).insert(0, {
                    "field": "sender", "match": f"(?i)({extra})", "kind": "mail_notification", "context_only": True})


def _enrich(res: Any, src: dict[str, Any], cfg: dict[str, Any], gw: Any, day: Any) -> None:
    """After the MCP calls: my Teams messages search missed, broadcasts, invitations, meeting attendance."""
    from .m365_meetings import enrich_attendance
    from .m365_teams import backfill_my_messages, classify_broadcasts, classify_invites

    if src.get("chat_backfill", True):
        try:
            backfill_my_messages(res, src, cfg, gw, day)
        except Exception as e:  # noqa: BLE001
            res.warnings.append(f"chat backfill failed: {type(e).__name__}: {e}")
            res.status = "partial"
    classify_broadcasts(res, src)
    classify_invites(res)
    if src.get("attendance", True):
        try:
            enrich_attendance(res, src, cfg, gw)
        except Exception as e:  # noqa: BLE001 - attendance is best-effort enrichment
            res.warnings.append(f"attendance NOT checked: {type(e).__name__}: {e}")
            res.status = "partial"


def _subject(e: Event, acc: Any) -> None:
    if e.meta.get("chatId"):
        acc.add(f"teams:{e.meta['chatId']}", "teams_chat", "", role="subject")


PROVIDER = Provider(
    name="m365", label="Teams / Outlook", collect=make_collector("m365", post=_enrich), order=10,
    kinds=["meeting", "mail_sent", "mail_calendar_reply", "mail_received", "mail_notification", "mail_invite",
           "msg_sent", "msg_received", "msg_broadcast"],
    personal_keys={
        "teams.extra_chats": ("sources", "m365", "extra_chats"),
        "teams.broadcast_reply_window_h": ("sources", "m365", "broadcast_reply_window_h"),
        "teams.registry_days": ("sources", "m365", "registry_days"),
        "mail.automated_senders": ("sources", "m365", "_automated_senders"),
    },
    configure_personal=_automated_senders,
    claude_ai_connector="Microsoft 365",
    entity_types={"teams_chat": EntityType("teams", "chat", "Teams chat", "Teams")},
    subject=_subject,
    init_question="Teams/Outlook (Microsoft 365 connector in claude.ai)", init_default=True,
    init_sections={"teams": {"extra_chats": [], "broadcast_reply_window_h": 3}, "mail": {"automated_senders": []}},
)
