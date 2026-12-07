from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import __version__
from .cache import Cache
from .checks import FAIL, print_checklist, run_checks
from .collectors import COLLECTORS, PHASE2
from .collectors.base import run_collector
from .config import load_config
from .mcp_gateway import DirectMCP, TransportError, claude_server_prefix
from .models import Event, SourceResult
from .report.render import render_report
from .linking import link_agent_writes
from .stats import compute_stats
from .timeutil import Day


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def collect_all(day: Day, cfg: dict[str, Any], names: list[str], cache: Cache, from_cache: bool,
                skip: dict[str, list[str]], refresh: set[str] = frozenset()) -> list[SourceResult]:
    results: dict[str, SourceResult] = {}
    todo: list[str] = []
    for n in names:
        cached = cache.load_source(n) if from_cache and n not in refresh else None
        if cached and cached.status in ("ok", "partial"):
            results[n] = cached
            log(f"  {n:<12} cache   {len(cached.events):>4} events")
        elif n in skip:
            results[n] = SourceResult(n, status="not_ready", warnings=skip[n])
            log(f"  {n:<12} SKIPPED  {skip[n][0]}")
        else:
            todo.append(n)

    def job(n: str) -> SourceResult:
        r = run_collector(n, COLLECTORS[n], day, cfg)
        good = cache.load_source(n) if from_cache else None
        if r.status == "error" and good and good.status in ("ok", "partial"):
            # A failed re-collect (VPN down, server outage) must not wipe a day that was collected fine.
            log(f"  {n:<12} error   → kept cached result ({len(good.events)} events): "
                + (r.warnings[-1].splitlines()[0][:100] if r.warnings else ""))
            good.warnings.append(f"re-collect failed, kept the cached data: {(r.warnings or ['?'])[-1][:200]}")
            good.from_cache = True
            return good
        log(f"  {n:<12} {r.status:<8}{len(r.events):>4} events  {r.duration_s:5.1f}s"
            + (f"  ⚠ {r.warnings[-1].splitlines()[0][:120]}" if r.status not in ("ok", "disabled") and r.warnings else ""))
        return r

    # Phase-2 sources derive their inputs from phase-1 events: re-collect them when those changed
    # (a disabled source has nothing to change).
    if any(n not in PHASE2 and cfg["sources"].get(n, {}).get("enabled") for n in todo):
        for n in names:
            if n in PHASE2 and n not in todo and n not in skip:
                todo.append(n)
                log(f"  {n:<12} re-collect (depends on refreshed sources)")
    # Phase 2 sources (Bitbucket, Jira) discover repos/PRs/issues from phase 1 events.
    for phase in ([n for n in todo if n not in PHASE2], [n for n in todo if n in PHASE2]):
        if not phase:
            continue
        cfg["_context_events"] = [e for r in results.values() for e in r.events]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for r in pool.map(job, phase):
                results[r.source] = r
                if r.status != "disabled" and not getattr(r, "from_cache", False):
                    cache.save_source(r)
    return [results[n] for n in names]


def confirm_partial(checks, names: list[str], cfg: dict[str, Any], args: argparse.Namespace) -> bool:
    """Some enabled sources are not ready: ask whether to continue with the rest (or --yes)."""
    src_checks = [c for c in checks if c.key in names and cfg["sources"].get(c.key, {}).get("enabled")]
    ready = [c.label for c in src_checks if c.status in ("ok", "warn")]
    broken = [c.label for c in src_checks if c.status == "fail"]
    llm = next((c for c in checks if c.key == "llm"), None)
    if llm and llm.status == "fail":
        broken.append("Summary (LLM)")
    if not ready:
        log("No source is ready — nothing to collect. Fix the items above and run again.")
        return False
    if not broken:
        return True
    question = f"Not ready: {', '.join(broken)}. Continue with {len(ready)} ready sources ({', '.join(ready)})? [Y/n] "
    if args.yes:
        log(question + "y (--yes)")
        return True
    if not sys.stdin.isatty():
        log(f"Not ready: {', '.join(broken)}. Not an interactive run: add --yes to continue without them.")
        return False
    try:
        answer = input(question).strip().lower()
    except EOFError:
        answer = "n"
    if answer in ("", "y", "yes"):
        return True
    log("Stopped.")
    return False


