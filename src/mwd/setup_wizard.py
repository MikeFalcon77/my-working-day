"""`mwd init`: first-time setup — creates ~/.config/mwd/personal.yaml with detected defaults."""

from __future__ import annotations

import json
import shutil
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from .config import default_chrome_dir, load_config
from .timeutil import local_tz

CONFIG_DIR = Path("~/.config/mwd").expanduser()
PERSONAL = CONFIG_DIR / "personal.yaml"


def _out(cmd: list[str]) -> str:
    if not shutil.which(cmd[0]):
        return ""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def ask(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    try:
        answer = input(f"{question}{hint}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def yes(question: str, default: bool) -> bool:
    d = "Y/n" if default else "y/N"
    try:
        answer = input(f"{question} [{d}]: ").strip().lower()
    except EOFError:
        answer = ""
    return default if not answer else answer in ("y", "yes")


def _list(answer: str) -> list[str]:
    return [x.strip() for x in answer.split(",") if x.strip()]


def detect() -> dict[str, Any]:
    home = Path.home()
    return {
        "name": _out(["git", "config", "--global", "user.name"]),
        "email": _out(["git", "config", "--global", "user.email"]),
        "github": _out(["gh", "api", "user", "--jq", ".login"]),
        "timezone": str(local_tz()),
        "git_roots": [f"~/{p.name}" for p in (home / d for d in ("projects", "src", "code", "work", "dev", "repos"))
                      if p.is_dir()],
        "claude": (home / ".claude" / "projects").is_dir(),
        "codex": (home / ".codex" / "sessions").is_dir(),
        "gh": bool(shutil.which("gh")),
        "chrome": Path(default_chrome_dir()).expanduser().is_dir(),
    }


def cmd_init(args) -> int:
    if PERSONAL.exists() and not args.force:
        print(f"{PERSONAL} already exists. To overwrite: mwd init --force. To check: mwd doctor")
        return 1
    d = detect()
    print("mwd setup. Press Enter to accept the value in brackets.\n")
    name = ask("Your name (as in Teams/Outlook)", d["name"])
    email = ask("Work email", d["email"])
    github = ask("GitHub login", d["github"])
    tz = ask("Time zone", d["timezone"])
    day_start = ask("Day starts at (work before this time counts as the day before), HH:MM", "05:00")
    roots = _list(ask("Folders with git repos (comma-separated)", ", ".join(d["git_roots"]) or "~/projects"))
    local = email.split("@")[0] if email else ""
    pattern_parts = [p for p in (github, local.replace(".", r"\.") + r"@" if local else "", name) if p]
    author_pattern = ask("Regex for the author of your commits", "|".join(pattern_parts))
    orgs = _list(ask("GitHub orgs whose PRs count as work (comma-separated)", github))

    print("\nSources:")
    from . import sources as registry

    provs = registry.providers()
    answers = d | {"roots": roots}
    sources: dict[str, bool] = {}
    services: dict[str, dict[str, Any]] | None = None
    for n, p in provs.items():
        if p.service:
            if services is None:
                services = ask_services()  # all REST/MCP services in one block, at the first one
            sources[n] = n in services
        elif p.init_question:
            default = p.init_default(answers) if callable(p.init_default) else bool(p.init_default)
            sources[n] = yes(f"  {p.init_question}", default)
        else:
            sources[n] = False
    services = services or {}
    # personal.yaml sections: each provider's defaults, the service answers, then follow-up questions of the
    # sources turned on (Jira projects, Telegram chats…)
    sections: dict[str, dict[str, Any]] = {}
    env_vars: list[str] = []
    for n, p in provs.items():
        for sec, val in p.init_sections.items():
            sections[sec] = json.loads(json.dumps(val))
        if p.service:
            sections[n] = {**services.get(n, {}), **sections.get(n, {})}
        if sources.get(n) and p.init_details:
            section, env = p.init_details(ask, yes)
            # key order: service answers, then the answers to the details, then remaining defaults
            rest = {k: v for k, v in sections.get(n, {}).items() if k not in section}
            answers_first = {k: v for k, v in rest.items() if k in services.get(n, {})}
            sections[n] = {**answers_first, **section, **{k: v for k, v in rest.items() if k not in answers_first}}
            env_vars += env

    data = {
        "me": {"name": name, "email": email, "github": github, "git_author_pattern": author_pattern, "timezone": tz,
               "day_starts_at": day_start},
        "report": {"language": "en", "llm": "claude"},
        "sources": sources,
        "git": {"roots": roots},
        "github": {"search_extra": "", "orgs_in_browser": orgs},
        **sections,
    }
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    header = ("# mwd personal settings (created by `mwd init`). All keys are described in:\n"
              f"# {resources.files('mwd').joinpath('personal.example.yaml')}\n")
    PERSONAL.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    PERSONAL.chmod(0o600)
    print(f"\nSaved: {PERSONAL}")

    env = CONFIG_DIR / ".env"
    api_vars = [v for svc, e in services.items() if e["access"] == "api" for v in _api_env_vars(svc, e)]
    if api_vars:
        _ensure_env(env, api_vars)
        print(f"API tokens: put {', '.join(api_vars)} in {env}")
    if env_vars:
        _ensure_env(env, env_vars)
    for n, p in provs.items():
        if sources.get(n) and p.init_hint:
            print(p.init_hint.format(env=env))

    if any(e["access"] == "mcp" for e in services.values()) and shutil.which("claude"):
        offer_mcp_servers()
    print("\nNext: mwd doctor  →  mwd run --open")
    return 0


def ask_services() -> dict[str, dict[str, Any]]:
    """REST/MCP services (Jira / Confluence / Bitbucket / …): address, access (REST API or MCP), VPN."""
    from . import sources as registry

    svcs = [p for p in registry.providers().values() if p.service]
    print(f"\n{' / '.join(p.label for p in svcs)} — access via REST API (token) or via an MCP server:")
    out: dict[str, dict[str, Any]] = {}
    for p in svcs:
        svc, label, example = p.name, p.label, p.service_example
        if not yes(f"  {label}", False):
            continue
        entry: dict[str, Any] = {"url": ask(f"    address ({example})", "").rstrip("/")}
        access = ask("    access: api — REST API with a token, mcp — MCP server", "api").strip().lower()
        entry["access"] = "mcp" if access.startswith("m") else "api"
        if entry["access"] == "mcp":
            entry["mcp_url"] = ask("    MCP server address (can be empty if Claude Code already has it)", "")
            entry["mcp_server"] = ask("    server name in Claude Code (`claude mcp list`)", svc)
        entry["vpn"] = yes("    server is reachable only through a VPN?", False)
        out[svc] = entry
    return out


def _api_env_vars(svc: str, entry: dict[str, Any]) -> list[str]:
    from .rest_api import auth_mode, env_names

    token, user = env_names(svc, entry)
    return [token] + ([user] if auth_mode(entry) == "basic" else [])


def _ensure_env(env: Path, keys: list[str]) -> None:
    """Add empty KEY= lines for missing keys; the file stays private (0600)."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    text = env.read_text() if env.exists() else ""
    have = {line.split("=", 1)[0].strip() for line in text.splitlines() if "=" in line}
    add = [k for k in keys if k not in have]
    if add or not env.exists():
        env.write_text(text + ("" if not text or text.endswith("\n") else "\n") + "".join(f"{k}=\n" for k in add))
    env.chmod(0o600)


def offer_mcp_servers() -> None:
    """Add MCP servers of `access: mcp` services to Claude Code (user scope) if they're missing."""
    cfg = load_config()
    present = _out(["claude", "mcp", "list"])
    missing = [(s["claude_server"], s["mcp_url"]) for n, s in cfg["sources"].items()
               if s.get("enabled") and s.get("access") == "mcp" and s.get("mcp_url") and s.get("claude_server")
               and f"{s['claude_server']}:" not in present]
    if not missing:
        return
    print("\nThese MCP servers are not set up in Claude Code: " + ", ".join(m[0] for m in missing))
    if not yes("Add them (claude mcp add --scope user)?", True):
        for name, url in missing:
            print(f"  claude mcp add --scope user --transport http {name} {url}")
        return
    for name, url in missing:
        r = subprocess.run(["claude", "mcp", "add", "--scope", "user", "--transport", "http", name, url],
                           capture_output=True, text=True)
        print(f"  {name}: {'added' if r.returncode == 0 else 'error: ' + (r.stderr or r.stdout).strip()[:200]}")
    print("Sign in to them once: run `claude`, then /mcp → server → Authenticate.")

