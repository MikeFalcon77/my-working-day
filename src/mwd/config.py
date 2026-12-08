from __future__ import annotations

import os
import sys
import tomllib
from importlib import resources
from pathlib import Path
from typing import Any

USER_CONFIG = Path("~/.config/mwd/config.toml").expanduser()


def default_chrome_dir() -> str:
    if sys.platform == "darwin":
        return "~/Library/Application Support/Google/Chrome"
    if sys.platform.startswith("win"):
        return str(Path(os.environ.get("LOCALAPPDATA", "~/AppData/Local")) / "Google/Chrome/User Data")
    for name in ("google-chrome", "chromium", "google-chrome-beta"):
        if Path(f"~/.config/{name}").expanduser().is_dir():
            return f"~/.config/{name}"
    return "~/.config/google-chrome"


def deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(explicit: str | None = None, personal: str | None = None) -> dict[str, Any]:
    cfg = tomllib.loads(resources.files("mwd").joinpath("default_config.toml").read_text())
    cfg["sources"]["browser"]["chrome_dir"] = default_chrome_dir()  # OS-specific; overridable in config/personal
    paths = [Path(explicit)] if explicit else [USER_CONFIG, Path("config.toml")]
    loaded = []
    for p in paths:
        if p.exists():
            cfg = deep_merge(cfg, tomllib.loads(p.read_text()))
            loaded.append(str(p.resolve()))
        elif explicit:
            raise FileNotFoundError(p)
    cfg["_config_files"] = loaded
    from . import sources

    for name, p in sources.providers().items():  # a provider's own defaults under the TOML block (if any)
        cfg["sources"][name] = deep_merge({"enabled": False, **p.defaults}, cfg["sources"].get(name, {}))
    load_dotenv(Path(".env"))
    load_dotenv(Path("~/.config/mwd/.env").expanduser())  # installed tool: secrets live next to personal.yaml
    from .personal import apply

    return apply(cfg, personal)


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def render_template(value: Any, variables: dict[str, str]) -> Any:
    """Recursively substitute {name} placeholders in strings (unknown names are left as-is)."""
    if isinstance(value, str):
        out = value
        for k, v in variables.items():
            out = out.replace("{" + k + "}", v)
        return out
    if isinstance(value, dict):
        return {k: render_template(v, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [render_template(v, variables) for v in value]
    return value
