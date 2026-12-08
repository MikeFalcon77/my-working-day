"""Pre-flight checklist: what is ready, what is not, and how to fix it."""

from __future__ import annotations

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

from . import sources
from .collectors.sessions_common import recent_files
from .sources.provider import CheckCtx
from .timeutil import Day

OK, WARN, FAIL, OFF = "ok", "warn", "fail", "off"
ENV_KEYS = {"cfg", "personal", "identity", "data", "claude", "codex-cli", "gitbin", "net"}
ICON = {OK: "✅", WARN: "⚠️ ", FAIL: "❌", OFF: "⚪"}
COLOR = {OK: "\033[32m", WARN: "\033[33m", FAIL: "\033[31m", OFF: "\033[90m"}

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
    p = sources.get(name)
    return p.api_base(s) if p and p.api_base else s["url"]


def _label(key: str) -> str:
    return sources.labels().get(key, key)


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
    provs = sources.providers()
    connectors = [provs[n].claude_ai_connector for n in enabled if n in provs and provs[n].claude_ai_connector]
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
        elif connectors and auth.get("authMethod") != "claude.ai":
            out.append(Check("claude", "Claude Code CLI", FAIL,
                             f"signed in with {auth.get('authMethod')}: the {', '.join(connectors)} connector works only when signed in with claude.ai",
                             "claude auth logout && claude auth login (choose the claude.ai account)"))
        else:
            out.append(Check("claude", "Claude Code CLI", OK, f"signed in: {auth.get('authMethod')}"))
    if backend == "codex":
        code, _ = _run(["codex", "login", "status"])
        out.append(Check("codex-cli", "Codex CLI", OK if code == 0 else FAIL, "signed in" if code == 0 else "codex not available or not signed in",
                         None if code == 0 else "brew install codex && codex login"))
    for n in enabled:  # binaries a source needs (git, …)
        req = provs[n].requires_bin if n in provs else None
        if req and not shutil.which(req[0]):
            out.append(Check(f"{req[0]}bin", req[0], FAIL, f"{req[0]} not found", req[1]))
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
    label = _label(key)
    fix = "connect the VPN" if src.get("vpn") else "check the address and the network"
    return Check(key, label, FAIL, f"server unreachable: {reason}", fix)


def _api_check(key: str, src: dict[str, Any]) -> Check:
    """access = api: address set, token present, token accepted (one cheap `who am I` request)."""
    from .rest_api import RestError, auth_mode, env_names, flavor_of, make_api

    label = _label(key)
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
    label = _label(key)
    server = src.get("claude_server", "")
    p = sources.get(key)
    if p and p.service and not src.get("mcp_url") and src.get("transport") != "claude":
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
    label = _label(key)
    if not root.exists():
        return Check(key, label, FAIL, f"no folder {root}", "install the tool and run it at least once")
    n = len(recent_files(subdirs or [root], pattern, day.start))
    return Check(key, label, OK if n else WARN, f"{n} session file(s) changed since {day.iso}" if n else "no sessions for the day")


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
    provs = sources.providers()
    # REST/MCP services use the generic check; it needs `claude mcp list` when one goes through Claude
    need_mcp = any(srcs.get(n, {}).get("enabled") and srcs[n].get("transport") in ("claude", "auto")
                   for n in names if n in provs and not provs[n].check)
    with ThreadPoolExecutor(max_workers=4) as pool:
        f_mcp = pool.submit(mcp_statuses) if need_mcp else None
        f_llm = pool.submit(_llm_check, cfg, backend)
        ctx = CheckCtx(day, cfg, f_mcp.result() if f_mcp else {})

        def one(n: str) -> Check | None:
            s, p = srcs.get(n, {}), provs.get(n)
            if p is None:
                return None
            if p.check and p.check_when_off:
                return p.check(n, s, ctx)
            if not s.get("enabled"):
                return Check(n, p.label, OFF, "off", p.off_fix or f"to turn on: sources.{n}: true in personal.yaml")
            if p.check:
                return p.check(n, s, ctx)
            if n in unreachable:
                return _unreachable_check(n, s, unreachable[n])
            if s.get("transport") == "api":
                return _api_check(n, s)
            if s.get("transport"):
                return _mcp_check(n, s, ctx.mcp)
            return Check(n, p.label, OK, "on (this source has no readiness check)")

        checks = [c for c in pool.map(one, names) if c is not None]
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

    def is_env(c: Check) -> bool:  # a provider's required binary (gitbin, youtrackbin) is environment too
        return c.key in ENV_KEYS or (c.key.endswith("bin") and any(
            p.requires_bin and c.key == p.requires_bin[0] + "bin" for p in sources.providers().values()))

    env = [c for c in checks if is_env(c)]
    src = [c for c in checks if not is_env(c)]
    print("Environment:", file=stream)
    for c in env:
        show(c)
    print("Sources:", file=stream)
    for c in src:
        show(c)
    ready = sum(c.status in (OK, WARN) for c in src if c.key != "llm")
    failed = [c.label for c in checks if c.status == FAIL]
    print(f"  Ready to collect: {ready} source(s)" + (f"; not ready: {', '.join(failed)}" if failed else ""), file=stream)
