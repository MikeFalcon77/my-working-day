"""Collectors by source name, derived from the provider registry (mwd.sources)."""

from __future__ import annotations

from typing import Any

from .base import CollectFn


def collectors() -> dict[str, CollectFn]:
    from .. import sources

    return {n: p.collect for n, p in sources.providers().items()}


def phase2() -> set[str]:
    """Second-phase sources get the first phase's events (cfg["_context_events"]) for discovery."""
    from .. import sources

    return {n for n, p in sources.providers().items() if p.phase == 2}


def __getattr__(name: str) -> Any:  # COLLECTORS / PHASE2 kept for callers that import them
    if name == "COLLECTORS":
        return collectors()
    if name == "PHASE2":
        return phase2()
    raise AttributeError(name)
