"""Zulip messages I sent that day (and, optionally, the rest of those conversations), through the official
`zulip` package (python-zulip-api). Class: Messenger — events via messenger_common.

  1. GET /api/v1/users/me: my user_id (the `sender` narrow takes an id; "me" is not an operand).
  2. GET /api/v1/messages, narrow sender:<my id>: my messages of the day. Servers with feature level 445
     (Zulip 12) start at anchor=date; older ones page back from anchor=newest.
  3. include_incoming: the same day window for each conversation where I wrote (channel + topic / DM).
Chats: a channel (chat_id = channel id, topic in meta) or a DM group (chat_id = dm:<ids>), filtered by
ChatPolicy (include_groups = channel names, include_people, exclude_chats).
Auth: a zuliprc file (Zulip: Personal settings → Account & privacy → API key → Download zuliprc), by default
~/.zuliprc; the package also reads ZULIP_EMAIL / ZULIP_API_KEY / ZULIP_SITE.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from ..models import SourceResult
from ..sources.provider import EntityType, Provider
from ..timeutil import Day
from .messenger_common import ChatPolicy, classify_broadcasts, message_event


INSTALL = "the zulip package is missing: reinstall mwd with packaging/install.sh (or: uv sync --extra zulip)"


class ZulipError(Exception):
    def __init__(self, msg: str, code: str | None = None):
        super().__init__(msg)
        self.code = code


def _client(src: dict[str, Any]) -> Any:
    """zulip.Client from the zuliprc (src.zuliprc, default ~/.zuliprc). Construction already asks the server."""
    try:
        import zulip
    except ImportError as e:
        raise ZulipError(INSTALL) from e
    from pathlib import Path

    rc = str(Path(src.get("zuliprc") or "~/.zuliprc").expanduser())
    try:
        return zulip.Client(config_file=rc, client="mwd")
    except Exception as e:  # noqa: BLE001 - ConfigNotFoundError, network errors, a broken zuliprc (configparser)
        raise ZulipError(f"{type(e).__name__}: {e}") from e


class ZulipSource:
    """The calls mwd makes, over a zulip.Client; API errors come back as {"result": "error"} and raise here."""

    def __init__(self, client: Any, timeout: float = 60):
        self.client = client
        self.timeout = timeout
        self._me: dict[str, Any] | None = None

    @property
    def site(self) -> str:
        return str(getattr(self.client, "base_url", "") or "").rstrip("/").removesuffix("/api")

    def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            d = self.client.call_endpoint(url=url, method="GET", request=params or {}, timeout=self.timeout)
        except Exception as e:  # noqa: BLE001 - UnrecoverableNetworkError, requests errors
            raise ZulipError(f"{url}: {type(e).__name__}: {e}") from e
        if not isinstance(d, dict) or d.get("result") != "success":
            d = d if isinstance(d, dict) else {}
            raise ZulipError(f"{url}: {d.get('msg') or d.get('result') or 'no answer'}", d.get("code"))
        return d

    def me(self) -> dict[str, Any]:
        if self._me is None:
            d = self.get("users/me")
            self._me = {"id": d.get("user_id"), "name": d.get("full_name"), "email": d.get("email")}
        return self._me

    _date_anchor: bool | None = None  # None: not tried yet

    def day_messages(self, narrow: list[dict[str, Any]], day: Day, batch: int = 1000,
                     max_pages: int = 10) -> tuple[list[dict[str, Any]], bool]:
        """Messages matching the narrow sent within the day, oldest first. -> (messages, complete)."""
        base = {"narrow": narrow, "apply_markdown": False, "client_gravatar": False}  # the client JSON-encodes
        start, end = day.start.timestamp(), day.end.timestamp()
        if self._date_anchor is not False:
            try:
                got = self._forward(base, day, batch, max_pages)
                self._date_anchor = True
                return got
            except ZulipError as e:
                if self._date_anchor or e.code not in (None, "BAD_REQUEST"):  # no anchor=date before Zulip 12
                    raise
                self._date_anchor = False
        out: list[dict[str, Any]] = []
        params: dict[str, Any] = {**base, "anchor": "newest", "num_before": batch, "num_after": 0}
        for _ in range(max_pages):
            d = self.get("messages", params)
            msgs = d.get("messages") or []
            out += [m for m in msgs if start <= m.get("timestamp", 0) < end]
            if not msgs or d.get("found_oldest") or min(m.get("timestamp", 0) for m in msgs) < start:
                return _uniq(out), True
            params.update(anchor=min(m["id"] for m in msgs), include_anchor=False)
        return _uniq(out), False

    def _forward(self, base: dict[str, Any], day: Day, batch: int, max_pages: int) -> tuple[list[dict[str, Any]], bool]:
        start, end = day.start.timestamp(), day.end.timestamp()
        anchor_date = day.start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        params: dict[str, Any] = {**base, "anchor": "date", "anchor_date": anchor_date, "num_before": 0,
                                  "num_after": batch}
        out: list[dict[str, Any]] = []
        for _ in range(max_pages):
            d = self.get("messages", params)
            msgs = d.get("messages") or []
            out += [m for m in msgs if start <= m.get("timestamp", 0) < end]
            if not msgs or d.get("found_newest") or max(m.get("timestamp", 0) for m in msgs) >= end:
                return _uniq(out), True
            params.update(anchor=max(m["id"] for m in msgs), include_anchor=False)
        return _uniq(out), False


def _uniq(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """By id, oldest first: servers before Zulip 6.0 ignore include_anchor and send the anchor again."""
    return sorted({m["id"]: m for m in msgs}.values(), key=lambda m: m["id"])


def _enc(s: str) -> str:
    """Zulip URL operand encoding: URL-encode, then "." for "%" (and "." itself as .2E)."""
    return quote(str(s), safe="").replace(".", "%2E").replace("(", "%28").replace(")", "%29").replace("%", ".")


def _conversation(m: dict[str, Any], me: Any) -> dict[str, Any]:
    if m.get("type") == "stream":
        sid, name, topic = m.get("stream_id"), str(m.get("display_recipient") or ""), m.get("subject") or ""
        return {"key": ("stream", sid, topic), "chat_id": sid, "chat": f"#{name}", "title": name, "group": True,
                "topic": topic, "narrow": [{"operator": "stream", "operand": sid}, {"operator": "topic", "operand": topic}],
                "link": f"channel/{sid}-{_enc(name)}/topic/{_enc(topic)}"}
    others = [u for u in m.get("display_recipient") or [] if isinstance(u, dict) and u.get("id") != me]
    ids = sorted(u.get("id") for u in others)
    names = ", ".join(u.get("full_name") or u.get("email") or "?" for u in others) or "(me)"
    return {"key": ("dm", tuple(ids)), "chat_id": "dm:" + ",".join(map(str, ids)), "chat": names, "title": names,
            "group": len(others) > 1, "topic": None, "people": others,
            "narrow": [{"operator": "dm", "operand": ids or [me]}], "link": "dm/" + ",".join(map(str, ids or [me]))}


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("zulip", raw={"conversations": 0, "included": {}, "skipped": 0})
    batch, pages = int(src.get("batch", 1000)), int(src.get("max_pages", 10))
    policy = ChatPolicy(src)
    try:
        api = ZulipSource(_client(src), float(src.get("timeout_s", 60)))
        me = api.me()["id"]
        base = api.site
        mine, complete = api.day_messages([{"operator": "sender", "operand": me}], day, batch, pages)
        convs: dict[Any, dict[str, Any]] = {}
        for m in mine:
            c = convs.setdefault(_conversation(m, me)["key"], _conversation(m, me))
            c.setdefault("messages", []).append(m)
        res.raw["conversations"] = len(convs)
        included = []
        for c in convs.values():
            people = c.get("people") or [{}]
            full = str(people[0].get("full_name") or "")
            first, _, last = full.partition(" ")
            ok, reason = policy.decide(c["title"], c["chat_id"], c["group"], first=first or None, last=last or None,
                                       username=str(people[0].get("email") or "").split("@")[0] or None)
            if not ok:
                res.raw["skipped"] += 1  # names of skipped (personal) chats are deliberately not stored
                continue
            c["reason"] = reason
            res.raw["included"][c["chat"]] = reason
            included.append(c)
        cap = int(src.get("max_conversations", 30))
        if src.get("include_incoming"):
            for c in included[:cap]:
                try:  # others' messages are context: a failure keeps my own messages of that chat
                    msgs, ok = api.day_messages(c["narrow"], day, batch, pages)
                except ZulipError as e:
                    res.status = "partial"
                    res.warnings.append(f"conversation {c['chat']}: {e}")
                    continue
                complete = complete and ok
                c["messages"] = msgs or c["messages"]
            if len(included) > cap:
                res.warnings.append(f"{len(included) - cap} conversations over max_conversations={cap}: only my messages")
    except ZulipError as e:
        res.status = "error"
        res.warnings.append(f"zulip: {e}")
        return res
    if not complete:
        res.status = "partial"
        res.warnings.append(f"more than max_pages={pages} pages of messages, the rest skipped")
    for c in included:
        for m in c["messages"]:
            ts = datetime.fromtimestamp(m["timestamp"], tz=timezone.utc)
            extra: dict[str, Any] = {"topic": c["topic"]} if c["topic"] is not None else {}
            res.events.append(message_event(
                "zulip", c["chat_id"], m.get("id"), ts, m.get("content") or "", m.get("sender_id") == me, c["chat"],
                url=f"{base}/#narrow/{c['link']}/near/{m.get('id')}" if base else None,
                actor=m.get("sender_full_name"), is_group=c["group"], included_because=c["reason"], **extra))
    classify_broadcasts(res, src, label="zulip")
    if policy.allowlist:
        res.warnings.append(f"allowlist: {len(included)} conversations included, {res.raw['skipped']} skipped")
    return res


# ------------------------------------------------------------------ provider


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import FAIL, OK, Check

    try:
        api = ZulipSource(_client(src), 20)
        me = api.me()
    except ZulipError as e:
        rc = src.get("zuliprc") or "~/.zuliprc"
        if "package is missing" in str(e):
            fix = INSTALL
        elif "NetworkError" in str(e) or "ConnectionError" in str(e) or "Timeout" in str(e):
            fix = f"check site= in {rc} and the network (VPN?)"
        else:
            fix = f"Zulip: Personal settings → Account & privacy → API key → Download zuliprc, save it as {rc}"
        return Check(name, "Zulip", FAIL, str(e)[:160], fix)
    return Check(name, "Zulip", OK, f"{api.site}, signed in: {me.get('name') or me.get('email')}")


def _init_details(ask: Any, yes: Any) -> tuple[dict[str, Any], list[str]]:
    from ..setup_wizard import _list

    rc = ask("Path to your zuliprc (Zulip: Personal settings → Account & privacy → Download zuliprc)", "~/.zuliprc")
    groups = _list(ask("Zulip channels that count (comma-separated; empty = all conversations)", ""))
    return {"zuliprc": rc, "include_groups": groups,
            "include_incoming": yes("Also others' messages in those conversations?", False)}, []


PROVIDER = Provider(
    name="zulip", label="Zulip", collect=collect, order=92,
    kinds=["msg_sent", "msg_received", "msg_broadcast"],
    defaults={"zuliprc": "~/.zuliprc", "include_incoming": False, "include_groups": [], "include_people": [],
              "exclude_chats": [], "broadcast_patterns": [], "batch": 1000, "max_pages": 10,
              "max_conversations": 30, "timeout_s": 60},
    personal_keys={f"zulip.{k}": ("sources", "zulip", k)
                   for k in ("zuliprc", "include_groups", "include_people", "exclude_chats", "include_incoming")},
    check=_check,
    entity_types={"zulip": EntityType("zulip", "chat", "Zulip", "Zulip")},  # chat: meta.chat_id / chat (class default)
    init_question="Zulip (needs a zuliprc file with your API key)", init_default=False,
    init_details=_init_details, init_sections={"zulip": {"zuliprc": "~/.zuliprc", "include_groups": []}},
    init_hint="Zulip: Personal settings → Account & privacy → API key → Download zuliprc, save it as ~/.zuliprc",
)