def cmd_run(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    day = Day.parse(args.date, cfg["identity"].get("day_starts_at", "00:00"))
    names = [s.strip() for s in args.sources.split(",")] if args.sources else list(COLLECTORS)
    unknown = [n for n in names if n not in COLLECTORS]
    if unknown:
        log(f"unknown sources: {unknown}; available: {list(COLLECTORS)}")
        return 2
    cache = Cache(cfg["output"]["data_dir"], day.iso)
    # Two runs of the same day double the load on Graph/MCP and overwrite each other's caches.
    lock = open(cache.root / ".lock", "a+")  # noqa: SIM115 - held until the process exits
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.seek(0)
        log(f"Collection for {day.iso} is already running in another process (pid {lock.read().strip() or '?'}). Wait for it to finish.")
        return 4
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))
    lock.flush()
    backend = args.llm or cfg["llm"]["backend"]
    log(f"mwd: {day.iso} [{day.start.isoformat()} .. {day.end.isoformat()})")
    skip: dict[str, list[str]] = {}
    hints: dict[str, str] = {}
    if not args.no_check:
        checks = run_checks(day, cfg, names, backend)
        print_checklist(checks)
        by_key = {c.key: c for c in checks}
        if by_key.get("identity") and by_key["identity"].status == FAIL:
            log("Stopped: identity is not filled in (see above).")
            return 2
        claude_fail = by_key.get("claude") and by_key["claude"].status == FAIL
        for c in checks:
            if c.fix:
                hints[c.key] = c.fix
            if claude_fail and c.key in COLLECTORS and cfg["sources"].get(c.key, {}).get("transport") in ("claude", "auto"):
                skip[c.key] = [f"not ready: Claude Code CLI — {by_key['claude'].detail}", f"→ {by_key['claude'].fix}"]
                continue
            if c.status == FAIL and c.key in COLLECTORS:
                skip[c.key] = [f"not ready: {c.detail}"] + ([f"→ {c.fix}"] if c.fix else [])
            if c.key == "llm" and (c.status == FAIL or (claude_fail and backend == "claude")):
                log("  LLM not available — the report will have no summary")
                backend = "none"
        if not confirm_partial(checks, names, cfg, args):
            return 3
    log("collecting:")
    refresh = {x.strip() for x in (args.refresh or "").split(",") if x.strip()}
    results = collect_all(day, cfg, names, cache, args.from_cache or bool(refresh), skip, refresh)

    for r in results:
        if r.status == "disabled" and r.source in hints:
            r.warnings = [f"→ {hints[r.source]}"]
    events: list[Event] = sorted((e for r in results for e in r.events), key=lambda e: e.ts)
    n_agent = link_agent_writes(events)
    if n_agent:
        log(f"  linked {n_agent} GitHub/Bitbucket/Jira writes to AI-agent sessions")
    stats = compute_stats(day, events, jira_projects=cfg["sources"].get("jira", {}).get("projects", []))
    cache.save("events.json", [e.to_dict() for e in events])
    cache.save("stats.json", stats)

    summary = None
    if backend == "none":
        from .summarize import input_fingerprint

        summary = cache.load("summary.json")
        if summary:
            src = {r.source: r.status for r in results}
            sha = (summary.get("_meta") or {}).get("input_sha")
            if sha == input_fingerprint(day, events, stats, src, cfg):
                log("summary: reused cached summary.json (same input)")
            elif stats.get("ai_usage") and sha == input_fingerprint(day, events, stats, src, cfg, without_ai=True):
                log("summary: reused cached summary.json (only AI token data is new; AI insights need --llm claude)")
            else:
                log("summary: cached summary.json was built from different data — dropped; run with --llm claude")
                summary = None
    elif not events:
        log("summary: no events, skipping LLM")
    else:
        from .summarize import summarize

        log(f"summarizing with {backend} …")
        try:
            summary, llm_input = summarize(day, events, stats, {r.source: r.status for r in results}, cfg, backend)
            cache.save("llm_input.json", json.loads(llm_input))
            cache.save("summary.json", summary)
            dropped = summary["_meta"]["dropped_evidence"]
            log(f"summary: ok ({summary['_meta']['model']})" + (f", dropped {len(dropped)} unknown evidence ids" if dropped else ""))
        except Exception as e:  # noqa: BLE001
            log(f"summary: FAILED — {e}")

    try:
        from .store import Store, db_path

        store = Store(db_path(cfg))
        projects = store.jira_projects(cfg["sources"].get("jira", {}).get("projects", []))
        store.save_day(day, events, stats, summary, {r.source: r.status for r in results}, projects)
        store.close()
    except Exception as e:  # noqa: BLE001 - history is an index; the day report must not depend on it
        log(f"history: NOT saved — {type(e).__name__}: {e}")

    out = Path(args.out).expanduser() if args.out else Path(cfg["output"]["reports_dir"]).expanduser() / f"{day.iso}.html"
    render_report(day.iso, results, events, stats, summary, out, day.start.isoformat(), day.end.isoformat())
    log(f"report: {out.resolve()}")
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


