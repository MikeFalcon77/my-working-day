"""Codex sessions from ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..models import SourceResult
from ..timeutil import Day, parse_ts
from .sessions_common import SessionAcc, clean_prompt, is_excluded, recent_files

PATCH_FILE_RE = re.compile(r"\*\*\* (?:Add|Update|Delete) File: (\S+)")


def load_index(path: Path) -> dict[str, str]:
    names: dict[str, str] = {}
    if not path.exists():
        return names
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("id") and d.get("thread_name"):
            names[d["id"]] = d["thread_name"]  # later lines win (renames)
    return names


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(
        b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") in ("text", "input_text")
    )


def parse_session(path: Path, day: Day) -> SessionAcc:
    # rollout-<date>T<time>-<uuid>.jsonl; session_meta overrides this when present.
    acc = SessionAcc("codex", "-".join(path.stem.split("-")[-5:]))
    fallback_prompts = []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            t, p = r.get("type"), r.get("payload") or {}
            ts = parse_ts(r.get("timestamp"))
            if t == "session_meta":
                acc.session_id = p.get("id") or acc.session_id
                acc.cwd = p.get("cwd") or acc.cwd
                acc.branch = (p.get("git") or {}).get("branch") or acc.branch
                continue
            if t == "turn_context":
                acc.model = p.get("model") or acc.model
                continue
            if not acc.stamp(ts, day):
                continue
            pt = p.get("type")
            if t == "event_msg" and pt == "item_completed":
                item = p.get("item") or {}
                if item.get("type") == "UserMessage":
                    text = clean_prompt(_text_of(item.get("content")))
                    if text:
                        acc.prompts.append((ts, text))
            elif t == "event_msg" and pt == "task_complete" and p.get("last_agent_message"):
                acc.last_answer = p["last_agent_message"]
            elif t == "response_item" and pt == "message" and p.get("role") == "user":
                text = clean_prompt(_text_of(p.get("content")))
                if text:
                    fallback_prompts.append((ts, text))
            elif t == "response_item" and pt in ("custom_tool_call", "function_call", "local_shell_call"):
                acc.count_tool(p.get("name") or pt)
                raw = p.get("input") or p.get("arguments") or ""
                acc.note_command(ts, raw if isinstance(raw, str) else json.dumps(raw))
                for f in PATCH_FILE_RE.findall(raw if isinstance(raw, str) else json.dumps(raw)):
                    acc.files.add(f)
    if not acc.prompts:
        acc.prompts = fallback_prompts
    return acc


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("codex")
    roots = [Path(src["root"]).expanduser(), Path(src["root"]).expanduser().parent / "archived_sessions"]
    names = load_index(Path(src["index"]).expanduser())
    files = recent_files(roots, "rollout-*.jsonl", day.start)
    excl = src.get("exclude_cwd_prefixes", [])
    for p in files:
        try:
            acc = parse_session(p, day)
        except OSError as e:
            res.warnings.append(f"{p.name}: {e}")
            continue
        if is_excluded(acc.cwd, excl):
            continue
        acc.title = names.get(acc.session_id)
        ev = acc.to_event("codex", int(src.get("max_prompts_per_session", 40)))
        if ev:
            res.events.append(ev)
    res.raw = {"files_scanned": len(files)}
    return res
