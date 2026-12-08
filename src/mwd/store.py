"""History store: every collected day in one SQLite file, for cross-day questions and period reports.

The per-day JSON caches stay the source of truth; this database is a derived index that `import_all`
rebuilds from them at any time. Saving a day replaces that day completely (idempotent).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date as Date
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import sources as registry
from .entities import extract_day
from .models import Event
from .stats import is_my_action, known_projects
from .timeutil import Day

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS days (
  date TEXT PRIMARY KEY, day_start TEXT, day_end TEXT, imported_at TEXT,
  stats TEXT, summary TEXT, sources TEXT);
CREATE TABLE IF NOT EXISTS events (
  date TEXT, id TEXT, source TEXT, kind TEXT, ts TEXT, end_ts TEXT, title TEXT, body TEXT, url TEXT,
  actor TEXT, mine INTEGER, via_agent INTEGER, tags TEXT, meta TEXT, PRIMARY KEY (date, id));
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_kind ON events(source, kind);
CREATE TABLE IF NOT EXISTS entities (
  key TEXT PRIMARY KEY, type TEXT, title TEXT, url TEXT, title_weak INTEGER DEFAULT 0,
  first_date TEXT, last_date TEXT);
CREATE TABLE IF NOT EXISTS event_entities (
  date TEXT, event_id TEXT, entity_key TEXT, role TEXT, PRIMARY KEY (date, event_id, entity_key));
CREATE INDEX IF NOT EXISTS ee_entity ON event_entities(entity_key, date);
"""


