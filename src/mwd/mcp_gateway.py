"""Deterministic MCP tool execution.

Two transports run a *fixed* list of (tool, args) calls and return raw tool output:

* DirectMCP  — Python MCP SDK over streamable HTTP. No LLM involved.
* ClaudeMCP  — headless `claude -p` restricted to the exact tools, used for servers only
  Claude Code can reach (claude.ai connectors such as Microsoft 365, or corp servers whose
  OAuth lives in Claude Code). The model is told to make exactly the listed calls; we read
  the raw `tool_result` blocks from stream-json and accept a result only when the model's
  `tool_use.input` equals the requested args. The model's own text is discarded.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ToolCall:
    tool: str  # bare tool name (as the MCP server exposes it)
    args: dict[str, Any]

    def key(self) -> str:
        return f"{self.tool}|{canonical(self.args)}"


@dataclass
class CallOutcome:
    call: ToolCall
    ok: bool
    payloads: list[Any] = field(default_factory=list)  # parsed JSON per content block (or str)
    error: str | None = None


class TransportError(RuntimeError):
    pass


def _norm(v: Any) -> Any:
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def canonical(args: dict[str, Any]) -> str:
    return json.dumps(_norm(args), sort_keys=True, ensure_ascii=False)


def _loose(v: Any) -> Any:
    """Scalars compared by their string form: 50 == "50", True == "true"; structure must match."""
    if isinstance(v, dict):
        return {k: _loose(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_loose(x) for x in v]
    if isinstance(v, bool):
        return str(v).lower()
    return str(_norm(v))


def same_args(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return _loose(a) == _loose(b)


def parse_blocks(content: Any) -> list[Any]:
    """MCP content (str | list of {type:text,text}) -> list of parsed JSON values / strings."""
    if content is None:
        return []
    if isinstance(content, str):
        blocks = [content]
    else:
        blocks = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    expanded: list[Any] = []
    for text in blocks:
        r = resolve_persisted(text)
        expanded += r if isinstance(r, list) else [r]
    out: list[Any] = []
    for text in expanded:
        try:
            out.append(json.loads(text))
        except (json.JSONDecodeError, TypeError):
            out.append(text)
    return out


# Two stub formats Claude Code uses when an MCP result is too large for the context.
PERSISTED_RE = re.compile(
    r"(?:<persisted-output>.*?Full output saved to: |exceeds maximum allowed tokens\. Output has been saved to )(\S+?\.(?:txt|json))",
    re.S,
)
CLAUDE_PROJECTS = Path("~/.claude/projects").expanduser()


def resolve_persisted(text: Any) -> Any:  # -> original | file text | list of block texts
    """Claude Code spills large MCP results to a file and leaves a stub; read the raw file back.

    Only files under ~/.claude/projects/*mwd-* (our own temporary fetcher folders) are trusted.
    """
    if not isinstance(text, str) or ("<persisted-output>" not in text and "Output has been saved to" not in text):
        return text
    m = PERSISTED_RE.search(text)
    if not m:
        return text
    path = Path(m.group(1)).resolve()
    try:
        rel = path.relative_to(CLAUDE_PROJECTS.resolve())
    except ValueError:
        return text
    if "mwd-" not in rel.parts[0] or not path.is_file():
        return text
    raw = path.read_text(encoding="utf-8", errors="replace")
    try:  # some versions store the whole block list
        data = json.loads(raw)
        if isinstance(data, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in data):
            return [b.get("text", "") for b in data]  # one content block per item
    except json.JSONDecodeError:
        pass
    return raw


def cleanup_claude_project(cwd: str) -> None:
    """Remove the ~/.claude/projects/<cwd> folder Claude Code creates even without session persistence."""
    name = re.sub(r"[^A-Za-z0-9-]", "-", Path(cwd).name)  # Claude Code's folder-name sanitising
    if "mwd-" not in name:
        return
    for d in CLAUDE_PROJECTS.glob(f"*{name}"):
        if d.is_dir() and d.name.endswith(name):
            shutil.rmtree(d, ignore_errors=True)


def objects_of(payloads: list[Any]) -> list[dict[str, Any]]:
    """Flatten parsed tool payloads into JSON objects (dicts), parsing stray JSON strings."""
    out: list[dict[str, Any]] = []
    for p in payloads:
        if isinstance(p, str):
            try:
                p = json.loads(p)
            except json.JSONDecodeError:
                continue
        if isinstance(p, dict):
            out.append(p)
        elif isinstance(p, list):
            out += [x for x in p if isinstance(x, dict)]
    return out


def claude_server_prefix(server_name: str) -> str:
    return "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", server_name) + "__"


# --------------------------------------------------------------------------- direct


class DirectMCP:
    def __init__(self, url: str, headers: dict[str, str] | None = None, timeout_s: float = 60):
        self.url = url
        self.headers = {k: os.path.expandvars(v) for k, v in (headers or {}).items()}
        self.timeout_s = timeout_s

    def list_tools(self) -> list[dict[str, Any]]:
        return asyncio.run(self._list_tools())

    def call_many(self, calls: list[ToolCall]) -> list[CallOutcome]:
        return asyncio.run(self._call_many(calls))

    def _session(self):  # pragma: no cover - thin SDK wrapper (mcp >= 2.x)
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        http = create_mcp_http_client(headers=self.headers or None)
        return streamable_http_client(self.url, http_client=http), ClientSession

    async def _list_tools(self) -> list[dict[str, Any]]:
        client, ClientSession = self._session()
        try:
            async with client as (r, w), ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), self.timeout_s)
                res = await s.list_tools()
                return [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in res.tools]
        except Exception as e:  # noqa: BLE001
            raise TransportError(f"direct MCP {self.url}: {_flatten_exc(e)}") from e

    async def _call_many(self, calls: list[ToolCall]) -> list[CallOutcome]:
        client, ClientSession = self._session()
        out: list[CallOutcome] = []
        try:
            async with client as (r, w), ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), self.timeout_s)
                for c in calls:
                    try:
                        res = await asyncio.wait_for(s.call_tool(c.tool, c.args), self.timeout_s)
                        blocks = [{"type": "text", "text": b.text} for b in res.content if getattr(b, "type", "") == "text"]
                        payloads = parse_blocks(blocks)
                        if res.is_error:
                            out.append(CallOutcome(c, False, payloads, error=str(payloads)[:500]))
                        else:
                            out.append(CallOutcome(c, True, payloads))
                    except Exception as e:  # noqa: BLE001
                        out.append(CallOutcome(c, False, error=_flatten_exc(e)))
        except Exception as e:  # noqa: BLE001
            raise TransportError(f"direct MCP {self.url}: {_flatten_exc(e)}") from e
        return out


def _flatten_exc(e: BaseException) -> str:
    if isinstance(e, BaseExceptionGroup):
        return "; ".join(_flatten_exc(x) for x in e.exceptions)
    return f"{type(e).__name__}: {e}"


# --------------------------------------------------------------------------- claude


FETCHER_PROMPT = """You are a deterministic data-fetching robot, not an assistant.
Make EXACTLY the tool calls listed below, each exactly once, in any order (parallel is fine).
The JSON object after "input:" is the complete tool input: pass its keys as the top-level
tool parameters, unchanged — do not wrap it, rename keys, add, drop or reformat values.
Keep JSON types exactly: numbers stay numbers (25, not "25"), booleans stay booleans.
Do not retry with different arguments if a call fails. Do not analyze or summarize results.
A listed tool that is not loaded yet: load it with ToolSearch ("select:<tool name>") first, then call it.
When all calls are done, reply with the single word DONE.

{calls}
"""


# `claude -p` flags that keep a headless run to MCP tools. Not `--tools ""`: since Claude Code 2.1.35x any --tools
# value also keeps the claude.ai connectors from loading. Their tools are deferred (reached through ToolSearch);
# in -p mode every tool not in --allowedTools is denied, and the built-ins that act on the machine are also disallowed.
CLAUDE_NO_BUILTINS = ["--disallowedTools", "Bash", "Edit", "Write", "NotebookEdit", "Read", "Glob", "Grep",
                      "WebFetch", "WebSearch", "Task", "Agent", "Skill"]


class ClaudeMCP:
    def __init__(self, server_name: str, model: str, effort: str, timeout_s: float = 300):
        self.prefix = claude_server_prefix(server_name)
        self.model = model
        self.effort = effort
        self.timeout_s = timeout_s

    def full_name(self, tool: str) -> str:
        return tool if tool.startswith("mcp__") else self.prefix + tool

    def call_many(self, calls: list[ToolCall]) -> list[CallOutcome]:
        if not calls:
            return []
        lines = [
            f"{i}. tool: {self.full_name(c.tool)}\n   input: "
            + (canonical(c.args) if c.args else "{}  (this tool takes NO parameters — call it with an empty input)")
            for i, c in enumerate(calls, 1)
        ]
        prompt = FETCHER_PROMPT.format(calls="\n".join(lines))
        tools = sorted({self.full_name(c.tool) for c in calls})
        cmd = [
            "claude", "-p",
            "--model", self.model,
            "--effort", self.effort,
            "--output-format", "stream-json", "--verbose",
            "--no-session-persistence",
            "--allowedTools", "ToolSearch", *tools,
            *CLAUDE_NO_BUILTINS,
        ]
        with tempfile.TemporaryDirectory(prefix="mwd-fetch-") as cwd:
            try:
                # Claude Code truncates/spills MCP results above MAX_MCP_OUTPUT_TOKENS; raw capture needs them whole.
                env = {**os.environ, "MAX_MCP_OUTPUT_TOKENS": "200000"}
                proc = subprocess.run(
                    cmd, input=prompt, capture_output=True, text=True, timeout=self.timeout_s, cwd=cwd, env=env
                )
            except subprocess.TimeoutExpired as e:
                raise TransportError(f"claude fetcher timed out after {self.timeout_s}s") from e
            except FileNotFoundError as e:
                raise TransportError("`claude` CLI not found in PATH") from e
            try:
                return match_stream(proc.stdout, calls, self.full_name, stderr=proc.stderr)
            finally:
                cleanup_claude_project(cwd)


def match_stream(stdout: str, calls: list[ToolCall], full_name, stderr: str = "") -> list[CallOutcome]:
    """Pair requested calls with raw tool results from a claude stream-json transcript."""
    uses: dict[str, tuple[str, dict[str, Any]]] = {}
    results: list[tuple[str, dict[str, Any], bool, Any]] = []  # (name, input, is_error, content)
    server_status: dict[str, str] = {}
    final_text = ""
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        if t == "system" and ev.get("subtype") == "init":
            server_status = {s.get("name", ""): s.get("status", "") for s in ev.get("mcp_servers", [])}
        if t == "result":
            final_text = str(ev.get("result") or "")
        if t not in ("assistant", "user"):
            continue
        for b in ev.get("message", {}).get("content", []) or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                uses[b["id"]] = (b.get("name", ""), b.get("input") or {})
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in uses:
                name, inp = uses[b["tool_use_id"]]
                results.append((name, inp, bool(b.get("is_error")), b.get("content")))

    needed = {full_name(c.tool).split("__")[1] for c in calls if full_name(c.tool).count("__") >= 2}
    failed_servers = [n for n, s in server_status.items()
                      if s not in ("connected", "") and re.sub(r"[^A-Za-z0-9_-]", "_", n) in needed]
    out: list[CallOutcome] = []
    for c in calls:
        want_name = full_name(c.tool)
        matching = [r for r in results if r[0] == want_name and same_args(r[1], c.args)]
        ok = [r for r in matching if not r[2]]
        if ok:
            out.append(CallOutcome(c, True, parse_blocks(ok[-1][3])))
        elif matching:
            out.append(CallOutcome(c, False, parse_blocks(matching[-1][3]), error=str(parse_blocks(matching[-1][3]))[:500]))
        else:
            deviated = [r[1] for r in results if r[0] == want_name]
            if deviated:
                err = f"fetcher called {want_name} with different args {canonical(deviated[-1])[:300]} — rejected"
            elif failed_servers:
                err = f"MCP servers not connected in claude: {', '.join(failed_servers)}"
            else:
                err = "fetcher did not make this call" + (f"; its reply: {final_text.strip()[:200]!r}" if final_text.strip() else "") \
                    + (f" (stderr: {stderr.strip()[:200]})" if stderr.strip() else "")
            out.append(CallOutcome(c, False, error=err))
    return out


# --------------------------------------------------------------------------- facade


def _throttled(err: str) -> bool:
    return any(x in err for x in ("RATE_LIMITED", "429", "throttl", "Too Many Requests"))


SERVER_ERROR_RE = re.compile(
    r"INTERNAL_ERROR|graphStatusCode'?\"?:\s*5\d\d|Service Unavailable|Bad Gateway|Gateway Timeout"
    r"|timed out|no response content", re.I)


def server_error(err: str) -> bool:
    """Transient failure on the server side (Graph 5xx, connector timeouts) — same call may succeed later."""
    return bool(SERVER_ERROR_RE.search(err))


def _retryable(err: str) -> bool:
    return (err.startswith(("fetcher did not make", "MCP servers not connected"))
            or "with different args" in err or _throttled(err)
            # the fetcher model changed a value's type (e.g. limit "25"): the tool rejected it
            or "Input validation error" in err or "-32602" in err
            # transient Graph/server failures
            or "please try again" in err.lower() or "temporarily unavailable" in err.lower()
            or server_error(err))


class Gateway:
    """Picks a transport for a source config: `api` = REST (rest_api.py), `direct` = MCP over HTTP,
    `claude` = MCP via `claude -p`, `auto` = direct MCP with claude fallback."""

    def __init__(self, source_cfg: dict[str, Any], fetcher_cfg: dict[str, Any]):
        self.cfg = source_cfg
        self.fetcher = fetcher_cfg
        self.mode = source_cfg.get("transport", "auto")
        self.used: str | None = None
        self.notes: list[str] = []

    def _claude(self) -> ClaudeMCP:
        return ClaudeMCP(
            self.cfg.get("claude_server", ""),
            self.fetcher["model"],
            self.fetcher["effort"],
            float(self.fetcher.get("timeout_s", 300)),
        )

    def _direct(self) -> DirectMCP:
        return DirectMCP(self.cfg["mcp_url"], self.cfg.get("headers"), float(self.cfg.get("timeout_s", 60)))

    def call_many(self, calls: list[ToolCall], batch_size: int | None = None) -> list[CallOutcome]:
        if self.mode == "api":
            from .rest_api import make_api

            self.used = "api"
            try:
                return make_api(self.cfg.get("_name", ""), self.cfg, self.fetcher).call_many(calls)
            except TransportError as e:  # no token, auth or network failure: every call fails the same way
                return [CallOutcome(c, False, error=str(e)) for c in calls]
        if self.used == "claude" or self.mode == "claude":
            self.used = "claude"
            # Big results (Bitbucket PR lists, chat histories) fill the fetcher's context; keep runs small.
            size = max(1, int(batch_size or self.cfg.get("batch_size", self.fetcher.get("batch_size", 6))))
            chunks = [calls[i : i + size] for i in range(0, len(calls), size)]
            par = max(1, int(self.cfg.get("parallel", self.fetcher.get("parallel", 4))))
            with ThreadPoolExecutor(max_workers=par) as pool:
                results = list(pool.map(lambda c: self._claude().call_many(c), chunks))
            out = [o for chunk in results for o in chunk]
            # Same fixed args are safe to retry: skipped calls, a server that failed to connect, args the
            # fetcher changed (re-verified), Graph throttling and 5xx/timeouts (with backoff).
            retries = int(self.fetcher.get("retries", 3))
            for attempt in range(retries):
                retry_idx = [i for i, o in enumerate(out) if not o.ok and _retryable(o.error or "")]
                if not retry_idx:
                    break
                # Circuit breaker: every call failing with a server error is an outage, not a blip —
                # one more try, then give up instead of spending ~30 min on backoffs.
                if attempt >= 1 and all(not o.ok and server_error(o.error or "") for o in out):
                    self.notes.append("server outage: all calls failed, retries stopped")
                    break
                if any(_throttled(out[i].error or "") or server_error(out[i].error or "") for i in retry_idx):
                    time.sleep(float(self.fetcher.get("throttle_backoff_s", 20)) * (attempt + 1))
                chunks = [retry_idx[i : i + size] for i in range(0, len(retry_idx), size)]
                with ThreadPoolExecutor(max_workers=max(1, par // 2)) as pool:
                    redo = list(pool.map(lambda idx: self._claude().call_many([out[i].call for i in idx]), chunks))
                for idx, chunk in zip(chunks, redo):
                    for i, o in zip(idx, chunk):
                        out[i] = o if o.ok else CallOutcome(o.call, False, o.payloads, f"{o.error} (after {attempt + 1} retries)")
                self.notes.append(f"retry {attempt + 1}: {len(retry_idx)} call(s)")
            return out
        try:
            res = self._direct().call_many(calls)
            self.used = "direct"
            return res
        except TransportError as e:
            if self.mode != "auto":
                raise
            self.notes.append(f"direct transport failed ({e}); fell back to claude")
            self.used = "claude"
            return self._claude().call_many(calls)
