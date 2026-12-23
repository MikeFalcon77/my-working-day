"""Claude Code sessions from ~/.claude/projects/<project>/<session>.jsonl (+ <session>/subagents/)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..ai_usage import Usage, summarize
from ..models import SourceResult
from ..timeutil import Day, parse_ts
from .sessions_common import SessionAcc, clean_prompt, is_excluded, recent_files

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
REJECTED = "The user doesn't want to proceed"
IMAGE_CHARS = 6000  # an image costs ~1.5k tokens of context


def _result_chars(content: Any) -> int:
    if isinstance(content, str):
        return len(content)
    n = 0
    for b in content or []:
        if isinstance(b, dict):
            n += IMAGE_CHARS if b.get("type") == "image" else len(str(b.get("text", "")))
    return n


def _usage(u: Usage, r: dict[str, Any], ts: Any, prompt: int) -> Any:
    """Record a model request from an assistant line; returns the call (or None without usage)."""
    msg = r.get("message") or {}
    us = msg.get("usage")
    if not isinstance(us, dict) or ts is None:
        return None
    cw = int(us.get("cache_creation_input_tokens") or 0)
    return u.call(
        r.get("requestId") or msg.get("id"), ts, prompt,
        fresh=int(us.get("input_tokens") or 0), cache_write=cw, cache_read=int(us.get("cache_read_input_tokens") or 0),
        output=int(us.get("output_tokens") or 0),
        thinking=int((us.get("output_tokens_details") or {}).get("thinking_tokens") or 0),
        cache_write_1h=int((us.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0),
        model=msg.get("model"))


def _results(u: Usage, content: Any, ts: Any) -> None:
    for b in content if isinstance(content, list) else []:
        if isinstance(b, dict) and b.get("type") == "tool_result":
            text = b.get("content")
            if b.get("is_error") and REJECTED in (text if isinstance(text, str) else json.dumps(text)):
                u.rejections += 1
            u.result(b.get("tool_use_id"), ts, _result_chars(text), bool(b.get("is_error")))


ASKS_ME = {"AskUserQuestion", "ExitPlanMode"}


def _is_human(r: dict[str, Any]) -> bool:
    """A prompt I typed. Claude Code marks it origin.kind = human; other kinds are subagent hand-backs,
    task notifications, wakeups. Older logs have no origin: typed unless the session is headless (sdk-cli)."""
    origin = r.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    return r.get("entrypoint") != "sdk-cli"


def _answered(content: Any, asked: set[str]) -> bool:
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in asked
        and not b.get("is_error") for b in content)


def parse_subagent(path: Path, day: Day) -> Usage:
    u = Usage()
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = parse_ts(r.get("timestamp"))
            if not day.contains(ts):
                continue
            content = (r.get("message") or {}).get("content")
            if r.get("type") == "assistant":
                call = _usage(u, r, ts, -1)
                for b in content or []:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        u.use(call, b.get("id"), b.get("name", "?"), b.get("input"))
            elif r.get("type") == "user":
                _results(u, content, ts)
    return u


def parse_session(path: Path, day: Day) -> SessionAcc:
    acc = SessionAcc("claude_code", path.stem)
    u = acc.usage
    asked: set[str] = set()  # tool_use ids of questions to me (AskUserQuestion, plan approval)
    headless = False
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = r.get("type")
            if t == "ai-title":
                acc.title = acc.title or r.get("aiTitle")
                continue
            if t == "custom-title":
                acc.title = r.get("customTitle") or acc.title
                continue
            if t == "pr-link" and day.contains(parse_ts(r.get("timestamp"))):
                acc.links.add(r.get("prUrl", ""))
                continue
            if t == "system" and r.get("subtype") == "compact_boundary" and day.contains(parse_ts(r.get("timestamp"))):
                u.compacted()
                continue
            if t not in ("user", "assistant") or r.get("isSidechain"):
                continue
            # Where the session started defines the project; later `cd`s (scratchpad, worktrees) don't.
            acc.cwd = acc.cwd or r.get("cwd")
            ts = parse_ts(r.get("timestamp"))
            if not acc.stamp(ts, day):
                continue
            acc.branch = acc.branch or r.get("gitBranch")
            msg = r.get("message") or {}
            content = msg.get("content")
            if t == "user":
                _results(u, content, ts)
                headless = headless or r.get("entrypoint") == "sdk-cli"
                if _answered(content, asked):
                    acc.human.append(ts)  # my answer to a question / plan approval
                if r.get("isMeta") or r.get("isCompactSummary"):
                    continue
                texts = [content] if isinstance(content, str) else [
                    b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"
                ]
                text = clean_prompt("\n".join(texts))
                if text.startswith("[Request interrupted"):
                    u.interrupts += 1
                    acc.human.append(ts)
                elif text:
                    acc.prompts.append((ts, text))
                    u.prompt(len(text))
                    if _is_human(r):
                        acc.human.append(ts)
                    else:
                        acc.agent_prompts += 1
            else:
                acc.model = msg.get("model") or acc.model
                call = _usage(u, r, ts, len(acc.prompts) - 1)
                for b in content or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_use":
                        name = b.get("name", "?")
                        acc.count_tool(name)
                        if name in ASKS_ME:
                            asked.add(b.get("id"))
                        inp: dict[str, Any] = b.get("input") or {}
                        u.use(call, b.get("id"), name, inp)
                        if name in EDIT_TOOLS and inp.get("file_path"):
                            acc.files.add(inp["file_path"])
                        if name == "Bash":
                            acc.note_command(ts, inp.get("command") or "")
                        else:
                            acc.note_tool(ts, name)
                    elif b.get("type") == "text" and b.get("text", "").strip():
                        acc.last_answer = b["text"]
    # A headless run (claude -p from a script or workflow) with no input of mine is agent work.
    acc.automated = headless and not acc.human
    if acc.automated:
        acc.agent_prompts = len(acc.prompts)
    for sp in sorted((path.parent / path.stem / "subagents").glob("agent-*.jsonl")):
        try:
            su = parse_subagent(sp, day)
            meta = json.loads(sp.with_suffix(".meta.json").read_text()) if sp.with_suffix(".meta.json").exists() else {}
        except (OSError, json.JSONDecodeError):
            continue
        if su:
            u.subagents.append((str(meta.get("agentType") or "agent"), su))
    return acc


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("claude_code")
    root = Path(src["root"]).expanduser()
    excl = src.get("exclude_cwd_prefixes", [])
    files = [p for p in recent_files([root], "*.jsonl", day.start) if p.parent.parent == root]
    for p in files:
        try:
            acc = parse_session(p, day)
        except OSError as e:
            res.warnings.append(f"{p.name}: {e}")
            continue
        if is_excluded(acc.cwd, excl):
            continue
        ev = acc.to_event("claude_code", int(src.get("max_prompts_per_session", 40)), cfg.get("stats"))
        if ev:
            tokens = summarize(acc.usage, "claude_code", acc.prompts, cfg.get("ai") or {})
            if tokens:
                ev.meta["tokens"] = tokens
            res.events.append(ev)
    res.raw = {"files_scanned": len(files)}
    return res


# ------------------------------------------------------------------ provider
from ..sources.provider import Provider  # noqa: E402


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import _sessions_check

    return _sessions_check(name, Path(src["root"]).expanduser(), "*.jsonl", ctx.day)


PROVIDER = Provider(
    name="claude_code", label="Claude Code", collect=collect, order=70,
    kinds=["ai_session"],
    check=_check,
    init_question="Claude Code sessions", init_default=lambda d: d["claude"],
)
