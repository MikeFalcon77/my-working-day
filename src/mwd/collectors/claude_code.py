"""Claude Code sessions from ~/.claude/projects/<project>/<session>.jsonl."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..models import SourceResult
from ..timeutil import Day, parse_ts
from .sessions_common import SessionAcc, clean_prompt, is_excluded, recent_files

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def parse_session(path: Path, day: Day) -> SessionAcc:
    acc = SessionAcc("claude_code", path.stem)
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
                if r.get("isMeta") or r.get("isCompactSummary"):
                    continue
                texts = [content] if isinstance(content, str) else [
                    b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"
                ]
                text = clean_prompt("\n".join(texts))
                if text and not text.startswith("[Request interrupted"):
                    acc.prompts.append((ts, text))
            else:
                acc.model = msg.get("model") or acc.model
                for b in content or []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "tool_use":
                        name = b.get("name", "?")
                        acc.count_tool(name)
                        inp: dict[str, Any] = b.get("input") or {}
                        if name in EDIT_TOOLS and inp.get("file_path"):
                            acc.files.add(inp["file_path"])
                        if name == "Bash":
                            acc.note_command(ts, inp.get("command") or "")
                        else:
                            acc.note_tool(ts, name)
                    elif b.get("type") == "text" and b.get("text", "").strip():
                        acc.last_answer = b["text"]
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
        ev = acc.to_event("claude_code", int(src.get("max_prompts_per_session", 40)))
        if ev:
            res.events.append(ev)
    res.raw = {"files_scanned": len(files)}
    return res
