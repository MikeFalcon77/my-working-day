"""`mwd init`: first-time setup — creates ~/.config/mwd/personal.yaml with detected defaults."""

from __future__ import annotations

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
    return default if not answer else answer in ("y", "yes", "д", "да")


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
        print(f"{PERSONAL} уже есть. Перезаписать: mwd init --force. Проверить: mwd doctor")
        return 1
    d = detect()
    print("Настройка mwd. Enter — принять значение в скобках.\n")
    name = ask("Ваше имя (как в Teams/Outlook)", d["name"])
    email = ask("Рабочая почта", d["email"])
    github = ask("Логин GitHub", d["github"])
    tz = ask("Часовой пояс", d["timezone"])
    day_start = ask("Граница рабочего дня (работа до этого времени — это ещё вчера), HH:MM", "05:00")
    roots = _list(ask("Папки с git-репозиториями (через запятую)", ", ".join(d["git_roots"]) or "~/projects"))
    local = email.split("@")[0] if email else ""
    pattern_parts = [p for p in (github, local.replace(".", r"\.") + r"@" if local else "", name) if p]
    author_pattern = ask("Regex автора ваших коммитов", "|".join(pattern_parts))
    orgs = _list(ask("GitHub-организации, чьи PR считаются рабочими (через запятую)", github))

    print("\nИсточники:")
    sources = {
        "claude_code": yes("  Сессии Claude Code", d["claude"]),
        "codex": yes("  Сессии Codex", d["codex"]),
        "git": yes("  Локальные git-коммиты", bool(roots)),
        "github": yes("  GitHub (через gh)", d["gh"]),
        "browser": yes("  История Chrome (только рабочие домены)", d["chrome"]),
        "m365": yes("  Teams/Outlook (коннектор Microsoft 365 в claude.ai)", True),
    }
    corp = yes("  Корпоративные Jira/Confluence/Bitbucket (MCP, нужен VPN)", True)
    sources.update(jira=corp, confluence=corp, bitbucket=corp)
    sources["telegram"] = yes("  Telegram (нужны api_id/api_hash с my.telegram.org)", False)
    sources["discord"] = False

    jira_projects = _list(ask("Ключи ваших Jira-проектов (через запятую, можно пусто)", "")) if corp else []
    telegram: dict[str, Any] = {}
    if sources["telegram"]:
        telegram = {
            "include_groups": _list(ask("  Telegram: группы для учёта (точные названия, через запятую)", "")),
            "people_from_repos": _list(ask("  Telegram: «люди проекта» — GitHub org/repo (через запятую)", "")),
            "include_people": [], "exclude_chats": [], "people_local_repos": [], "include_incoming": False,
        }

    data = {
        "me": {"name": name, "email": email, "github": github, "git_author_pattern": author_pattern, "timezone": tz,
               "day_starts_at": day_start},
        "report": {"language": "ru", "llm": "claude"},
        "sources": sources,
        "git": {"roots": roots},
        "github": {"search_extra": "", "orgs_in_browser": orgs},
        "jira": {"projects": jira_projects},
        "bitbucket": {"repos": []},
        "teams": {"extra_chats": [], "broadcast_reply_window_h": 3},
        "mail": {"automated_senders": []},
        "telegram": telegram or {"include_groups": [], "include_people": [], "exclude_chats": [],
                                 "people_from_repos": [], "people_local_repos": [], "include_incoming": False},
    }
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    header = ("# Личные настройки mwd (создано `mwd init`). Описание всех ключей:\n"
              f"# {resources.files('mwd').joinpath('personal.example.yaml')}\n")
    PERSONAL.write_text(header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False))
    PERSONAL.chmod(0o600)
    print(f"\nСохранено: {PERSONAL}")

    if sources["telegram"]:
        env = CONFIG_DIR / ".env"
        if not env.exists():
            env.write_text("MWD_TELEGRAM_API_ID=\nMWD_TELEGRAM_API_HASH=\n")
            env.chmod(0o600)
        print(f"Telegram: впишите api_id/api_hash в {env}, затем: mwd telegram-login")

    if corp and shutil.which("claude"):
        offer_corp_mcp()
    print("\nДальше: mwd doctor  →  mwd run --open")
    return 0


def offer_corp_mcp() -> None:
    """Add the corp MCP servers to Claude Code (user scope) if they're missing."""
    cfg = load_config()
    present = _out(["claude", "mcp", "list"])
    missing = [(s["claude_server"], s["url"]) for n, s in cfg["sources"].items()
               if s.get("url") and s.get("claude_server") and f"{s['claude_server']}:" not in present]
    if not missing:
        return
    print("\nВ Claude Code не настроены MCP-серверы: " + ", ".join(m[0] for m in missing))
    if not yes("Добавить их (claude mcp add --scope user)?", True):
        for name, url in missing:
            print(f"  claude mcp add --scope user --transport http {name} {url}")
        return
    for name, url in missing:
        r = subprocess.run(["claude", "mcp", "add", "--scope", "user", "--transport", "http", name, url],
                           capture_output=True, text=True)
        print(f"  {name}: {'добавлен' if r.returncode == 0 else 'ошибка: ' + (r.stderr or r.stdout).strip()[:200]}")
    print("Авторизуйтесь в них один раз: запустите `claude`, команда /mcp → сервер → Authenticate (нужен VPN).")

