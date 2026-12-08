"""Work pages I opened in Chrome (Jira issues, Confluence pages, PRs), from the local History DB.

Privacy: only URLs matching the configured work patterns are ever selected; for every other
visit only its timestamp is read (to know when attention moved elsewhere). Nothing else leaves
the SQLite query.

Time on page: Chrome's visit_duration is how long the tab stayed open (hours for a forgotten
tab), so dwell = time until the next navigation anywhere in Chrome, capped at `max_dwell_min`.
"""

from __future__ import annotations

import re
from bisect import bisect_right
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..models import Event, SourceResult, clip, stable_id
from ..timeutil import Day, to_local_iso

CHROME_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


def to_chrome(dt: datetime) -> int:
    return int((dt - CHROME_EPOCH).total_seconds() * 1_000_000)


def from_chrome(us: int) -> datetime:
    return CHROME_EPOCH + timedelta(microseconds=us)


def classify(url: str, rules: list[dict[str, Any]]) -> tuple[dict[str, Any], re.Match] | None:
    for rule in rules:
        m = re.search(rule["pattern"], url)
        if m:
            return rule, m
    return None


def read_profile(history: Path, day: Day, rules: list[dict[str, Any]]) -> list[tuple[datetime, str, str]]:
    """[(visit_time, url, title)] for work URLs + [(visit_time, '', '')] for all other visits."""
    with tempfile.TemporaryDirectory(prefix="mwd-chrome-") as tmp:
        copy = Path(tmp) / "History"
        shutil.copy2(history, copy)  # Chrome keeps the DB locked while running
        con = sqlite3.connect(f"file:{copy}?immutable=1", uri=True)
        try:
            lo, hi = to_chrome(day.start), to_chrome(day.end + timedelta(minutes=30))
            likes = sorted({r["like"] for r in rules})
            where = " OR ".join("u.url LIKE ?" for _ in likes)
            work = con.execute(
                f"SELECT v.visit_time, u.url, u.title FROM visits v JOIN urls u ON u.id = v.url "
                f"WHERE v.visit_time >= ? AND v.visit_time < ? AND ({where}) ORDER BY v.visit_time",
                (lo, hi, *likes),
            ).fetchall()
            stamps = con.execute("SELECT visit_time FROM visits WHERE visit_time >= ? AND visit_time < ?", (lo, hi)).fetchall()
        finally:
            con.close()
    out = [(from_chrome(t), url, title or "") for t, url, title in work]
    out += [(from_chrome(t), "", "") for (t,) in stamps]
    return out


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("browser", raw={"profiles": []})
    rules = src.get("rules", [])
    root = Path(src["chrome_dir"]).expanduser()
    histories = [p for p in sorted(root.glob("*/History")) if p.stat().st_mtime >= day.start.timestamp()]
    visits: list[tuple[datetime, str, str]] = []
    for h in histories:
        try:
            visits += read_profile(h, day, rules)
            res.raw["profiles"].append(h.parent.name)
        except (sqlite3.Error, OSError) as e:
            res.warnings.append(f"{h.parent.name}: {type(e).__name__}: {e}")
    visits.sort(key=lambda v: v[0])
    all_times = sorted({v[0] for v in visits})
    cap = timedelta(minutes=float(src.get("max_dwell_min", 15)))
    skip = re.compile(src.get("skip_pattern", r"$^"))

    horizon = min(day.end, datetime.now(timezone.utc))  # never past the end of the day or "now"

    def dwell(t: datetime) -> timedelta:
        i = bisect_right(all_times, t + timedelta(seconds=1))
        until = min(all_times[i] if i < len(all_times) else horizon, horizon)
        return max(timedelta(0), min(until - t, cap))

    # Merge consecutive visits of the same page into one view session.
    sessions: list[dict[str, Any]] = []
    for t, url, title in visits:
        if not url or skip.search(url) or not day.contains(t):
            continue
        hit = classify(url, rules)
        if not hit:
            continue
        rule, m = hit
        ident = m.expand(rule["id"]) if rule.get("id") else re.sub(r"[?#].*", "", url)
        end = t + dwell(t)
        last = sessions[-1] if sessions else None
        if last and last["ident"] == ident and t - last["end"] <= timedelta(minutes=2):
            last["end"] = max(last["end"], end)
            last["title"] = last["title"] or title
            continue
        sessions.append({"ident": ident, "rule": rule, "start": t, "end": end, "title": title,
                         "url": re.sub(r"[?#].*", "", url) if rule.get("strip_query", True) else url})
    for s in sessions:
        rule = s["rule"]
        minutes = round((s["end"] - s["start"]).total_seconds() / 60, 1)
        res.events.append(Event(
            id=stable_id("browser", s["ident"], s["start"].isoformat()),
            source="browser",
            kind=rule["kind"],
            ts=to_local_iso(s["start"]),
            end=to_local_iso(s["end"]),
            title=f"{rule.get('label', 'opened')}: {clip(s['title'] or s['ident'], 140)}",
            url=s["url"],
            tags=[s["ident"]] if rule["kind"] == "issue_view" else [],  # ABC-12: names the tracker project
            meta={"page": s["ident"], "dwell_min": minutes, "site": rule.get("site")},
        ))
    return res


# ------------------------------------------------------------------ provider
# Rules come from the providers whose pages they are (browser_rules / configure_personal): kind issue_view /
# pr_view / page_view, site = that provider (meta.site). User rules in config.toml may use any kind.
from ..sources.provider import Provider  # noqa: E402


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from pathlib import Path

    from ..checks import FAIL, OK, WARN, Check

    root = Path(src["chrome_dir"]).expanduser()
    hist = list(root.glob("*/History"))
    if not hist:
        return Check(name, "Browser", FAIL, f"no Chrome history in {root}", "set browser.chrome_dir in personal.yaml")
    fresh = [h.parent.name for h in hist if h.stat().st_mtime >= ctx.day.start.timestamp()]
    return Check(name, "Browser", OK if fresh else WARN,
                 f"Chrome: {len(hist)} profile(s), active today: {', '.join(fresh) or 'none'}")


PROVIDER = Provider(
    name="browser", label="Browser", collect=collect, order=100,
    kinds=["issue_view", "pr_view", "page_view", "view"],
    default_kind="view",  # pages matched by user rules with their own kind ([sources.browser] rules)
    personal_keys={"browser.chrome_dir": ("sources", "browser", "chrome_dir")},
    check=_check,
    init_question="Chrome history (work sites only)", init_default=lambda d: d["chrome"],
)
