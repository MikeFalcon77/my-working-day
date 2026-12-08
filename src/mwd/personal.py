"""Personal settings (personal.yaml): who I am and my own choices, kept apart from technical config.

Precedence: default_config.toml < config.toml < personal.yaml.
Search order: --personal PATH, ~/.config/mwd/personal.yaml, ./personal.yaml (dev checkout).
Each YAML key maps to one place in the config; unknown keys are reported (typos must not be silent).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

CANDIDATES = [Path("~/.config/mwd/personal.yaml").expanduser(), Path("personal.yaml")]

# yaml path -> config path. Keys of a source live in its provider (Provider.personal_keys, service keys).
CORE_MAPPING: dict[str, tuple[str, ...]] = {
    "me.name": ("identity", "name"),
    "me.email": ("identity", "email"),
    "me.github": ("identity", "github_login"),
    "me.timezone": ("identity", "timezone"),
    "me.day_starts_at": ("identity", "day_starts_at"),
    "me.usual_hours": ("identity", "usual_hours"),
    "report.language": ("llm", "language"),
    "report.llm": ("llm", "backend"),
    "report.dir": ("output", "reports_dir"),
    "report.data_dir": ("output", "data_dir"),
    "report.db": ("output", "db"),
}
SECTIONS_WITH_FREE_KEYS = {"sources"}  # sources.<name>: true/false


def services() -> list[str]:
    """Sources reached over REST or MCP with an address (Jira, Confluence, Bitbucket, …)."""
    from . import sources

    return [n for n, p in sources.providers().items() if p.service]


def mapping() -> dict[str, tuple[str, ...]]:
    from . import sources
    from .sources.provider import SERVICE_KEYS

    out = dict(CORE_MAPPING)
    for name, p in sources.providers().items():
        out.update(p.personal_keys)
        if p.service:  # how each service is reached (see default_config.toml)
            for k in SERVICE_KEYS:
                out[f"{name}.{k}"] = ("sources", name, "claude_server" if k == "mcp_server" else k)
    return out




def find(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        if not p.exists():
            raise FileNotFoundError(p)
        return p
    return next((p for p in CANDIDATES if p.exists()), None)


def _flatten(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and key not in SECTIONS_WITH_FREE_KEYS:
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


def _set(cfg: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    cur = cfg
    for p in path[:-1]:
        cur = cur.setdefault(p, {})
    cur[path[-1]] = value


def apply(cfg: dict[str, Any], explicit: str | None = None) -> dict[str, Any]:
    path = find(explicit)
    cfg["_personal_file"] = str(path.resolve()) if path else None
    cfg["_personal_warnings"] = []
    if not path:
        _apply_services(cfg)
        return cfg
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping at top level")
    keys = mapping()
    for key, value in _flatten(data).items():
        if key == "sources":
            for name, enabled in (value or {}).items():
                if name not in cfg["sources"]:
                    cfg["_personal_warnings"].append(f"sources.{name}: unknown source")
                    continue
                cfg["sources"][name]["enabled"] = bool(enabled)
        elif key in keys:
            _set(cfg, keys[key], value)
        else:
            cfg["_personal_warnings"].append(f"{key}: unknown setting (typo?)")
    tz = cfg.get("identity", {}).get("timezone")
    if tz:
        os.environ["TZ"] = tz  # read by timeutil.local_tz()
    _apply_derived(cfg)
    return cfg


def host_path(url: str) -> str:
    """'https://host/ctx/' -> 'host/ctx' (how the server appears in links)."""
    u = urlparse(url)
    return (u.netloc + u.path).rstrip("/")


def service_rules(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Browser-history rules for the configured addresses (Jira / Confluence / Bitbucket / YouTrack / …)."""
    from . import sources

    return [r for p in sources.providers().values() if p.browser_rules for r in p.browser_rules(cfg)]


def _apply_services(cfg: dict[str, Any]) -> None:
    """access/url of each service -> transport, links, provider-specific derived settings, browser rules."""
    from . import sources

    me = cfg.get("identity", {}).get("email", "")
    names = services()
    for name in names:
        s = cfg["sources"].get(name)
        if s is None:
            continue
        s["_name"], s["_me_email"] = name, me
        url = (s.get("url") or "").rstrip("/")
        s["url"] = url
        if s.get("access", "api") == "mcp":
            # "claude" unless config.toml asked for direct MCP over HTTP (or auto = direct, then claude)
            s["transport"] = s.get("transport") if s.get("transport") in ("direct", "auto") else "claude"
        else:
            s["transport"] = "api"
    for name, p in sources.providers().items():
        if p.configure and name in cfg["sources"]:
            p.configure(cfg["sources"][name], cfg)
    browser = cfg["sources"].get("browser")
    if browser is not None:
        ruled = {n for n, p in sources.providers().items() if p.browser_rules}
        keep = [r for r in browser.get("rules", []) if r.get("site") not in ruled]
        browser["rules"] = keep + service_rules(cfg)


def _apply_derived(cfg: dict[str, Any]) -> None:
    """Personal lists that feed technical rules (each provider's configure_personal)."""
    from . import sources

    _apply_services(cfg)
    for p in sources.providers().values():
        if p.configure_personal:
            p.configure_personal(cfg)
