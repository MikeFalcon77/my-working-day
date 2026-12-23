"""Codex sessions from ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..ai_usage import Usage, summarize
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


def _chars(output: Any) -> int:
    return len(output) if isinstance(output, str) else len(_text_of(output)) or len(json.dumps(output or ""))


def _usage(u: Usage, key: str | None, ts: Any, prompt: int, us: dict[str, Any], model: str | None) -> None:
    inp, cached = int(us.get("input_tokens") or 0), int(us.get("cached_input_tokens") or 0)
    cw = int(us.get("cache_write_input_tokens") or 0)
    u.call(key, ts, prompt, fresh=inp - cached - cw, cache_write=cw, cache_read=cached,
           output=int(us.get("output_tokens") or 0), thinking=int(us.get("reasoning_output_tokens") or 0), model=model)


def _tool_use(u: Usage, p: dict[str, Any]) -> None:
    pt, cid = p.get("type"), p.get("call_id")
    if pt == "custom_tool_call" and p.get("name") == "exec":
        u.use_codex_script(cid, str(p.get("input") or ""))
    elif pt == "local_shell_call":
        u.use(None, cid, "local_shell_call", {"command": (p.get("action") or {}).get("command") or ""})
    else:
        raw = p.get("arguments") if pt == "function_call" else p.get("input")
        try:
            args = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError:
            args = {"command": raw} if p.get("name") in ("shell", "exec_command") else {}
        u.use(None, cid, p.get("name") or pt, args)


def parse_session(path: Path, day: Day) -> SessionAcc:
    # rollout-<date>T<time>-<uuid>.jsonl; session_meta overrides this when present.
    acc = SessionAcc("codex", "-".join(path.stem.split("-")[-5:]))
    u = acc.usage
    fallback_prompts = []
    fallback_human: list = []
    # Per-response usage records are exact; older logs only have cumulative token_count events.
    with path.open(encoding="utf-8", errors="replace") as fh:
        per_response = any('"token_usage_record"' in line for line in fh)
    last_total = None
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            t, p = r.get("type"), r.get("payload") or {}
            ts = parse_ts(r.get("timestamp"))
            if t == "session_meta":
                # Subagent threads and `codex exec` runs were started by an agent or a script, not by me.
                src_ = p.get("source")
                if (isinstance(src_, dict) and "subagent" in src_) or p.get("originator") == "codex_exec" \
                        or src_ == "exec":
                    acc.automated = True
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
            prompt_idx = len(acc.prompts or fallback_prompts) - 1
            if t == "compacted":
                u.compacted()
            elif t == "token_usage_record" and isinstance(p.get("usage"), dict):
                _usage(u, p.get("response_id"), ts, prompt_idx, p["usage"], acc.model)
            elif t == "event_msg" and pt == "token_count":
                info = p.get("info") or {}
                total = (info.get("total_token_usage") or {}).get("total_tokens")
                if not per_response and isinstance(info.get("last_token_usage"), dict) and total != last_total:
                    _usage(u, None, ts, prompt_idx, info["last_token_usage"], acc.model)
                last_total = total
                prim = (p.get("rate_limits") or {}).get("primary") or {}
                if prim.get("used_percent") is not None:
                    u.rate.append((r.get("timestamp"), float(prim["used_percent"]), prim.get("resets_at")))
            elif t == "event_msg" and pt == "turn_aborted":
                u.interrupts += 1
                acc.human.append(ts)
            elif t == "event_msg" and pt == "item_completed":
                item = p.get("item") or {}
                if item.get("type") == "UserMessage":
                    text = clean_prompt(_text_of(item.get("content")))
                    if text:
                        acc.prompts.append((ts, text))
                        acc.human.append(ts)
                        u.prompt(len(text))
            elif t == "event_msg" and pt == "task_complete" and p.get("last_agent_message"):
                acc.last_answer = p["last_agent_message"]
            elif t == "response_item" and pt == "message" and p.get("role") == "user":
                text = clean_prompt(_text_of(p.get("content")))
                if text:
                    fallback_prompts.append((ts, text))
                    fallback_human.append(ts)
            elif t == "response_item" and pt in ("function_call_output", "custom_tool_call_output"):
                u.result(p.get("call_id"), ts, _chars(p.get("output")))
            elif t == "response_item" and pt in ("custom_tool_call", "function_call", "local_shell_call"):
                _tool_use(u, p)
                acc.count_tool(p.get("name") or pt)
                raw = p.get("input") or p.get("arguments") or ""
                acc.note_command(ts, raw if isinstance(raw, str) else json.dumps(raw))
                for f in PATCH_FILE_RE.findall(raw if isinstance(raw, str) else json.dumps(raw)):
                    acc.files.add(f)
    if not acc.prompts:
        acc.prompts = fallback_prompts
        acc.human = fallback_human + acc.human
    if acc.automated:
        acc.human, acc.agent_prompts = [], len(acc.prompts)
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
        ev = acc.to_event("codex", int(src.get("max_prompts_per_session", 40)), cfg.get("stats"))
        if ev:
            tokens = summarize(acc.usage, "codex", acc.prompts, cfg.get("ai") or {})
            if tokens:
                ev.meta["tokens"] = tokens
            res.events.append(ev)
    res.raw = {"files_scanned": len(files)}
    return res


# ------------------------------------------------------------------ provider
from ..sources.provider import Provider  # noqa: E402


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import _sessions_check

    root = Path(src["root"]).expanduser()
    return _sessions_check(name, root, "rollout-*.jsonl", ctx.day, [root, root.parent / "archived_sessions"])


PROVIDER = Provider(
    name="codex", label="Codex", collect=collect, order=80,
    kinds=["ai_session"],
    check=_check,
    init_question="Codex sessions", init_default=lambda d: d["codex"],
)
