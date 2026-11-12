"""Pre-flight checklist: what is ready, what is not, and how to fix it."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .collectors.sessions_common import recent_files
from .stats import SOURCE_LABELS
from .timeutil import Day

OK, WARN, FAIL, OFF = "ok", "warn", "fail", "off"
ENV_KEYS = {"cfg", "personal", "identity", "data", "claude", "codex-cli", "gitbin", "vpn"}
ICON = {OK: "✅", WARN: "⚠️ ", FAIL: "❌", OFF: "⚪"}
COLOR = {OK: "\033[32m", WARN: "\033[33m", FAIL: "\033[31m", OFF: "\033[90m"}

TELEGRAM_HOWTO = "\n".join([
    "1) https://my.telegram.org → войти по номеру телефона → «API development tools»",
    "2) создать приложение (App title/Short name любые, Platform: Desktop) → скопировать api_id и api_hash",
    "3) в ~/.config/mwd/.env: MWD_TELEGRAM_API_ID=…  MWD_TELEGRAM_API_HASH=…",
    "4) mwd telegram-login   (в обычном терминале; код подтверждения придёт в Telegram)",
    "5) в personal.yaml: sources.telegram: true и белый список чатов (telegram.include_groups …)",
])
MCP_SERVER_FIX = {
    "failed": "сервер недоступен — проверьте VPN; затем `claude mcp list`",
    "auth": "нужна авторизация: запустите `claude`, команда /mcp → {server} → Authenticate",
    "missing": "сервер не настроен в Claude Code: `claude mcp add --transport http {server} <url>`",
}


@dataclass
class Check:
    key: str
    label: str
    status: str
    detail: str = ""
    fix: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    if not shutil.which(cmd[0]):
        return 127, f"{cmd[0]} not found"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, "timeout"


CLAUDE_INSTALL = "установить Claude Code: curl -fsSL https://claude.ai/install.sh | bash"


def _claude_auth() -> dict[str, Any] | None:
    code, out = _run(["claude", "auth", "status"], timeout=30)
    if code == 127:
        return None
    try:
        return json.loads(out[out.index("{"): out.rindex("}") + 1])
    except ValueError:
        return {"loggedIn": False}


def corp_hosts(cfg: dict[str, Any], names: list[str]) -> dict[str, tuple[str, int]]:
    hosts = {}
    for n in names:
        s = cfg["sources"].get(n, {})
        if s.get("enabled") and s.get("url"):
            u = urlparse(s["url"])
            hosts[n] = (u.hostname or "", u.port or 443)
    return hosts


def _reachable(host: str, port: int, timeout: float = 4.0) -> str | None:
    """None if reachable, else a short reason."""
    try:
        socket.getaddrinfo(host, port)
    except socket.gaierror:
        return "DNS не резолвится"
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as e:
        return f"нет соединения ({type(e).__name__})"


def run_prereqs(cfg: dict[str, Any], names: list[str], backend: str) -> tuple[list[Check], bool]:
    """Environment checks that every source depends on. Returns (checks, vpn_ok)."""
    srcs = cfg["sources"]
    enabled = [n for n in names if srcs.get(n, {}).get("enabled")]
    uses_claude = backend == "claude" or any(srcs[n].get("transport") in ("claude", "auto") for n in enabled if "transport" in srcs[n])
    out: list[Check] = []
    files = cfg.get("_config_files") or []
    out.append(Check("cfg", "Тех. конфиг", OK, ", ".join(files) if files else "встроенный (переопределений нет)"))
    pfile = cfg.get("_personal_file")
    pwarn = cfg.get("_personal_warnings") or []
    if not pfile:
        out.append(Check("personal", "Личные настройки", FAIL, "personal.yaml не найден",
                         "mwd init  (создаст ~/.config/mwd/personal.yaml по вопросам)"))
    else:
        out.append(Check("personal", "Личные настройки", WARN if pwarn else OK, pfile,
                         ("неизвестные ключи: " + "; ".join(pwarn)) if pwarn else None))
    ident = cfg.get("identity", {})
    yaml_key = {"email": "me.email", "name": "me.name", "github_login": "me.github"}
    missing = [yaml_key[k] for k in ("email", "name", "github_login") if not ident.get(k)]
    if missing:
        out.append(Check("identity", "Идентичность", FAIL, f"не заполнено: {', '.join(missing)}",
                         f"заполнить в {pfile or 'personal.yaml'}: {', '.join(missing)}"))
    data_dir = Path(cfg["output"]["data_dir"]).expanduser()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write-test"
        probe.write_text("")
        probe.unlink()
    except OSError as e:
        out.append(Check("data", "Каталог данных", FAIL, f"{data_dir}: {e}", "проверить права или output.data_dir"))
    if uses_claude:
        auth = _claude_auth()
        if auth is None:
            out.append(Check("claude", "Claude Code CLI", FAIL, "claude не найден в PATH", CLAUDE_INSTALL))
        elif not auth.get("loggedIn"):
            out.append(Check("claude", "Claude Code CLI", FAIL, "не выполнен вход", "claude auth login"))
        elif "m365" in enabled and auth.get("authMethod") != "claude.ai":
            out.append(Check("claude", "Claude Code CLI", FAIL,
                             f"вход через {auth.get('authMethod')}: коннектор Microsoft 365 доступен только при входе через claude.ai",
                             "claude auth logout && claude auth login (выбрать аккаунт claude.ai)"))
        else:
            out.append(Check("claude", "Claude Code CLI", OK, f"вход: {auth.get('authMethod')}"))
    if backend == "codex":
        code, _ = _run(["codex", "login", "status"])
        out.append(Check("codex-cli", "Codex CLI", OK if code == 0 else FAIL, "вход выполнен" if code == 0 else "codex недоступен или не авторизован",
                         None if code == 0 else "brew install codex && codex login"))
    if "git" in enabled and not shutil.which("git"):
        out.append(Check("gitbin", "git", FAIL, "git не найден", "xcode-select --install"))
    hosts = corp_hosts(cfg, enabled)
    vpn_ok = True
    if hosts:
        uniq = sorted(set(hosts.values()))
        problems = {f"{h}:{p}": r for h, p in uniq if (r := _reachable(h, p))}
        vpn_ok = not problems
        out.append(Check("vpn", "Корп. сеть (VPN)", OK if vpn_ok else FAIL,
                         "серверы доступны" if vpn_ok else "; ".join(f"{k} — {v}" for k, v in problems.items()),
                         None if vpn_ok else f"подключить корпоративный VPN (нужен для: {', '.join(sorted(hosts))})"))
    return out, vpn_ok


def mcp_statuses() -> dict[str, str]:
    """`claude mcp list` health check (no model call). Returns server -> ok|auth|failed."""
    code, out = _run(["claude", "mcp", "list"], timeout=60)
    status: dict[str, str] = {}
    for line in out.splitlines():
        m = re.match(r"^(.+?): .* - (✔|✓|!|✘|✗) (.*)$", line.strip())
        if m:
            sym = m.group(2)
            status[m.group(1)] = "ok" if sym in "✔✓" else "auth" if sym == "!" else "failed"
    return status


def _mcp_check(key: str, src: dict[str, Any], mcp: dict[str, str], vpn_ok: bool = True) -> Check:
    label = SOURCE_LABELS.get(key, key)
    server = src.get("claude_server", "")
    if src.get("url") and not vpn_ok:
        return Check(key, label, FAIL, "корпоративный MCP недоступен без VPN", "подключить корпоративный VPN")
    if src.get("transport", "auto") == "direct":
        return Check(key, label, WARN, f"direct → {src.get('url')}", "проверка direct-транспорта при запуске")
    st = mcp.get(server)
    if st == "ok":
        return Check(key, label, OK, f"MCP «{server}» подключён")
    reason = st or "missing"
    if server.startswith("claude.ai "):  # a claude.ai connector, not a local MCP server
        connector = server.removeprefix("claude.ai ")
        hint = (f"подключить коннектор: claude.ai → Settings → Connectors → {connector} → Connect "
                "(Claude Code должен быть залогинен тем же аккаунтом claude.ai)")
        if reason == "ok":
            return Check(key, label, OK, f"коннектор «{connector}» подключён")
        if reason == "failed":
            return Check(key, label, WARN, f"коннектор «{connector}» не ответил на проверку — попробуем собрать", hint)
        return Check(key, label, FAIL, f"коннектор «{connector}» {'требует авторизации' if reason == 'auth' else 'не подключён'}", hint)
    if reason == "failed":  # may be transient (health check raced a reconnect): try anyway, collector reports
        return Check(key, label, WARN, f"MCP «{server}» не ответил на проверку — попробуем собрать",
                     MCP_SERVER_FIX["failed"].format(server=server))
    return Check(key, label, FAIL, f"MCP «{server}»: {reason}", MCP_SERVER_FIX[reason].format(server=server))


def _sessions_check(key: str, root: Path, pattern: str, day: Day, subdirs: list[Path] | None = None) -> Check:
    label = SOURCE_LABELS[key]
    if not root.exists():
        return Check(key, label, FAIL, f"нет каталога {root}", "установите и запустите инструмент хотя бы раз")
    n = len(recent_files(subdirs or [root], pattern, day.start))
    return Check(key, label, OK if n else WARN, f"{n} файлов сессий изменено с {day.iso}" if n else "нет сессий за день")


def _github_check(cfg: dict[str, Any]) -> Check:
    code, out = _run(["gh", "auth", "status", "--hostname", "github.com"])
    if code == 127:
        return Check("github", "GitHub", FAIL, "gh не установлен", "brew install gh && gh auth login")
    if code != 0:
        return Check("github", "GitHub", FAIL, "gh не авторизован", "gh auth login")
    m = re.search(r"account (\S+)", out)
    login = m.group(1) if m else "?"
    want = cfg["identity"]["github_login"]
    if login.lower() != want.lower():
        return Check("github", "GitHub", WARN, f"gh вошёл как {login}, в конфиге {want}",
                     "поправьте identity.github_login или `gh auth switch`")
    return Check("github", "GitHub", OK, f"gh: {login}")


def _telegram_check(src: dict[str, Any]) -> Check:
    if not src.get("enabled"):
        return Check("telegram", "Telegram", OFF, "выключен", TELEGRAM_HOWTO)
    try:
        import telethon  # noqa: F401
    except ImportError:
        return Check("telegram", "Telegram", FAIL, "telethon не установлен", "переустановить с extra: uv tool install --force 'mwd[telegram] @ <whl>'")
    if not (os.environ.get("MWD_TELEGRAM_API_ID") and os.environ.get("MWD_TELEGRAM_API_HASH")):
        return Check("telegram", "Telegram", FAIL, "нет api_id/api_hash", TELEGRAM_HOWTO)
    session = Path(src["session_file"]).expanduser().with_suffix(".session")
    if not session.exists():
        return Check("telegram", "Telegram", FAIL, "не выполнен вход", "mwd telegram-login")
    # The file appears as soon as login starts; only Telegram can say whether it completed.
    try:
        who = asyncio.run(asyncio.wait_for(_telegram_whoami(src), 20))
    except Exception as e:  # noqa: BLE001
        return Check("telegram", "Telegram", WARN, f"не удалось проверить сессию: {type(e).__name__}: {e}")
    if not who:
        return Check("telegram", "Telegram", FAIL, "сессия есть, но вход не завершён",
                     "mwd telegram-login — ввести телефон, код из Telegram и пароль 2FA (если включён)")
    mode = "все чаты"
    if src.get("include_groups") or src.get("include_people") or src.get("people_from_repos") or src.get("people_local_repos"):
        parts = [f"группы: {', '.join(src.get('include_groups', []))}" if src.get("include_groups") else "",
                 f"люди из {', '.join(src.get('people_from_repos', []) + src.get('people_local_repos', []))}"
                 if (src.get("people_from_repos") or src.get("people_local_repos")) else ""]
        mode = "белый список — " + "; ".join(p for p in parts if p)
    return Check("telegram", "Telegram", OK, f"вошли как {who} · {mode}", "проверить отбор: mwd telegram-chats")


async def _telegram_whoami(src: dict[str, Any]) -> str | None:
    from .collectors.telegram import _client

    client = _client(src)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            return None
        me = await client.get_me()
        return f"{me.first_name or ''} (@{me.username})".strip() if me else "?"
    finally:
        await client.disconnect()


def _llm_check(cfg: dict[str, Any], backend: str) -> Check:
    llm = cfg["llm"]
    if backend == "none":
        return Check("llm", "Саммари (LLM)", OFF, "выключено (--llm none)")
    if backend == "claude":
        code, out = _run(["claude", "--version"])
        if code:
            return Check("llm", "Саммари (LLM)", FAIL, "claude CLI не найден", "установите Claude Code")
        return Check("llm", "Саммари (LLM)", OK, f"{llm['claude_model']} · effort {llm['claude_effort']} · claude {out.split()[0]}")
    code, out = _run(["codex", "login", "status"])
    if code:
        return Check("llm", "Саммари (LLM)", FAIL, "codex не авторизован", "codex login")
    return Check("llm", "Саммари (LLM)", OK, f"{llm['codex_model']} · effort {llm['codex_effort']} (codex)")


def run_checks(day: Day, cfg: dict[str, Any], names: list[str], backend: str) -> list[Check]:
    prereqs, vpn_ok = run_prereqs(cfg, names, backend)
    return prereqs + source_checks(day, cfg, names, backend, vpn_ok)


def source_checks(day: Day, cfg: dict[str, Any], names: list[str], backend: str, vpn_ok: bool) -> list[Check]:
    srcs = cfg["sources"]
    need_mcp = any(srcs.get(n, {}).get("enabled") and srcs[n].get("transport") in ("claude", "auto")
                   for n in names if n in ("m365", "jira", "confluence", "bitbucket"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_mcp = pool.submit(mcp_statuses) if need_mcp else None
        f_gh = pool.submit(_github_check, cfg) if "github" in names and srcs["github"].get("enabled") else None
        f_llm = pool.submit(_llm_check, cfg, backend)
        mcp = f_mcp.result() if f_mcp else {}
        checks: list[Check] = []
        for n in names:
            s = srcs.get(n, {})
            label = SOURCE_LABELS.get(n, n)
            if n == "telegram":
                checks.append(_telegram_check(s))
            elif not s.get("enabled"):
                fix = "заглушка, коллектор не реализован" if n == "discord" else f"включить: sources.{n}: true в personal.yaml"
                checks.append(Check(n, label, OFF, "выключен", fix))
            elif n == "claude_code":
                checks.append(_sessions_check(n, Path(s["root"]).expanduser(), "*.jsonl", day))
            elif n == "codex":
                root = Path(s["root"]).expanduser()
                checks.append(_sessions_check(n, root, "rollout-*.jsonl", day, [root, root.parent / "archived_sessions"]))
            elif n == "git":
                from .collectors.git import find_repos

                repos = find_repos(s.get("roots", []), int(s.get("max_depth", 2)))
                checks.append(Check(n, label, OK if repos else FAIL, f"{len(repos)} репозиториев в {', '.join(s.get('roots', []))}",
                                    None if repos else "указать git.roots в personal.yaml"))
            elif n == "browser":
                root = Path(s["chrome_dir"]).expanduser()
                hist = [h for h in root.glob("*/History")]
                if not hist:
                    checks.append(Check(n, label, FAIL, f"нет истории Chrome в {root}", "указать browser.chrome_dir в personal.yaml"))
                else:
                    fresh = [h.parent.name for h in hist if h.stat().st_mtime >= day.start.timestamp()]
                    checks.append(Check(n, label, OK if fresh else WARN,
                                        f"Chrome: {len(hist)} профил., активных за день: {', '.join(fresh) or 'нет'}"))
            elif n == "github":
                checks.append(f_gh.result())  # type: ignore[union-attr]
            elif n in ("m365", "jira", "confluence", "bitbucket"):
                checks.append(_mcp_check(n, s, mcp, vpn_ok))
        checks.append(f_llm.result())
    return checks


def print_checklist(checks: list[Check], stream=sys.stderr) -> None:
    color = stream.isatty()
    reset = "\033[0m" if color else ""
    dim = "\033[90m" if color else ""

    def show(c: Check) -> None:
        col = COLOR[c.status] if color else ""
        print(f"  {ICON[c.status]} {col}{c.label:<17}{reset} {c.detail}", file=stream)
        if c.fix and c.status in (FAIL, WARN, OFF):
            for i, line in enumerate(c.fix.splitlines()):
                print(f"       {dim}{'→' if i == 0 else ' '} {line}{reset}", file=stream)

    env = [c for c in checks if c.key in ENV_KEYS]
    src = [c for c in checks if c.key not in ENV_KEYS]
    print("Окружение:", file=stream)
    for c in env:
        show(c)
    print("Источники:", file=stream)
    for c in src:
        show(c)
    ready = sum(c.status in (OK, WARN) for c in src if c.key != "llm")
    failed = [c.label for c in checks if c.status == FAIL]
    print(f"  Готово к сбору: {ready} источн." + (f"; не готово: {', '.join(failed)}" if failed else ""), file=stream)
