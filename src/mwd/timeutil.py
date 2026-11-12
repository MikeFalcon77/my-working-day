from __future__ import annotations

from dataclasses import dataclass
import os
from datetime import date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@lru_cache(maxsize=1)
def local_tz() -> tzinfo:
    """The system IANA zone (DST-aware), e.g. Europe/Berlin; falls back to the current fixed offset."""
    name = os.environ.get("TZ")
    if not name:
        target = os.path.realpath("/etc/localtime")
        name = target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else None
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    tz = datetime.now().astimezone().tzinfo
    assert tz is not None
    return tz


@dataclass(frozen=True)
class Day:
    """A WORKING day in the local timezone, as a half-open [start, end) interval.

    `day_start` ("HH:MM") is when the working day begins. With "05:00", the day 2026-11-10 runs from
    10.11 05:00 to 11.11 05:00 — night work after midnight belongs to the day it continues.
    """

    date: date
    start: datetime
    end: datetime

    @classmethod
    def of(cls, d: date, tz: tzinfo | None = None, day_start: str = "00:00") -> "Day":
        tz = tz or local_tz()
        hh, mm = parse_hhmm(day_start)
        # Wall-clock boundaries in a DST-aware zone: a DST-switch day is 23 or 25 hours long.
        start = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
        nd = d + timedelta(days=1)
        end = datetime(nd.year, nd.month, nd.day, hh, mm, tzinfo=tz)
        return cls(d, start, end)

    @classmethod
    def parse(cls, s: str | None, day_start: str = "00:00") -> "Day":
        hh, mm = parse_hhmm(day_start)
        # "today" at 01:30 with a 05:00 boundary is still yesterday's working day.
        today = (datetime.now(local_tz()) - timedelta(hours=hh, minutes=mm)).date()
        if not s or s == "today":
            return cls.of(today, day_start=day_start)
        if s == "yesterday":
            return cls.of(today - timedelta(days=1), day_start=day_start)
        return cls.of(date.fromisoformat(s), day_start=day_start)

    def contains(self, dt: datetime | None) -> bool:
        return dt is not None and self.start <= dt < self.end

    @property
    def iso(self) -> str:
        return self.date.isoformat()

    def template_vars(self) -> dict[str, str]:
        utc_start = self.start.astimezone(timezone.utc)
        utc_end = self.end.astimezone(timezone.utc)
        return {
            "date": self.iso,
            "next_date": (self.date + timedelta(days=1)).isoformat(),
            "prev_date": (self.date - timedelta(days=1)).isoformat(),
            # first calendar date NOT touched by the working day (for date-only query languages)
            "after_end_date": (self.end.date() + timedelta(days=1 if self.end.time() != datetime.min.time() else 0)).isoformat(),
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "start_utc": utc_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_utc": utc_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            # Jira/Confluence query languages want "yyyy-MM-dd HH:mm" in the user's server tz;
            # date-only bounds are the safest common denominator.
            "jql_start": self.iso,
            "jql_end": (self.date + timedelta(days=1)).isoformat(),
        }


def parse_hhmm(value: str | None) -> tuple[int, int]:
    h, _, m = (value or "00:00").partition(":")
    hh, mm = int(h), int(m or 0)
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError(f"bad day_starts_at {value!r}, expected HH:MM")
    return hh, mm


def parse_ts(value: str | int | float | None, assume_tz: tzinfo = timezone.utc) -> datetime | None:
    """Parse ISO strings (with 'Z', 7-digit fractions, or no offset) and epoch seconds/millis."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v > 1e12:
            v /= 1000.0
        return datetime.fromtimestamp(v, tz=timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Graph returns 7 fractional digits; Python accepts at most 6.
    if "." in s:
        head, _, rest = s.partition(".")
        frac = ""
        i = 0
        while i < len(rest) and rest[i].isdigit():
            frac += rest[i]
            i += 1
        s = f"{head}.{frac[:6].ljust(6, '0')}{rest[i:]}" if frac else head + rest[i:]
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=assume_tz)
    return dt


def to_local_iso(dt: datetime) -> str:
    return dt.astimezone(local_tz()).isoformat(timespec="seconds")