def db_path(cfg: dict[str, Any]) -> Path:
    explicit = cfg["output"].get("db")
    return Path(explicit).expanduser() if explicit else Path(cfg["output"]["data_dir"]).expanduser() / "mwd.db"


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        if new:
            self.path.chmod(0o600)  # messages and mail subjects live here
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, SCHEMA_VERSION):
            # Derived data: an incompatible schema is simply recreated (re-import from JSON caches).
            self.db.executescript("DROP TABLE IF EXISTS days; DROP TABLE IF EXISTS events; "
                                  "DROP TABLE IF EXISTS entities; DROP TABLE IF EXISTS event_entities;")
        self.db.executescript(SCHEMA)
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self.db.close()

    # ---------- write ----------
    def projects(self, extra: Iterable[str] = ()) -> set[str]:
        """Project keys of issue-key trackers seen in history (entity types with role ticket: jira, …)."""
        types = sorted(t for t, et in registry.entity_types().items() if et.role == "ticket")
        # only tickets some event was about (role subject): a mere mention must not make ABC a tracker's project
        rows = self.db.execute(
            f"SELECT DISTINCT e.key FROM entities e JOIN event_entities ee ON ee.entity_key = e.key "
            f"WHERE ee.role = 'subject' AND e.type IN ({','.join('?' * len(types))})", types).fetchall() if types else []
        out = set(extra)
        for r in rows:  # jira:ABC-12 -> ABC and jira:ABC (whose project it is: sources.owns)
            pre, key = r["key"].split(":", 1)
            out |= {key.split("-")[0], f"{pre}:{key.split('-')[0]}"}
        return out

    def save_day(self, day: Day, events: list[Event], stats: dict[str, Any] | None, summary: dict[str, Any] | None,
                 sources: dict[str, str], projects: set[str]) -> int:
        links = extract_day(events, projects | known_projects(events))
        d = day.iso
        with self.db:
            # Keys this day linked before: their first/last dates may change when the day is replaced.
            touched = {r[0] for r in self.db.execute("SELECT DISTINCT entity_key FROM event_entities WHERE date = ?", (d,))}
            for table in ("days", "events", "event_entities"):
                self.db.execute(f"DELETE FROM {table} WHERE date = ?", (d,))
            self.db.execute("INSERT INTO days VALUES (?,?,?,?,?,?,?)", (
                d, day.start.isoformat(), day.end.isoformat(), datetime.now().astimezone().isoformat(),
                json.dumps(stats or {}, ensure_ascii=False, default=str),
                json.dumps(summary or {}, ensure_ascii=False, default=str),
                json.dumps(sources, ensure_ascii=False)))
            self.db.executemany("INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                (d, e.id, e.source, e.kind, e.ts, e.end, e.title, e.body, e.url, e.actor, int(is_my_action(e)),
                 int(bool(e.meta.get("via_agent"))), json.dumps(e.tags, ensure_ascii=False),
                 json.dumps(e.meta, ensure_ascii=False, default=str)) for e in events])
            self.db.executemany("INSERT OR REPLACE INTO event_entities VALUES (?,?,?,?)",
                                [(d, lk.event_id, lk.key, lk.role) for lk in links])
            # Best title per key: source-system title > page title from browser > nothing.
            best: dict[str, Any] = {}
            for lk in links:
                cur = best.get(lk.key)
                rank = (bool(lk.title) and not lk.weak_title, bool(lk.title), lk.role == "subject")
                if cur is None or rank > cur[0]:
                    best[lk.key] = (rank, lk)
            for (strong, _has, _subj), lk in best.values():
                self.db.execute(
                    "INSERT INTO entities(key, type, title, url, title_weak) VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                    "type = CASE WHEN entities.type LIKE 'gh_%' AND excluded.type LIKE 'gh_%' AND entities.title != '' "
                    "  THEN entities.type ELSE excluded.type END, "
                    "title = CASE WHEN excluded.title = '' THEN entities.title "
                    "  WHEN excluded.title_weak = 1 AND entities.title != '' AND entities.title_weak = 0 THEN entities.title "
                    "  ELSE excluded.title END, "
                    "title_weak = CASE WHEN excluded.title = '' THEN entities.title_weak "
                    "  WHEN excluded.title_weak = 1 AND entities.title != '' AND entities.title_weak = 0 THEN 0 "
                    "  ELSE excluded.title_weak END, "
                    "url = CASE WHEN excluded.url != '' THEN excluded.url ELSE entities.url END",
                    (lk.key, lk.type, lk.title, lk.url, int(not strong)))
            self._refresh_dates(touched | set(best))
        return len(links)

    def _refresh_dates(self, keys: set[str]) -> None:
        """first/last date of just these entities (a day only changes its own keys); orphans removed."""
        self.db.executemany(
            "UPDATE entities SET first_date = (SELECT MIN(date) FROM event_entities WHERE entity_key = ?), "
            "last_date = (SELECT MAX(date) FROM event_entities WHERE entity_key = ?) WHERE key = ?",
            [(k, k, k) for k in keys])
        self.db.execute("DELETE FROM entities WHERE first_date IS NULL")

    def stale_days(self, data_dir: Path) -> set[str]:
        """Cached days that are missing here or whose cache changed after they were stored."""
        have = {r["date"]: r["imported_at"] for r in self.db.execute("SELECT date, imported_at FROM days")}
        out = set()
        for p in _day_dirs(data_dir):
            got = have.get(p.name)
            mtime = datetime.fromtimestamp((p / "events.json").stat().st_mtime).astimezone()
            if not got or datetime.fromisoformat(got) < mtime:
                out.add(p.name)
        return out

    # ---------- read ----------
    def days_in(self, start: str, end: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM days WHERE date BETWEEN ? AND ? ORDER BY date", (start, end)).fetchall()

    def events_in(self, start: str, end: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM events WHERE date BETWEEN ? AND ? ORDER BY ts", (start, end)).fetchall()

    def entity_events(self, keys: Iterable[str]) -> list[sqlite3.Row]:
        """All events (any date) of these entities — for status, author and lifetime."""
        keys = list(keys)
        if not keys:
            return []
        q = ",".join("?" * len(keys))
        return self.db.execute(
            f"SELECT ee.entity_key, ee.role, e.* FROM event_entities ee JOIN events e "
            f"ON e.date = ee.date AND e.id = ee.event_id WHERE ee.entity_key IN ({q}) ORDER BY e.ts", keys).fetchall()

    def links_in(self, start: str, end: str) -> list[sqlite3.Row]:
        """Entity pairs that appear in the same event within the period, weighted by events."""
        return self.db.execute(
            "SELECT a.entity_key AS a, b.entity_key AS b, COUNT(*) AS n, COUNT(DISTINCT a.date) AS days "
            "FROM event_entities a JOIN event_entities b ON a.date = b.date AND a.event_id = b.event_id "
            "AND a.entity_key < b.entity_key WHERE a.date BETWEEN ? AND ? GROUP BY a.entity_key, b.entity_key",
            (start, end)).fetchall()

    def entity(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM entities WHERE key = ?", (key,)).fetchone()

    def info(self) -> dict[str, Any]:
        one = lambda q: self.db.execute(q).fetchone()[0]  # noqa: E731
        return {
            "path": str(self.path),
            "days": one("SELECT COUNT(*) FROM days"),
            "first": one("SELECT MIN(date) FROM days"),
            "last": one("SELECT MAX(date) FROM days"),
            "events": one("SELECT COUNT(*) FROM events"),
            "my_events": one("SELECT COUNT(*) FROM events WHERE mine = 1"),
            "entities": dict(self.db.execute("SELECT type, COUNT(*) FROM entities GROUP BY type ORDER BY 2 DESC").fetchall()),
        }


def _load(p: Path) -> Any:
    return json.loads(p.read_text()) if p.exists() else None


def _day_dirs(data_dir: Path) -> list[Path]:
    root = Path(data_dir).expanduser()
    if not root.is_dir():
        return []
    out = []
    for p in sorted(root.iterdir()):
        try:
            Date.fromisoformat(p.name)
        except ValueError:
            continue
        if (p / "events.json").exists():
            out.append(p)
    return out


def import_all(store: Store, data_dir: Path, day_start: str, extra_projects: Iterable[str] = (),
               only: set[str] | None = None) -> list[tuple[str, int, int | str]]:
    """(Re)import cached days (<data_dir>/<YYYY-MM-DD>/events.json). Returns (date, events, links | error).

    A broken day is reported and skipped; it must not block the rest of the history."""
    loaded, out = [], []
    for p in _day_dirs(data_dir):
        if only is not None and p.name not in only:
            continue
        try:
            events = [Event.from_dict(x) for x in _load(p / "events.json") or []]
            sources = {}
            for sp in sorted((p / "sources").glob("*.json")):
                try:
                    sources[sp.stem] = json.loads(sp.read_text()).get("status", "?")
                except (json.JSONDecodeError, OSError):
                    sources[sp.stem] = "?"
            loaded.append((Day.of(Date.fromisoformat(p.name), day_start=day_start), events,
                           _load(p / "stats.json"), _load(p / "summary.json"), sources))
        except Exception as e:  # noqa: BLE001
            out.append((p.name, 0, f"{type(e).__name__}: {e}"))
    # Jira projects are global: a key seen in Jira on one day makes it an issue on every day.
    projects = store.projects(extra_projects).union(*(known_projects(evs) for _, evs, *_ in loaded))
    for day, events, stats, summary, sources in loaded:
        try:
            out.append((day.iso, len(events), store.save_day(day, events, stats, summary, sources, projects)))
        except Exception as e:  # noqa: BLE001
            out.append((day.iso, len(events), f"{type(e).__name__}: {e}"))
    return sorted(out)
