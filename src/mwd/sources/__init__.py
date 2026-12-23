"""Registry of providers. To add a source: write its collector module with a `PROVIDER` and list it here.

Loaded lazily (providers() on first use), so collector modules can import mwd.sources.classes and
mwd.sources.provider without an import cycle.
"""

from __future__ import annotations

from dataclasses import replace
from functools import cache
from importlib import import_module
from typing import TYPE_CHECKING, Any

from .classes import KINDS, Kind  # noqa: F401  (KINDS re-exported)
from .provider import EntityType, Provider

if TYPE_CHECKING:
    from ..models import Event

# Collection order (and the default order of `mwd run` / `mwd doctor`); the report uses Provider.order.
MODULES = [
    "claude_code", "codex", "git", "github", "browser", "m365", "jira", "youtrack", "confluence", "bitbucket", "telegram", "zulip", "discord",
    "mac_activity",
]
_extra: list[Provider] = []  # registered at run time (tests, plugins)


@cache
def _builtin() -> tuple[Provider, ...]:
    return tuple(import_module(f"mwd.collectors.{m}").PROVIDER for m in MODULES)


def providers() -> dict[str, Provider]:
    return {p.name: p for p in (*_builtin(), *_extra)}


def register(p: Provider) -> None:
    """Add a provider at run time (a plugin or a test). Same name replaces."""
    unregister(p.name)
    _extra.append(p)


def unregister(name: str) -> None:
    _extra[:] = [p for p in _extra if p.name != name]


def all_kinds() -> dict[str, Kind]:
    return KINDS


def kind_of(e: "Event | str", source: str | None = None) -> Kind | None:
    """Meaning of an event's kind; for an unknown kind, its provider's default_kind (if any)."""
    name = e if isinstance(e, str) else e.kind
    k = KINDS.get(name)
    if k is None:
        p = providers().get(source or ("" if isinstance(e, str) else e.source))
        if p and p.default_kind:
            k = replace(KINDS[p.default_kind], name=name)
    return k


def classes_of(p: Provider) -> list[str]:
    """Classes a provider emits, in first-seen order."""
    return list(dict.fromkeys(KINDS[k].cls for k in p.kinds if k in KINDS))


def get(name: str) -> Provider | None:
    return providers().get(name)


def labels() -> dict[str, str]:
    """Display labels, in display order."""
    ps = providers()
    return {n: ps[n].label for n in order()}


def order() -> list[str]:
    """Display order: Provider.order, then registration order."""
    ps = list(providers().values())
    return [p.name for p in sorted(ps, key=lambda p: (p.order, ps.index(p)))]


def entity_types() -> dict[str, EntityType]:
    return {t: et for p in providers().values() for t, et in p.entity_types.items()}


def prefixes(*roles: str) -> set[str]:
    return {et.prefix for et in entity_types().values() if not roles or et.role in roles}


def issue_key_sources() -> set[str]:
    """Providers whose issue ids look like ABC-123 (Jira, YouTrack)."""
    return {p.name for p in providers().values() if p.issue_keys}


def ticket_prefix(name: str) -> str | None:
    """Entity prefix of an issue-key tracker's tickets (jira, yt): it qualifies its project keys."""
    p = providers().get(name)
    if not (p and p.issue_keys):
        return None
    return next((et.prefix for et in p.entity_types.values() if et.role == "ticket"), None)


def owns(prefix: str, project: str, projects: "set[str] | list[str]") -> bool:
    """Is ABC a project of the tracker with this entity prefix? Project sets hold bare keys ("ABC": an issue
    key project) and qualified ones ("jira:ABC": whose it is). A project no tracker claims counts for all."""
    if project not in projects:
        return False
    return f"{prefix}:{project}" in projects or not any(x.endswith(":" + project) for x in projects)


def configured_projects(cfg: dict[str, Any]) -> list[str]:
    """Project keys from the settings of every issue-key tracker (jira.projects, …): bare and qualified."""
    out: list[str] = []
    for p in providers().values():
        if p.projects:
            pre = ticket_prefix(p.name)
            for x in p.projects(cfg):
                out += [y for y in (x, f"{pre}:{x}" if pre else None) if y and y not in out]
    return out

