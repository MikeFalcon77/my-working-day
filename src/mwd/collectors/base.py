from __future__ import annotations

import time
import traceback
from typing import Any, Callable

from ..models import SourceResult
from ..timeutil import Day

CollectFn = Callable[[Day, dict[str, Any], dict[str, Any]], SourceResult]


def run_collector(name: str, fn: CollectFn, day: Day, cfg: dict[str, Any]) -> SourceResult:
    """Run one collector in isolation: failures become an error status, never an exception."""
    src_cfg = cfg["sources"].get(name, {})
    if not src_cfg.get("enabled", False):
        return SourceResult(name, status="disabled")
    t0 = time.monotonic()
    try:
        res = fn(day, src_cfg, cfg)
    except Exception as e:  # noqa: BLE001
        res = SourceResult(name, status="error", warnings=[f"{type(e).__name__}: {e}", traceback.format_exc(limit=3)])
    res.duration_s = time.monotonic() - t0
    res.events.sort(key=lambda e: e.ts)
    return res


def get_path(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
        if cur is None:
            return None
    return cur


def first_path(obj: Any, paths: list[str] | str | None) -> tuple[Any, str | None]:
    if not paths:
        return None, None
    for p in [paths] if isinstance(paths, str) else paths:
        v = get_path(obj, p)
        if v not in (None, "", [], {}):
            return v, p
    return None, None
