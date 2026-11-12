from __future__ import annotations

import argparse
import json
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
        log(f"  {n:<12} {r.status:<8}{len(r.events):>4} events  {r.duration_s:5.1f}s"
            + (f"  ⚠ {r.warnings[-1].splitlines()[0][:120]}" if r.status not in ("ok", "disabled") and r.warnings else ""))
        return r

    # Phase-2 sources derive their inputs from phase-1 events: re-collect them when those changed.
    if any(n not in PHASE2 for n in todo):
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
                if r.status != "disabled":
                    cache.save_source(r)
    return [results[n] for n in names]


def confirm_partial(checks, names: list[str], cfg: dict[str, Any], args: argparse.Namespace) -> bool:
    """Some enabled sources are not ready: ask whether to continue with the rest (or --yes)."""
    src_checks = [c for c in checks if c.key in names and cfg["sources"].get(c.key, {}).get("enabled")]
    ready = [c.label for c in src_checks if c.status in ("ok", "warn")]
    broken = [c.label for c in src_checks if c.status == "fail"]
    llm = next((c for c in checks if c.key == "llm"), None)
    if llm and llm.status == "fail":
        broken.append("саммари (LLM)")
    if not ready:
        log("Ни один источник не готов — собирать нечего. Исправьте пункты выше и запустите снова.")
        return False
    if not broken:
        return True
    question = f"Не готовы: {', '.join(broken)}. Продолжить на {len(ready)} готовых ({', '.join(ready)})? [Y/n] "
    if args.yes:
        log(question + "y (--yes)")
        return True
    if not sys.stdin.isatty():
        log(f"Не готовы: {', '.join(broken)}. Неинтерактивный запуск: добавьте --yes, чтобы продолжить без них.")
        return False
    try:
        answer = input(question).strip().lower()
    except EOFError:
        answer = "n"
    if answer in ("", "y", "yes", "д", "да"):
        return True
    log("Остановлено.")
    return False


def cmd_run(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    day = Day.parse(args.date, cfg["identity"].get("day_starts_at", "00:00"))
    names = [s.strip() for s in args.sources.split(",")] if args.sources else list(COLLECTORS)
    unknown = [n for n in names if n not in COLLECTORS]
    if unknown:
        log(f"unknown sources: {unknown}; available: {list(COLLECTORS)}")
        return 2
    cache = Cache(cfg["output"]["data_dir"], day.iso)
    backend = args.llm or cfg["llm"]["backend"]
    log(f"mwd: {day.iso} [{day.start.isoformat()} .. {day.end.isoformat()})")
    skip: dict[str, list[str]] = {}
    hints: dict[str, str] = {}
    if not args.no_check:
        checks = run_checks(day, cfg, names, backend)
        print_checklist(checks)
        by_key = {c.key: c for c in checks}
        if by_key.get("identity") and by_key["identity"].status == FAIL:
            log("Остановлено: не заполнена идентичность (см. выше).")
            return 2
        claude_fail = by_key.get("claude") and by_key["claude"].status == FAIL
        for c in checks:
            if c.fix:
                hints[c.key] = c.fix
            if claude_fail and c.key in COLLECTORS and cfg["sources"].get(c.key, {}).get("transport") in ("claude", "auto"):
                skip[c.key] = [f"не готов: Claude Code CLI — {by_key['claude'].detail}", f"→ {by_key['claude'].fix}"]
                continue
            if c.status == FAIL and c.key in COLLECTORS:
                skip[c.key] = [f"не готов: {c.detail}"] + ([f"→ {c.fix}"] if c.fix else [])
            if c.key == "llm" and (c.status == FAIL or (claude_fail and backend == "claude")):
                log("  LLM недоступен — отчёт будет без саммари")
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
            fp = input_fingerprint(day, events, stats, {r.source: r.status for r in results}, cfg)
            if (summary.get("_meta") or {}).get("input_sha") == fp:
                log("summary: reused cached summary.json (same input)")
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
    """List tools on MCP sources so tool names/args in config can be verified."""
    names = args.sources or [n for n, s in cfg["sources"].items() if s.get("url") or s.get("transport") == "claude"]
    for n in names:
        src = cfg["sources"][n]
        print(f"\n=== {n} ({src.get('transport', 'auto')}) ===")
        if src.get("url") and src.get("transport") != "claude":
            try:
                for t in DirectMCP(src["url"], src.get("headers")).list_tools():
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
    print(f"  включено {sum(r[0] for r in rows)} из {len(rows)} чатов с активностью за {args.days} дн.")
    return 0


def cmd_telegram_login(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    from .collectors.telegram import login

    login(cfg["sources"]["telegram"])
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

    args = p.parse_args(argv)
    if args.cmd == "init":  # must work before any personal settings exist
        from .setup_wizard import cmd_init

        return cmd_init(args)
    cfg = load_config(args.config, args.personal)
    return args.fn(args, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