def cmd_doctor(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    day = Day.parse(args.date, cfg["identity"].get("day_starts_at", "00:00"))
    checks = run_checks(day, cfg, list(COLLECTORS), args.llm or cfg["llm"]["backend"])
    print_checklist(checks, stream=sys.stdout)
    return 1 if any(c.status == FAIL for c in checks) else 0


def cmd_probe(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    """API sources: who am I on the server. MCP sources: list tools so names/args in config can be verified."""
    names = args.sources or [n for n, s in cfg["sources"].items()
                             if s.get("transport") in ("api", "claude", "direct", "auto") and (s.get("enabled") or args.sources)]
    for n in names:
        src = cfg["sources"][n]
        print(f"\n=== {n} ({src.get('transport', 'auto')}) ===")
        if src.get("transport") == "api":
            from .rest_api import RestError, auth_mode, flavor_of, make_api

            try:
                me = make_api(n, src, cfg["mcp_fetcher"]).me()
                print(f"  {src.get('url')} ({flavor_of(src)}, {auth_mode(src)}): signed in as {me.get('name')} [{me.get('id')}]")
            except RestError as e:
                print(f"  {src.get('url') or '(no address set)'}: {e}")
            continue
        if src.get("mcp_url") and src.get("transport") != "claude":
            try:
                for t in DirectMCP(src["mcp_url"], src.get("headers")).list_tools():
                    params = ", ".join((t["input_schema"] or {}).get("properties", {}).keys())
                    print(f"  {t['name']}({params})\n      {(t['description'] or '').splitlines()[0][:140] if t['description'] else ''}")
                continue
            except TransportError as e:
                print(f"  direct: {e}")
        server = src.get("claude_server") or ("claude.ai Microsoft 365" if n == "m365" else n)
        prefix = claude_server_prefix(server)
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(
                ["claude", "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
                 "--tools", "", "--model", cfg["mcp_fetcher"]["model"], "--max-turns", "1"],
                input="Reply OK.", capture_output=True, text=True, timeout=180, cwd=cwd)
        for line in proc.stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                st = {s["name"]: s["status"] for s in ev.get("mcp_servers", [])}
                print(f"  claude server '{server}': {st.get(server, 'not configured')}")
                for t in ev.get("tools", []):
                    if t.startswith(prefix):
                        print(f"  {t}")
                break
    return 0


def cmd_telegram_chats(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    from .collectors.telegram import preview

    rows = preview(cfg["sources"]["telegram"], args.days)
    for ok, kind, title, reason in rows:
        print(f"  {'✅' if ok else '·'} {kind:<5} {title[:40]:<40} {reason}")
    print(f"  included {sum(r[0] for r in rows)} of {len(rows)} chats with activity in the last {args.days} day(s)")
    return 0


def cmd_telegram_login(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    from .collectors.telegram import login

    login(cfg["sources"]["telegram"])
    return 0


def _open_store(cfg: dict[str, Any], rebuild: bool = False):
    """History DB, brought up to date with the day caches (missing or re-collected days are imported)."""
    from .store import Store, db_path, import_all

    path = db_path(cfg)
    if rebuild and path.exists():
        path.unlink()
    store = Store(path)
    data_dir = Path(cfg["output"]["data_dir"])
    stale = store.stale_days(data_dir)
    if stale:
        rows = import_all(store, data_dir, cfg["identity"].get("day_starts_at", "00:00"),
                          cfg["sources"].get("jira", {}).get("projects", []), only=stale)
        bad = [r for r in rows if isinstance(r[2], str)]
        log(f"history: imported {len(rows) - len(bad)} day(s) into {path}")
        for d, _n, err in bad:
            log(f"history: day {d} NOT imported — {err}")
    return store


def cmd_db(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    from .store import import_all

    if args.action == "rebuild":
        store = _open_store(cfg, rebuild=True)
    else:
        from .store import Store, db_path

        store = Store(db_path(cfg))
        if args.action == "import":
            rows = import_all(store, Path(cfg["output"]["data_dir"]), cfg["identity"].get("day_starts_at", "00:00"),
                              cfg["sources"].get("jira", {}).get("projects", []))
            for d, n_ev, n_links in rows:
                print(f"  {d}  {n_ev:>5} events  " + (f"{n_links:>5} links" if isinstance(n_links, int)
                                                       else f"ERROR: {n_links}"))
    info = store.info()
    print(f"Database: {info['path']}\nDays: {info['days']} ({info['first']} — {info['last']})\n"
          f"Events: {info['events']} (my actions: {info['my_events']})\n"
          "Entities: " + ", ".join(f"{k} {v}" for k, v in info["entities"].items()))
    store.close()
    return 0


def cmd_period(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    from datetime import date as Date

    from .period import build_period, month_of, range_of, week_of
    from .report.render import render_period

    day_start = cfg["identity"].get("day_starts_at", "00:00")
    if args.cmd == "period":
        a, b = Day.parse(args.date_from, day_start).date, Day.parse(args.date_to, day_start).date
        if a > b:
            log(f"--from {a} is after --to {b}")
            return 2
        period = range_of(a, b)
    else:
        ref = Day.parse(args.date, day_start).date
        period = week_of(ref) if args.cmd == "week" else month_of(ref)
    store = _open_store(cfg)
    today = Day.parse("today", day_start).date
    p = build_period(store, period, cfg, today=today)
    store.close()
    log(f"mwd {args.cmd}: {p['label']} — data for {p['days_with_data']} day(s), worked {p['worked_days']} day(s)")
    if not p["days_with_data"]:
        log("No collected days in this period: first run `mwd run --date YYYY-MM-DD` for the days you need.")

    summary = None
    cache = Path(cfg["output"]["data_dir"]).expanduser() / "periods" / f"{period.id}.json"
    backend = args.llm or cfg["llm"]["backend"]
    from .summarize import period_fingerprint, summarize_period

    fp = period_fingerprint(p, cfg)
    try:
        cached = json.loads(cache.read_text()) if cache.exists() else None
    except (json.JSONDecodeError, OSError):
        cached = None  # a broken cache is just a cache miss
    if cached and (cached.get("_meta") or {}).get("input_sha") == fp:
        summary = cached
        log("summary: reused (same input)")
    elif backend == "none" or not p["days_with_data"]:
        log("summary: skipped" + (" — cached summary was built from different data" if cached else ""))
    else:
        log(f"summarizing period with {backend} …")
        try:
            summary = summarize_period(p, cfg, backend)
            cache.parent.mkdir(parents=True, exist_ok=True)
            Cache._write(cache, summary)  # atomic: tmp + replace
            log(f"summary: ok ({summary['_meta']['model']})")
        except Exception as e:  # noqa: BLE001
            log(f"summary: FAILED — {e}")

    out = Path(args.out).expanduser() if args.out else Path(cfg["output"]["reports_dir"]).expanduser() / f"{period.id}.html"
    render_period(p, summary, out)
    log(f"report: {out.resolve()}")
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="mwd", description="My working day — daily activity report")
    p.add_argument("--version", action="version", version=f"mwd {__version__}")
    p.add_argument("--config", help="config TOML (default: ~/.config/mwd/config.toml, ./config.toml)")
    p.add_argument("--personal", help="personal YAML (default: ./personal.yaml, ~/.config/mwd/personal.yaml)")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="collect, summarize, render HTML")
    r.add_argument("--date", default="today", help="YYYY-MM-DD | today | yesterday")
    r.add_argument("--sources", help=f"comma list, default all: {','.join(COLLECTORS)}")
    r.add_argument("--from-cache", action="store_true", help="reuse cached raw source results for this date")
    r.add_argument("--llm", choices=["claude", "codex", "none"], help="summary backend (none = reuse cached summary)")
    r.add_argument("--out", help="output HTML path")
    r.add_argument("--open", action="store_true", help="open the report in a browser")
    r.add_argument("--refresh", help="comma list of sources to re-collect; the rest come from cache")
    r.add_argument("--no-check", action="store_true", help="skip the pre-flight checklist")
    r.add_argument("-y", "--yes", action="store_true", help="continue without asking when some sources are not ready")
    r.set_defaults(fn=cmd_run)

    d = sub.add_parser("doctor", help="checklist: which sources are ready and how to fix the rest")
    d.add_argument("--date", default="today")
    d.add_argument("--llm", choices=["claude", "codex", "none"])
    d.set_defaults(fn=cmd_doctor)

    pr = sub.add_parser("probe", help="list tools of MCP sources (to tune config)")
    pr.add_argument("sources", nargs="*")
    pr.set_defaults(fn=cmd_probe)

    tc = sub.add_parser("telegram-chats", help="preview which Telegram chats the allowlist includes and why")
    tc.add_argument("--days", type=int, default=7)
    tc.set_defaults(fn=cmd_telegram_chats)

    it = sub.add_parser("init", help="first-time setup: create ~/.config/mwd/personal.yaml")
    it.add_argument("--force", action="store_true", help="overwrite an existing personal.yaml")
    it.set_defaults(fn=None)

    tl = sub.add_parser("telegram-login", help="interactive one-time Telegram login")
    tl.set_defaults(fn=cmd_telegram_login)

    for name, hlp in (("week", "report for a week (Mon–Sun) from the history DB"),
                      ("month", "report for a calendar month from the history DB")):
        w = sub.add_parser(name, help=hlp)
        w.add_argument("--date", default="today", help="any date inside the period (default: today)")
        w.add_argument("--llm", choices=["claude", "codex", "none"], help="summary backend")
        w.add_argument("--out", help="output HTML path")
        w.add_argument("--open", action="store_true", help="open the report in a browser")
        w.set_defaults(fn=cmd_period)
    pe = sub.add_parser("period", help="report for an arbitrary date range from the history DB")
    pe.add_argument("--from", dest="date_from", required=True, help="YYYY-MM-DD")
    pe.add_argument("--to", dest="date_to", default="today", help="YYYY-MM-DD (default: today)")
    pe.add_argument("--llm", choices=["claude", "codex", "none"], help="summary backend")
    pe.add_argument("--out", help="output HTML path")
    pe.add_argument("--open", action="store_true", help="open the report in a browser")
    pe.set_defaults(fn=cmd_period)

    db = sub.add_parser("db", help="history DB: import cached days, rebuild, info")
    db.add_argument("action", choices=["info", "import", "rebuild"], nargs="?", default="info")
    db.set_defaults(fn=cmd_db)

    args = p.parse_args(argv)
    if args.cmd == "init":  # must work before any personal settings exist
        from .setup_wizard import cmd_init

        return cmd_init(args)
    cfg = load_config(args.config, args.personal)
    return args.fn(args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
