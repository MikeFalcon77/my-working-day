"""Personal settings (personal.yaml): who I am and my own choices, kept apart from technical config.

Precedence: default_config.toml < config.toml < personal.yaml.
Search order: --personal PATH, ~/.config/mwd/personal.yaml, ./personal.yaml (dev checkout).
Each YAML key maps to one place in the config; unknown keys are reported (typos must not be silent).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

CANDIDATES = [Path("~/.config/mwd/personal.yaml").expanduser(), Path("personal.yaml")]

# yaml path -> config path
MAPPING: dict[str, tuple[str, ...]] = {
    "me.name": ("identity", "name"),
    "me.email": ("identity", "email"),
    "me.github": ("identity", "github_login"),
    "me.git_author_pattern": ("sources", "git", "author_pattern"),
    "me.timezone": ("identity", "timezone"),
    "me.day_starts_at": ("identity", "day_starts_at"),
    "me.usual_hours": ("identity", "usual_hours"),
    "report.language": ("llm", "language"),
    "report.llm": ("llm", "backend"),
    "report.dir": ("output", "reports_dir"),
    "report.data_dir": ("output", "data_dir"),
    "report.db": ("output", "db"),
    "git.roots": ("sources", "git", "roots"),
    "github.search_extra": ("sources", "github", "search_extra"),
    "github.orgs_in_browser": ("identity", "github_orgs"),
    "jira.projects": ("sources", "jira", "projects"),
    "bitbucket.repos": ("sources", "bitbucket", "repos"),
    "teams.extra_chats": ("sources", "m365", "extra_chats"),
    "teams.broadcast_reply_window_h": ("sources", "m365", "broadcast_reply_window_h"),
    "teams.registry_days": ("sources", "m365", "registry_days"),
    "mail.automated_senders": ("sources", "m365", "_automated_senders"),
    "telegram.include_groups": ("sources", "telegram", "include_groups"),
    "telegram.include_people": ("sources", "telegram", "include_people"),
    "telegram.exclude_chats": ("sources", "telegram", "exclude_chats"),
    "telegram.people_from_repos": ("sources", "telegram", "people_from_repos"),
    "telegram.people_local_repos": ("sources", "telegram", "people_local_repos"),
    "telegram.include_incoming": ("sources", "telegram", "include_incoming"),
    "browser.chrome_dir": ("sources", "browser", "chrome_dir"),
}
SECTIONS_WITH_FREE_KEYS = {"sources"}  # sources.<name>: true/false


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
        return cfg
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping at top level")
    for key, value in _flatten(data).items():
        if key == "sources":
            for name, enabled in (value or {}).items():
                if name not in cfg["sources"]:
                    cfg["_personal_warnings"].append(f"sources.{name}: unknown source")
                    continue
                cfg["sources"][name]["enabled"] = bool(enabled)
        elif key in MAPPING:
            _set(cfg, MAPPING[key], value)
        else:
            cfg["_personal_warnings"].append(f"{key}: unknown setting (typo?)")
    tz = cfg.get("identity", {}).get("timezone")
    if tz:
        os.environ["TZ"] = tz  # read by timeutil.local_tz()
    _apply_derived(cfg)
    return cfg


def _apply_derived(cfg: dict[str, Any]) -> None:
    """Personal lists that feed technical rules."""
    m365 = cfg["sources"].get("m365", {})
    senders = m365.pop("_automated_senders", None)
    if senders:  # extra automated senders -> notification rule of mail_to_me
        for call in m365.get("calls", []):
            if call.get("id") == "mail_to_me":
                import re

                extra = "|".join(re.escape(s) for s in senders)
                call.setdefault("reclassify", []).insert(0, {
                    "field": "sender", "match": f"(?i)({extra})", "kind": "email_notification", "context_only": True})
    orgs = cfg.get("identity", {}).get("github_orgs")
    if orgs:  # which GitHub orgs/users count as work in browser history
        rules = [r for r in cfg["sources"]["browser"].get("rules", []) if r.get("site") != "github"]
        for org in orgs:
            rules.append({"site": "github", "like": f"https://github.com/{org}/%",
                          "pattern": rf"github\.com/({org}/[^/]+)/(pull|issues)/(\d+)", "id": r"\1#\3",
                          "kind": "gh_view", "label": "открыл GitHub"})
        cfg["sources"]["browser"]["rules"] = rules
