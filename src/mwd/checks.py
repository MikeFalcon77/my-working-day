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
ENV_KEYS = {"cfg", "personal", "identity", "data", "claude", "codex-cli", "gitbin", "net"}
ICON = {OK: "✅", WARN: "⚠️ ", FAIL: "❌", OFF: "⚪"}
COLOR = {OK: "\033[32m", WARN: "\033[33m", FAIL: "\033[31m", OFF: "\033[90m"}

TELEGRAM_HOWTO = "\n".join([
    "1) https://my.telegram.org → sign in with your phone number → \"API development tools\"",
    "2) create an app (any App title/Short name, Platform: Desktop) → copy api_id and api_hash",
    "3) in ~/.config/mwd/.env: MWD_TELEGRAM_API_ID=…  MWD_TELEGRAM_API_HASH=…",
    "4) mwd telegram-login   (in a normal terminal; the login code comes in Telegram)",
    "5) in personal.yaml: sources.telegram: true and a list of allowed chats (telegram.include_groups …)",
])
MCP_SERVER_FIX = {
    "failed": "server unreachable — check the network (and the VPN, if the server is internal); then `claude mcp list`",
    "auth": "sign-in needed: run `claude`, then /mcp → {server} → Authenticate",
    "missing": "server is not set up in Claude Code: `claude mcp add --transport http {server} <url>`",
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


CLAUDE_INSTALL = "install Claude Code: curl -fsSL https://claude.ai/install.sh | bash"


def _claude_auth() -> dict[str, Any] | None:
    code, out = _run(["claude", "auth", "status"], timeout=30)
    if code == 127:
        return None
    try:
        return json.loads(out[out.index("{"): out.rindex("}") + 1])
    except ValueError:
        return {"loggedIn": False}


def service_hosts(cfg: dict[str, Any], names: list[str]) -> dict[str, tuple[str, int]]:
    """Servers that enabled sources talk to: REST base (access = api) or MCP endpoint (access = mcp)."""
    hosts = {}
    for n in names:
        s = cfg["sources"].get(n, {})
        if not s.get("enabled"):
            continue
        if s.get("transport") == "api" and s.get("url"):
            u = urlparse(_api_base(n, s))
        elif s.get("mcp_url") and s.get("transport") in ("direct", "auto", "claude"):
            u = urlparse(s["mcp_url"])
        else:
            continue
        hosts[n] = (u.hostname or "", u.port or (80 if u.scheme == "http" else 443))
    return hosts


def _api_base(name: str, s: dict[str, Any]) -> str:
    from .rest_api import flavor_of

    if name == "bitbucket" and flavor_of(s) == "cloud":
        return s.get("api_url") or "https://api.bitbucket.org/2.0"
    return s["url"]


def _reachable(host: str, port: int, timeout: float = 4.0) -> str | None:
    """None if reachable, else a short reason."""
    try:
        socket.getaddrinfo(host, port)
    except socket.gaierror:
        return "DNS does not resolve"
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as e:
        return f"no connection ({type(e).__name__})"


def run_prereqs(cfg: dict[str, Any], names: list[str], backend: str) -> tuple[list[Check], dict[str, str]]:
    """Environment checks that every source depends on. Returns (checks, unreachable source -> reason)."""
    srcs = cfg["sources"]
    enabled = [n for n in names if srcs.get(n, {}).get("enabled")]
    uses_claude = backend == "claude" or any(srcs[n].get("transport") in ("claude", "auto") for n in enabled)
    out: list[Check] = []
    files = cfg.get("_config_files") or []
    out.append(Check("cfg", "Tech config", OK, ", ".join(files) if files else "built-in (no overrides)"))
    pfile = cfg.get("_personal_file")
    pwarn = cfg.get("_personal_warnings") or []
    if not pfile:
        out.append(Check("personal", "Personal settings", FAIL, "personal.yaml not found",
                         "mwd init  (asks a few questions and creates ~/.config/mwd/personal.yaml)"))
    else:
        out.append(Check("personal", "Personal settings", WARN if pwarn else OK, pfile,
                         ("unknown keys: " + "; ".join(pwarn)) if pwarn else None))
    ident = cfg.get("identity", {})
    yaml_key = {"email": "me.email", "name": "me.name", "github_login": "me.github"}
    missing = [yaml_key[k] for k in ("email", "name", "github_login") if not ident.get(k)]
    if missing:
        out.append(Check("identity", "Identity", FAIL, f"not set: {', '.join(missing)}",
                         f"fill in {pfile or 'personal.yaml'}: {', '.join(missing)}"))
    data_dir = Path(cfg["output"]["data_dir"]).expanduser()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write-test"
        probe.write_text("")
        probe.unlink()
    except OSError as e:
        out.append(Check("data", "Data folder", FAIL, f"{data_dir}: {e}", "check permissions or output.data_dir"))
    if uses_claude:
        auth = _claude_auth()
        if auth is None:
            out.append(Check("claude", "Claude Code CLI", FAIL, "claude not found in PATH", CLAUDE_INSTALL))
        elif not auth.get("loggedIn"):
            out.append(Check("claude", "Claude Code CLI", FAIL, "not signed in", "claude auth login"))
        elif "m365" in enabled and auth.get("authMethod") != "claude.ai":
            out.append(Check("claude", "Claude Code CLI", FAIL,
                             f"signed in with {auth.get('authMethod')}: the Microsoft 365 connector works only when signed in with claude.ai",
                             "claude auth logout && claude auth login (choose the claude.ai account)"))
        else:
            out.append(Check("claude", "Claude Code CLI", OK, f"signed in: {auth.get('authMethod')}"))
    if backend == "codex":
        code, _ = _run(["codex", "login", "status"])
        out.append(Check("codex-cli", "Codex CLI", OK if code == 0 else FAIL, "signed in" if code == 0 else "codex not available or not signed in",
                         None if code == 0 else "brew install codex && codex login"))
    if "git" in enabled and not shutil.which("git"):
        out.append(Check("gitbin", "git", FAIL, "git not found", "xcode-select --install"))
    hosts = service_hosts(cfg, enabled)
    unreachable: dict[str, str] = {}
    if hosts:
        with ThreadPoolExecutor(max_workers=4) as pool:
            reasons = dict(zip(sorted(set(hosts.values())), pool.map(lambda hp: _reachable(*hp), sorted(set(hosts.values())))))
        problems = {f"{h}:{p}": r for (h, p), r in reasons.items() if r}
        unreachable = {n: reasons[hp] for n, hp in hosts.items() if reasons[hp]}
        vpn_needed = sorted(n for n in unreachable if srcs[n].get("vpn"))
        fix = None
        if vpn_needed:
            fix = f"connect the VPN (needed for: {', '.join(vpn_needed)})"
        elif problems:
            fix = "check the server address (<service>.url / mcp_url in personal.yaml) and the network"
        out.append(Check("net", "Server access", FAIL if problems else OK,
                         "; ".join(f"{k} — {v}" for k, v in problems.items()) if problems
                         else ", ".join(sorted({h for h, _ in hosts.values()})), fix))
    return out, unreachable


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


def _unreachable_check(key: str, src: dict[str, Any], reason: str) -> Check:
    label = SOURCE_LABELS.get(key, key)
    fix = "connect the VPN" if src.get("vpn") else "check the address and the network"
    return Check(key, label, FAIL, f"server unreachable: {reason}", fix)


def _api_check(key: str, src: dict[str, Any]) -> Check:
    """access = api: address set, token present, token accepted (one cheap `who am I` request)."""
    from .rest_api import RestError, auth_mode, env_names, flavor_of, make_api

    label = SOURCE_LABELS.get(key, key)
    if not src.get("url"):
        return Check(key, label, FAIL, "server address not set", f"set {key}.url in personal.yaml (or run mwd init --force)")
    token_env, user_env = env_names(key, src)
    need = [token_env] + ([user_env] if auth_mode(src) == "basic" else [])
    kind = f"{flavor_of(src)}, {auth_mode(src)}"
    missing = [v for v in need if not os.environ.get(v)]
    if missing:
        return Check(key, label, FAIL, f"API ({kind}): missing {', '.join(missing)}",
                     f"add to ~/.config/mwd/.env: {'  '.join(v + '=…' for v in missing)}")
    try:
        me = make_api(key, {**src, "timeout_s": 15}, {"retries": 0}).me()
    except RestError as e:
        fix = "update the token in ~/.config/mwd/.env" if e.status in (401, 403) else (
            "connect the VPN" if src.get("vpn") else "check the address and the network")
        return Check(key, label, FAIL, f"API ({kind}): {str(e)[:160]}", fix)
    return Check(key, label, OK, f"API {src['url']} ({kind}), signed in: {me.get('name') or me.get('id')}")


def _mcp_check(key: str, src: dict[str, Any], mcp: dict[str, str]) -> Check:
    label = SOURCE_LABELS.get(key, key)
    server = src.get("claude_server", "")
    if key != "m365" and not src.get("mcp_url") and src.get("transport") != "claude":
        return Check(key, label, FAIL, "access: mcp, but mcp_url is not set", f"set {key}.mcp_url in personal.yaml")
    if src.get("transport", "auto") == "direct":
        return Check(key, label, WARN, f"direct → {src.get('mcp_url')}", "the direct transport is checked at run time")
    st = mcp.get(server)
    if st == "ok":
        return Check(key, label, OK, f"MCP \"{server}\" connected")
    reason = st or "missing"
    if server.startswith("claude.ai "):  # a claude.ai connector, not a local MCP server
        connector = server.removeprefix("claude.ai ")
        hint = (f"connect the connector: claude.ai → Settings → Connectors → {connector} → Connect "
                "(Claude Code must be signed in with the same claude.ai account)")
        if reason == "ok":
            return Check(key, label, OK, f"connector \"{connector}\" connected")
        if reason == "failed":
            return Check(key, label, WARN, f"connector \"{connector}\" did not answer the check — will try to collect anyway", hint)
        return Check(key, label, FAIL, f"connector \"{connector}\" {'needs sign-in' if reason == 'auth' else 'not connected'}", hint)
    if reason == "failed":  # may be transient (health check raced a reconnect): try anyway, collector reports
        return Check(key, label, WARN, f"MCP \"{server}\" did not answer the check — will try to collect anyway",
                     MCP_SERVER_FIX["failed"].format(server=server))
    return Check(key, label, FAIL, f"MCP \"{server}\": {reason}", MCP_SERVER_FIX[reason].format(server=server))


def _sessions_check(key: str, root: Path, pattern: str, day: Day, subdirs: list[Path] | None = None) -> Check:
    label = SOURCE_LABELS[key]
    if not root.exists():
        return Check(key, label, FAIL, f"no folder {root}", "install the tool and run it at least once")
    n = len(recent_files(subdirs or [root], pattern, day.start))
    return Check(key, label, OK if n else WARN, f"{n} session file(s) changed since {day.iso}" if n else "no sessions for the day")


def _github_check(cfg: dict[str, Any]) -> Check:
    code, out = _run(["gh", "auth", "status", "--hostname", "github.com"])
    if code == 127:
        return Check("github", "GitHub", FAIL, "gh not installed", "brew install gh && gh auth login")
    if code != 0:
        return Check("github", "GitHub", FAIL, "gh not signed in", "gh auth login")
    m = re.search(r"account (\S+)", out)
    login = m.group(1) if m else "?"
    want = cfg["identity"]["github_login"]
    if login.lower() != want.lower():
        return Check("github", "GitHub", WARN, f"gh is signed in as {login}, config says {want}",
                     "fix identity.github_login or run `gh auth switch`")
    return Check("github", "GitHub", OK, f"gh: {login}")


def _telegram_check(src: dict[str, Any]) -> Check:
    if not src.get("enabled"):
        return Check("telegram", "Telegram", OFF, "off", TELEGRAM_HOWTO)
    try:
        import telethon  # noqa: F401
    except ImportError:
        return Check("telegram", "Telegram", FAIL, "telethon not installed", "reinstall with the extra: uv tool install --force 'mwd[telegram] @ <whl>'")
    if not (os.environ.get("MWD_TELEGRAM_API_ID") and os.environ.get("MWD_TELEGRAM_API_HASH")):
        return Check("telegram", "Telegram", FAIL, "no api_id/api_hash", TELEGRAM_HOWTO)
    session = Path(src["session_file"]).expanduser().with_suffix(".session")
    if not session.exists():
        return Check("telegram", "Telegram", FAIL, "not signed in", "mwd telegram-login")
    # The file appears as soon as login starts; only Telegram can say whether it completed.
    try:
        who = asyncio.run(asyncio.wait_for(_telegram_whoami(src), 20))
    except Exception as e:  # noqa: BLE001
        return Check("telegram", "Telegram", WARN, f"could not check the session: {type(e).__name__}: {e}")
    if not who:
        return Check("telegram", "Telegram", FAIL, "session file exists, but sign-in is not finished",
                     "mwd telegram-login — enter your phone, the code from Telegram and the 2FA password (if on)")
    mode = "all chats"
    if src.get("include_groups") or src.get("include_people") or src.get("people_from_repos") or src.get("people_local_repos"):
        parts = [f"groups: {', '.join(src.get('include_groups', []))}" if src.get("include_groups") else "",
                 f"people from {', '.join(src.get('people_from_repos', []) + src.get('people_local_repos', []))}"
                 if (src.get("people_from_repos") or src.get("people_local_repos")) else ""]
        mode = "allow list — " + "; ".join(p for p in parts if p)
    return Check("telegram", "Telegram", OK, f"signed in as {who} · {mode}", "check which chats are included: mwd telegram-chats")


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
        return Check("llm", "Summary (LLM)", OFF, "off (--llm none)")
    if backend == "claude":
        code, out = _run(["claude", "--version"])
        if code:
            return Check("llm", "Summary (LLM)", FAIL, "claude CLI not found", "install Claude Code")
        return Check("llm", "Summary (LLM)", OK, f"{llm['claude_model']} · effort {llm['claude_effort']} · claude {out.split()[0]}")
    code, out = _run(["codex", "login", "status"])
    if code:
        return Check("llm", "Summary (LLM)", FAIL, "codex not signed in", "codex login")
    return Check("llm", "Summary (LLM)", OK, f"{llm['codex_model']} · effort {llm['codex_effort']} (codex)")


def run_checks(day: Day, cfg: dict[str, Any], names: list[str], backend: str) -> list[Check]:
    prereqs, unreachable = run_prereqs(cfg, names, backend)
    return prereqs + source_checks(day, cfg, names, backend, unreachable)


def source_checks(day: Day, cfg: dict[str, Any], names: list[str], backend: str,
                  unreachable: dict[str, str] | None = None) -> list[Check]:
    unreachable = unreachable or {}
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
                fix = "placeholder, collector not built yet" if n == "discord" else f"to turn on: sources.{n}: true in personal.yaml"
                checks.append(Check(n, label, OFF, "off", fix))
            elif n == "claude_code":
                checks.append(_sessions_check(n, Path(s["root"]).expanduser(), "*.jsonl", day))
            elif n == "codex":
                root = Path(s["root"]).expanduser()
                checks.append(_sessions_check(n, root, "rollout-*.jsonl", day, [root, root.parent / "archived_sessions"]))
            elif n == "git":
                from .collectors.git import find_repos

                repos = find_repos(s.get("roots", []), int(s.get("max_depth", 2)))
                checks.append(Check(n, label, OK if repos else FAIL, f"{len(repos)} repo(s) in {', '.join(s.get('roots', []))}",
                                    None if repos else "set git.roots in personal.yaml"))
            elif n == "browser":
                root = Path(s["chrome_dir"]).expanduser()
                hist = [h for h in root.glob("*/History")]
                if not hist:
                    checks.append(Check(n, label, FAIL, f"no Chrome history in {root}", "set browser.chrome_dir in personal.yaml"))
                else:
                    fresh = [h.parent.name for h in hist if h.stat().st_mtime >= day.start.timestamp()]
                    checks.append(Check(n, label, OK if fresh else WARN,
                                        f"Chrome: {len(hist)} profile(s), active today: {', '.join(fresh) or 'none'}"))
            elif n == "github":
                checks.append(f_gh.result())  # type: ignore[union-attr]
            elif n in unreachable:
                checks.append(_unreachable_check(n, s, unreachable[n]))
            elif n in ("jira", "confluence", "bitbucket") and s.get("transport") == "api":
                checks.append(_api_check(n, s))
            elif n in ("m365", "jira", "confluence", "bitbucket"):
                checks.append(_mcp_check(n, s, mcp))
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
    print("Environment:", file=stream)
    for c in env:
        show(c)
    print("Sources:", file=stream)
    for c in src:
        show(c)
    ready = sum(c.status in (OK, WARN) for c in src if c.key != "llm")
    failed = [c.label for c in checks if c.status == FAIL]
    print(f"  Ready to collect: {ready} source(s)" + (f"; not ready: {', '.join(failed)}" if failed else ""), file=stream)
