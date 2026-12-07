"""Config-driven collector for any MCP server (M365, Jira, Confluence, Bitbucket, ...)."""

from __future__ import annotations

import re

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ..config import render_template
from ..mcp_gateway import CallOutcome, Gateway, ToolCall, server_error
from ..models import Event, SourceResult, clip, stable_id
from ..timeutil import Day, parse_ts, to_local_iso
from .base import first_path, get_path

EMPTY_WINDOW_RE = re.compile(r'"graphErrorCode":\s*"BadRequest"|graphErrorCode.{0,5}BadRequest|Graph API Error: An exception occurred')
PAGINATION_KEYS = {"nextOffset", "nextCursor", "totalResultCount", "moreResults", "note"}


def make_collector(source: str):
    def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
        return collect_mcp(source, day, src, cfg)

    return collect


def collect_mcp(source: str, day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    calls_cfg: list[dict[str, Any]] = src.get("calls", [])
    if not calls_cfg:
        return SourceResult(source, status="error", warnings=["no calls configured — run `mwd probe` and fill config"])

    variables = day.template_vars() | {
        "me_email": cfg["identity"]["email"],
        "me_name": cfg["identity"]["name"],
    }
    fetcher = cfg["mcp_fetcher"]
    gw = Gateway(src, fetcher)
    res = SourceResult(source, raw={})
    default_pages = int(fetcher.get("max_pages", 8))

    # Round-based execution so all first pages go out in one fetcher run, then next pages, etc.
    pending: list[tuple[dict[str, Any], ToolCall, int]] = [
        (c, ToolCall(c["tool"], render_template(c.get("args", {}), v)), 1)
        for c in calls_cfg for v in windows(day, variables, c.get("window_hours"))
    ]
    collected: dict[str, list[CallOutcome]] = {c["id"]: [] for c in calls_cfg}
    while pending:
        outcomes = gw.call_many([p[1] for p in pending])
        nxt: list[tuple[dict[str, Any], ToolCall, int]] = []
        for (spec, call, page), out in zip(pending, outcomes):
            collected[spec["id"]].append(out)
            if not out.ok:
                if spec.get("window_hours") and EMPTY_WINDOW_RE.search(out.error or ""):
                    continue  # judged after the round: maybe just an empty window
                res.warnings.append(f"{spec['id']} p{page}: {out.error}")
                continue
            more = next_page_args(spec, call, out.payloads)
            if more is not None:
                if page < int(spec.get("max_pages", default_pages)):
                    nxt.append((spec, ToolCall(call.tool, more), page + 1))
                else:
                    res.warnings.append(f"{spec['id']}: stopped at max_pages={page}, more results exist")
        pending = nxt
    # Graph search answers an EMPTY time window with 400 BadRequest. For windowed queries that error
    # means "no results" — provided other windows of the same query worked (so the query is valid).
    for spec in calls_cfg:
        if not spec.get("window_hours"):
            continue
        outs = collected[spec["id"]]
        bad = [o for o in outs if not o.ok and EMPTY_WINDOW_RE.search(o.error or "")]
        if not bad:
            continue
        if any(o.ok for o in outs):
            for o in bad:
                o.ok, o.error, o.payloads = True, None, []
            res.raw.setdefault("empty_windows", {})[spec["id"]] = len(bad)
        else:
            res.warnings.append(f"{spec['id']}: all {len(bad)} windows failed: {bad[0].error[:150]}")

    if gw.used:
        res.warnings[:0] = [f"transport: {gw.used}", *gw.notes]
    seen: set[str] = set()
    any_ok = False
    for spec in calls_cfg:
        outs = collected[spec["id"]]
        any_ok |= any(o.ok for o in outs)
        res.raw[spec["id"]] = [{"args": o.call.args, "ok": o.ok, "error": o.error, "payloads": o.payloads} for o in outs]
        for item in iter_items(spec, [p for o in outs if o.ok for p in o.payloads]):
            self_field = spec.get("skip_if_self")
            if self_field and str(get_path(item, self_field) or "").lower() == cfg["identity"]["email"].lower():
                continue
            ev = item_to_event(source, spec, item, day)
            if ev and ev.id not in seen:
                seen.add(ev.id)
                res.events.append(ev)
    if source == "m365" and any_ok:
        from .m365_teams import backfill_my_messages, classify_broadcasts, classify_invites

        if src.get("chat_backfill", True):
            try:
                backfill_my_messages(res, src, cfg, gw, day)
            except Exception as e:  # noqa: BLE001
                res.warnings.append(f"chat backfill failed: {type(e).__name__}: {e}")
                res.status = "partial"
        classify_broadcasts(res, src)
        classify_invites(res)
    if source == "m365" and src.get("attendance", True) and any_ok:
        from .m365_meetings import enrich_attendance

        try:
            enrich_attendance(res, src, cfg, gw)
        except Exception as e:  # noqa: BLE001 - attendance is best-effort enrichment
            res.warnings.append(f"attendance NOT checked: {type(e).__name__}: {e}")
            res.status = "partial"
    mark_bulk(res, int(src.get("bulk_threshold", 0)))
    if not any_ok:
        res.status = "error"
        errors = [o.error or "" for outs in collected.values() for o in outs]
        if errors and all(server_error(e) for e in errors):
            # Shown by the CLI (last warning): the server side is down, nothing to fix locally.
            res.warnings.append(f"MCP server \"{src.get('claude_server') or source}\" returns errors "
                                f"(5xx/INTERNAL_ERROR/timeouts) on all {len(errors)} calls — the problem is on its side; "
                                f"try again later: mwd run --refresh {source}")
    elif any(not o.ok for outs in collected.values() for o in outs):
        res.status = "partial"
    return res


def windows(day: Day, variables: dict[str, str], hours: float | None) -> list[dict[str, str]]:
    """Split {start}..{end} into fixed windows. M365 search pages are unstable (short pages, repeats,
    gaps); small windows fit in one page, so results don't depend on pagination."""
    if not hours:
        return [variables]
    out, t = [], day.start
    step = timedelta(hours=float(hours))
    while t < day.end:
        nxt = min(t + step, day.end)
        out.append({**variables, "start": t.isoformat(), "end": nxt.isoformat()})
        t = nxt
    return out


def next_page_args(spec: dict[str, Any], call: ToolCall, payloads: list[Any]) -> dict[str, Any] | None:
    mode = spec.get("paginate")
    if not mode:
        return None
    for p in payloads:
        if not isinstance(p, dict):
            continue
        if mode == "offset" and p.get("nextOffset") is not None:
            return {**call.args, "offset": p["nextOffset"]}
        if mode == "start_at" and isinstance(p.get("total"), int):  # mcp-atlassian jira_search
            got = p.get("start_at", 0) + len(p.get(spec.get("items") or "issues") or [])
            if got < p["total"]:
                return {**call.args, "start_at": got}
        if mode == "cursor" and p.get("nextCursor"):
            args = {k: v for k, v in call.args.items() if k != "offset"}
            return {**args, "cursor": p["nextCursor"]}
    return None


def iter_items(spec: dict[str, Any], payloads: list[Any]):
    path = spec.get("items")
    for p in payloads:
        if path:
            v = get_path(p, path)
            if isinstance(v, list):
                yield from (x for x in v if isinstance(x, dict))
            continue
        if isinstance(p, list):
            yield from (x for x in p if isinstance(x, dict))
        elif isinstance(p, dict):
            if set(p) <= PAGINATION_KEYS | {"offset"}:
                continue  # pure pagination marker
            yield p


def _ts_of(item: dict[str, Any], paths: list[str] | str | None) -> datetime | None:
    value, path = first_path(item, paths)
    if value is None:
        return None
    tz = timezone.utc
    if path and "." in path:  # Graph style {dateTime, timeZone}
        parent = get_path(item, path.rsplit(".", 1)[0])
        tzname = parent.get("timeZone") if isinstance(parent, dict) else None
        if tzname and tzname.upper() != "UTC":
            try:
                tz = ZoneInfo(tzname)
            except Exception:  # noqa: BLE001 - Windows tz names etc.
                tz = timezone.utc
    return parse_ts(value, assume_tz=tz)


def item_to_event(source: str, spec: dict[str, Any], item: dict[str, Any], day: Day) -> Event | None:
    m = spec.get("map", {})
    for k, v in (spec.get("skip_if") or {}).items():
        if get_path(item, k) == v:
            return None
    for k, pattern in (spec.get("skip_if_match") or {}).items():
        if re.search(pattern, str(get_path(item, k) or ""), re.I):
            return None
    ts = _ts_of(item, m.get("ts"))
    end = _ts_of(item, m.get("end"))
    if ts is not None:
        in_day = day.contains(ts) or (end is not None and ts < day.end and end > day.start)
        if not in_day:
            return None
    title, _ = first_path(item, m.get("title"))
    prefix, _ = first_path(item, spec.get("title_prefix"))
    title = clip(str(title or "(no title)"), 200)
    if prefix:
        title = f"{prefix} {title}"
    body, _ = first_path(item, m.get("body"))
    ident, _ = first_path(item, m.get("id"))
    url, _ = first_path(item, m.get("url"))
    if not url and spec.get("url_template"):
        try:
            url = spec["url_template"].format(**{k: v for k, v in item.items() if isinstance(v, (str, int))})
        except (KeyError, IndexError):
            url = None
    actor, _ = first_path(item, m.get("actor"))
    meta = {k: get_path(item, k) for k in spec.get("meta", []) if get_path(item, k) is not None}
    meta["call"] = spec["id"]
    if spec.get("context_only"):
        meta["context_only"] = True
    if ts is None:
        meta["ts_missing"] = True
    kind = spec.get("kind", "item")
    # First matching rule wins: `match` = regex on a field, `equals` = exact value (e.g. isRead = false).
    for rule in spec.get("reclassify", []):  # e.g. automated senders -> notification, context only
        value = get_path(item, rule["field"])
        hit = (value == rule["equals"]) if "equals" in rule else bool(re.search(rule["match"], str(value or ""), re.I))
        if hit:
            kind = rule.get("kind", kind)
            if rule.get("context_only"):
                meta["context_only"] = True
            meta.update(rule.get("meta", {}))
            break
    return Event(
        id=stable_id(source, spec["id"], ident or title),
        source=source,
        kind=kind,
        ts=to_local_iso(ts or day.start),
        end=to_local_iso(end) if end else None,
        title=title,
        body=clip(body if isinstance(body, str) else ("" if body is None else str(body)), 600),
        url=str(url) if url else None,
        actor=str(actor) if actor else None,
        meta=meta,
    )


def mark_bulk(res: SourceResult, threshold: int, gap_s: int = 120) -> None:
    """A burst of >= threshold items changed within `gap_s` of each other = automation/bulk edit,
    not my work: keep those items as context only."""
    if threshold <= 0:
        return
    timed = sorted((e for e in res.events if not e.meta.get("ts_missing")), key=lambda e: e.ts)
    clusters: list[list[Event]] = []
    for e in timed:
        if clusters and (datetime.fromisoformat(e.ts) - datetime.fromisoformat(clusters[-1][-1].ts)).total_seconds() <= gap_s:
            clusters[-1].append(e)
        else:
            clusters.append([e])
    for c in clusters:
        if len(c) >= threshold:
            for e in c:
                e.meta["context_only"] = True
                e.meta["bulk_update"] = len(c)
            res.warnings.append(f"{len(c)} items changed {c[0].ts[11:16]}–{c[-1].ts[11:16]} — bulk update, kept as context")
