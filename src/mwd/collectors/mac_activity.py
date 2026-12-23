"""When I used this Mac (keyboard / mouse), from the macOS power log (`pmset -g log`).

A cross-check of my active time, and the times the Mac slept (nothing of mine counts then):
  WindowServer "UserIsActive"  Created / TurnedOn = I touched the keyboard or mouse,
                               TimedOut / Released = no input for a while
  "Display is turned off", "Entering Sleep"  end any stretch; Sleep .. Wake / "Display is turned on" = asleep
macOS keeps this log for about a week: run mwd daily, older days have no Mac data.
"""

from __future__ import annotations

import re
import subprocess
import sys
from datetime import datetime
from typing import Any

from ..models import Event, SourceResult, stable_id
from ..timeutil import Day, to_local_iso

LINE_RE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}) (\S+)\s+(.*)$")
ACTIVE_ON = re.compile(r"WindowServer\)\s+(Created|TurnedOn)\s+UserIsActive")
ACTIVE_OFF = re.compile(r"WindowServer\)\s+(TimedOut|Released|TurnedOff)\s+UserIsActive")

Interval = tuple[datetime, datetime]


def parse(text: str) -> tuple[list[Interval], list[Interval], datetime | None]:
    """(stretches of keyboard/mouse use, intervals asleep or with the display off, first time in the log)."""
    active: list[Interval] = []
    asleep: list[Interval] = []
    on: datetime | None = None    # start of the current active stretch
    down: datetime | None = None  # start of the current sleep / display-off interval
    first: datetime | None = None
    for line in text.splitlines():
        m = LINE_RE.match(line)
        if not m:
            continue
        t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S %z")
        first = first or t
        kind, rest = m.group(2), m.group(3)
        going_down = (kind == "Sleep" and rest.startswith("Entering Sleep")) or "Display is turned off" in rest
        if ACTIVE_ON.search(rest):
            on = on or t
        elif (ACTIVE_OFF.search(rest) or going_down) and on is not None:
            active.append((on, t))
            on = None
        if going_down:
            down = down or t
        elif down is not None and ("Display is turned on" in rest or (kind == "Wake" and "DarkWake" not in rest)):
            asleep.append((down, t))
            down = None
    now = datetime.now().astimezone()
    if on is not None:
        active.append((on, now))
    if down is not None:
        asleep.append((down, now))
    return active, asleep, first


def _clip(iv: list[Interval], day: Day) -> list[Interval]:
    return [(max(a, day.start), min(b, day.end)) for a, b in iv if b > day.start and a < day.end and b > a]


def read_log(timeout: float = 60) -> str:
    return subprocess.run(["pmset", "-g", "log"], capture_output=True, text=True, timeout=timeout).stdout


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any], log: str | None = None) -> SourceResult:
    res = SourceResult("mac_activity")
    if log is None:
        if sys.platform != "darwin":
            res.status = "error"
            res.warnings.append("macOS only (pmset)")
            return res
        log = read_log(float(src.get("timeout_s", 60)))
    active, asleep, first = parse(log)
    if first is None:
        res.status = "error"
        res.warnings.append("pmset -g log returned nothing")
        return res
    if first > day.start:
        res.status = "partial"
        res.warnings.append(f"macOS power log starts at {first:%Y-%m-%d %H:%M}: the day before that has no Mac data "
                            "(macOS keeps about a week)")
    act, slp = _clip(active, day), _clip(asleep, day)
    if not act and not slp:
        return res
    minutes = round(sum((b - a).total_seconds() for a, b in act) / 60)
    res.events.append(Event(
        id=stable_id("mac_activity", day.start.isoformat()), source="mac_activity", kind="presence",
        ts=to_local_iso(act[0][0] if act else slp[0][0]), end=to_local_iso(act[-1][1] if act else slp[-1][1]),
        title=f"At the Mac: {minutes // 60}h{minutes % 60:02d}m of keyboard/mouse use in {len(act)} stretches",
        meta={"spans": [[to_local_iso(a), to_local_iso(b)] for a, b in act],
              "asleep": [[to_local_iso(a), to_local_iso(b)] for a, b in slp],
              "minutes": minutes, "context_only": True},
    ))
    return res


# ------------------------------------------------------------------ provider
from ..sources.provider import Provider  # noqa: E402


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import FAIL, OK, WARN, Check

    if sys.platform != "darwin":
        return Check(name, "Mac activity", FAIL, "macOS only", "sources.mac_activity: false in personal.yaml")
    try:
        _, _, first = parse(read_log(30))
    except (OSError, subprocess.SubprocessError) as e:
        return Check(name, "Mac activity", FAIL, f"pmset -g log failed: {e}")
    if first is None:
        return Check(name, "Mac activity", FAIL, "pmset -g log returned nothing")
    if first > ctx.day.start:
        return Check(name, "Mac activity", WARN, f"power log starts {first:%Y-%m-%d %H:%M}, after this day",
                     "macOS keeps about a week of it: run mwd daily")
    return Check(name, "Mac activity", OK, f"power log since {first:%Y-%m-%d}")


PROVIDER = Provider(
    name="mac_activity", label="Mac activity", collect=collect, order=90,
    kinds=["presence"],
    defaults={"enabled": sys.platform == "darwin", "timeout_s": 60},
    check=_check,
)
