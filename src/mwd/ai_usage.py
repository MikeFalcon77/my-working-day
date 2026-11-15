"""Token usage of AI coding sessions: where the tokens went, and deterministic waste signals.

Collectors feed a `Usage` while parsing a session log (model calls, tool uses, tool results — sizes only,
never contents); `summarize` turns it into the compact `meta.tokens` of the session event; `aggregate_day`
merges sessions for the day report. Sums come straight from the logs; the split of *new* context between
the tool results that caused it is proportional to their size (an estimate, labelled as such).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import clip
from .timeutil import to_local_iso

EXPLORE, EDIT, TEST, VCS, SHELL, WEB, AGENT, SERVICE, ANSWER = (
    "исследование", "правка", "тесты/сборка", "git/PR", "команды", "веб", "сабагенты", "служебное",
    "ответ/рассуждение")
REBUILD, COMPACT, START, PROMPTS, ANSWERS, OTHER = (
    "пересборка кэша", "компакция", "старт сессии", "мои промпты", "ответы модели", "прочее")

READ_TOOLS = {"Read", "Grep", "Glob", "LS", "NotebookRead", "read_file", "list_dir", "grep_files", "view_image"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"}
SHELL_TOOLS = {"Bash", "shell", "exec_command", "local_shell_call", "container.exec", "unified_exec", "write_stdin"}
WEB_TOOLS = {"WebFetch", "WebSearch", "web_search", "web_search_call"}
AGENT_TOOLS = {"Agent", "Task", "spawn_agent"}
TEST_RE = re.compile(r"\b(pytest|cargo\s+(test|build|check|clippy|nextest|run)|go\s+(test|build|vet)|"
                     r"(npm|pnpm|yarn)\s+(test|run|build)|make\b|mvn|gradle|tox|ruff|mypy|eslint|tsc|jest|vitest|"
                     r"ctest|cmake|bazel)\b")
VCS_RE = re.compile(r"^(git|gh)\b")
READ_CMD_RE = re.compile(r"^(cat|head|tail|sed\s+-n|grep|rg|find|fd|ls|tree|wc|less|awk|jq|nl|stat|file|diff)\b")
LEAD_RE = re.compile(r"^\s*(?:(?:cd|pushd)\s+\S+\s*(?:&&|;)\s*|(?:\w+=\S*\s+)+)*")
CODEX_CMD_RE = re.compile(r"""\b(?:cmd|command)\s*:\s*(?:\[\s*)?(?:"bash"\s*,\s*"-lc"\s*,\s*)?["'`]((?:[^"'`\\]|\\.)*)""")
EST_CHARS_PER_TOKEN = 4

DEFAULT_WEIGHTS = {"fresh": 1.0, "cache_write": 1.25, "cache_write_1h": 2.0, "cache_read": 0.1, "output": 5.0}


def shell_text(cmd: Any) -> str:
    """["bash", "-lc", "git status"] -> "git status"."""
    if isinstance(cmd, list):
        return str(cmd[-1]) if len(cmd) >= 3 and cmd[1] in ("-lc", "-c") else " ".join(map(str, cmd))
    return str(cmd or "")


def first_command(cmd: str) -> str:
    return LEAD_RE.sub("", cmd.strip().splitlines()[0] if cmd.strip() else "")


def command_label(cmd: str) -> str:
    """Short, secret-free label of a shell command: the program and its subcommand."""
    words = first_command(cmd).split()
    if not words:
        return ""
    n = 2 if words[0] in ("git", "gh", "uv", "npm", "pnpm", "yarn", "cargo", "go", "docker", "kubectl", "make",
                          "python", "python3", "node") else 1
    return " ".join(Path(w).name if i == 0 else w for i, w in enumerate(words[:n]))[:40]


def classify_command(cmd: str) -> str:
    head = first_command(cmd)
    if TEST_RE.search(cmd):
        return TEST
    if VCS_RE.match(head):
        return VCS
    if READ_CMD_RE.match(head):
        return EXPLORE
    return SHELL


def mcp_server(name: str) -> str:
    srv = name.split("__")[1] if name.count("__") >= 2 else name
    return srv.replace("claude_ai_", "").replace("_", " ").strip()


def classify_tool(name: str, inp: Any) -> tuple[str, str, str]:
    """(activity category, display source for its result, target label) of one tool use."""
    inp = inp if isinstance(inp, dict) else {}
    if name in READ_TOOLS:
        target = Path(str(inp.get("file_path") or inp.get("path") or "")).name
        return EXPLORE, name, target
    if name in EDIT_TOOLS:
        return EDIT, name, Path(str(inp.get("file_path") or "")).name
    if name in SHELL_TOOLS:
        cmd = shell_text(inp.get("command") or inp.get("cmd"))
        return classify_command(cmd), name if name == "Bash" else "shell", command_label(cmd)
    if name in WEB_TOOLS:
        return WEB, name, ""
    if name in AGENT_TOOLS:
        return AGENT, name, str(inp.get("subagent_type") or "")
    if name.startswith("mcp__"):
        srv = mcp_server(name)
        return f"MCP: {srv}", f"MCP: {srv}", name.rsplit("__", 1)[-1]
    return SERVICE, name, ""


def classify_codex_script(code: str) -> list[tuple[str, str]]:
    """Codex `exec` tool runs a JS snippet calling tools.exec_command/apply_patch/…: classify what's inside."""
    out = [(classify_command(c), command_label(c)) for c in CODEX_CMD_RE.findall(code)]
    if "apply_patch" in code or "*** Begin Patch" in code:
        out.append((EDIT, "apply_patch"))
    return out or [(SHELL, "exec")]


@dataclass
class Call:
    ts: datetime
    prompt: int  # index of the user prompt it serves (-1 = before the first prompt of the day)
    fresh: int
    cache_write: int
    cache_read: int
    output: int
    thinking: int = 0
    cache_write_1h: int = 0
    model: str | None = None
    tools: list[str] = field(default_factory=list)
    after_compact: bool = False

    @property
    def ctx(self) -> int:
        return self.fresh + self.cache_write + self.cache_read


@dataclass
class Result:
    ts: datetime
    after_call: int  # number of calls recorded before it: it enters the context of call #after_call
    source: str
    target: str
    chars: int
    error: bool


class Usage:
    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.results: list[Result] = []
        self.prompt_chars: list[tuple[int, int]] = []  # (after_call, chars)
        self.compactions = 0
        self.interrupts = 0
        self.rejections = 0
        self.rate: list[tuple[str, float, int | None]] = []  # Codex: (ts, used_percent, resets_at)
        self.reads: Counter[str] = Counter()
        self.commands: list[str] = []
        self.subagents: list[tuple[str, Usage]] = []
        self._by_key: dict[str, Call] = {}
        self._uses: dict[str, tuple[str, str]] = {}
        self._pending_tools: list[str] = []
        self._compact = False

    def call(self, key: str | None, ts: datetime, prompt: int, fresh: int, cache_write: int, cache_read: int,
             output: int, thinking: int = 0, cache_write_1h: int = 0, model: str | None = None) -> Call:
        """One model request. The same request may be logged several times (once per content block)."""
        c = self._by_key.get(key) if key else None
        if c is None:
            c = Call(ts, prompt, 0, 0, 0, 0, model=model, after_compact=self._compact)
            c.tools, self._pending_tools, self._compact = self._pending_tools, [], False
            self.calls.append(c)
            if key:
                self._by_key[key] = c
        c.fresh, c.cache_write, c.cache_read, c.output = max(fresh, 0), cache_write, cache_read, output
        c.thinking, c.cache_write_1h, c.model = thinking, cache_write_1h, model or c.model
        return c

    def use(self, call: Call | None, use_id: str | None, name: str, inp: Any) -> None:
        cat, source, target = classify_tool(name, inp)
        self._tool(call, use_id, cat, source, target)
        if cat == EXPLORE and name in READ_TOOLS and isinstance(inp, dict) and inp.get("file_path"):
            self.reads[str(inp["file_path"])] += 1
        cmd = shell_text(inp.get("command") or inp.get("cmd")) if isinstance(inp, dict) else ""
        if name in SHELL_TOOLS and cmd:
            self.commands.append(cmd)

    def use_codex_script(self, use_id: str | None, code: str) -> None:
        parts = classify_codex_script(code)
        for c in CODEX_CMD_RE.findall(code):
            self.commands.append(c)
        for cat, _ in parts:
            self._pending_tools.append(cat)
        if use_id:
            self._uses[use_id] = (parts[0][0], parts[0][1])

    def _tool(self, call: Call | None, use_id: str | None, cat: str, source: str, target: str) -> None:
        (call.tools if call is not None else self._pending_tools).append(cat)
        if use_id:
            self._uses[use_id] = (source, target)

    def result(self, use_id: str | None, ts: datetime, chars: int, error: bool = False) -> None:
        source, target = self._uses.get(use_id or "", (OTHER, ""))
        self.results.append(Result(ts, len(self.calls), source, target, chars, error))

    def prompt(self, chars: int) -> None:
        self.prompt_chars.append((len(self.calls), chars))

    def compacted(self) -> None:
        self.compactions += 1
        self._compact = True

    def __bool__(self) -> bool:
        return bool(self.calls or self.subagents)


# ---------------------------------------------------------------- summary of one session

def _weights(ai: dict[str, Any], tool: str) -> dict[str, float]:
    w = dict(DEFAULT_WEIGHTS)
    w.update((ai.get("weights") or {}).get("default", {}) or {})
    w.update((ai.get("weights") or {}).get(tool, {}) or {})
    return w


def weigh(c: Call, w: dict[str, float]) -> float:
    cw_5m = max(c.cache_write - c.cache_write_1h, 0)
    return (c.fresh * w["fresh"] + cw_5m * w["cache_write"] + c.cache_write_1h * w["cache_write_1h"]
            + c.cache_read * w["cache_read"] + c.output * w["output"])


def _price(model: str | None, prices: dict[str, Any]) -> dict[str, float] | None:
    best = None
    for prefix, p in (prices or {}).items():
        if model and model.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, p)
    return best[1] if best else None


def cost_usd(c: Call, prices: dict[str, Any]) -> float | None:
    p = _price(c.model, prices)
    if not p:
        return None
    cw = p.get("cache_write", p.get("input", 0))
    return (c.fresh * p.get("input", 0) + (c.cache_write - c.cache_write_1h) * cw
            + c.cache_write_1h * p.get("cache_write_1h", cw) + c.cache_read * p.get("cache_read", 0)
            + c.output * p.get("output", 0)) / 1e6


def new_context(u: Usage, min_rebuild: int = 20000) -> tuple[dict[str, float], list[tuple[datetime, int, float, str]]]:
    """Split each call's *new* input (fresh + cache write) between what entered the context since the
    previous call: tool results (by size), my prompts, the model's previous answer. A call that re-reads
    little of the previous context but writes a lot is a cache rebuild (pause > TTL) or a compaction."""
    out: dict[str, float] = defaultdict(float)
    rebuilds: list[tuple[datetime, int, float, str]] = []  # (ts, tokens, pause minutes, why)
    by_call: dict[int, list[Result]] = defaultdict(list)
    for r in u.results:
        by_call[r.after_call].append(r)
    prompts: dict[int, int] = defaultdict(int)
    for i, ch in u.prompt_chars:
        prompts[i] += ch
    for i, c in enumerate(u.calls):
        new = c.fresh + c.cache_write
        if not new:
            continue
        prev = u.calls[i - 1] if i else None
        if prev is None and c.cache_read == 0:
            out[START] += new
            continue
        if prev is not None and prev.ctx > min_rebuild and c.cache_read < prev.ctx * 0.5 and c.cache_write > min_rebuild:
            if c.after_compact:
                out[COMPACT] += new
            else:
                out[REBUILD] += new
                pause = (c.ts - prev.ts).total_seconds() / 60
                ttl = 60 if prev.cache_write_1h or c.cache_write_1h else 5
                why = (f"пауза {round(pause)} мин > TTL кэша {ttl} мин" if pause >= ttl
                       else f"смена модели {prev.model} → {c.model}" if prev.model and c.model and prev.model != c.model
                       else "без паузы: изменилось начало контекста (инструменты/настройки/сабагент)")
                rebuilds.append((c.ts, c.cache_write, pause, why))
            continue
        parts: dict[str, float] = defaultdict(float)
        for r in by_call.get(i, []):
            parts[r.source] += r.chars / EST_CHARS_PER_TOKEN
        if prompts.get(i):
            parts[PROMPTS] += prompts[i] / EST_CHARS_PER_TOKEN
        if prev is not None:
            parts[ANSWERS] += max(prev.output - prev.thinking, 0)
        total = sum(parts.values())
        if total <= 0:
            out[OTHER] += new
            continue
        for k, v in parts.items():
            out[k] += new * v / total
    return out, rebuilds


def _signals(u: Usage, ai: dict[str, Any], w: dict[str, float]) -> list[dict[str, Any]]:
    big_result = int(ai.get("big_result_tokens", 25000))
    big_ctx = int(ai.get("big_context_tokens", 200000))
    repeat_n = int(ai.get("repeat_n", 3))
    sig: list[dict[str, Any]] = []
    _, rebuilds = new_context(u)
    for ts, tokens, _pause, why in sorted(rebuilds, key=lambda r: -r[1]):
        sig.append({"kind": "cache_rebuild", "ts": to_local_iso(ts), "n": tokens, "label": why})
    for r in sorted(u.results, key=lambda r: -r.chars):
        if r.chars / EST_CHARS_PER_TOKEN < big_result:
            break
        sig.append({"kind": "big_result", "ts": to_local_iso(r.ts), "n": round(r.chars / EST_CHARS_PER_TOKEN),
                    "label": f"{r.source} {r.target}".strip()})
    big = [c for c in u.calls if c.ctx > big_ctx]
    if big:
        total = sum(weigh(c, w) for c in u.calls) or 1
        sig.append({"kind": "big_context", "ts": to_local_iso(big[0].ts), "n": len(big),
                    "label": f"{len(big)} из {len(u.calls)} шагов основного потока (без сабагентов) при контексте "
                             f"> {big_ctx // 1000}k — {round(sum(weigh(c, w) for c in big) / total * 100)}% его стоимости"})
    for path, n in u.reads.most_common():
        if n < repeat_n:
            break
        sig.append({"kind": "repeat_read", "ts": None, "n": n, "label": Path(path).name})
    cmds = Counter(u.commands)
    for cmd, n in cmds.most_common():
        if n < repeat_n:
            break
        sig.append({"kind": "repeat_cmd", "ts": None, "n": n, "label": command_label(cmd)})
    streak, best, best_ts = 0, 0, None
    for r in u.results:
        streak = streak + 1 if r.error else 0
        if streak > best:
            best, best_ts = streak, r.ts
    if best >= repeat_n:
        sig.append({"kind": "error_streak", "ts": to_local_iso(best_ts), "n": best, "label": "ошибок инструментов подряд"})
    if u.compactions:
        sig.append({"kind": "compaction", "ts": None, "n": u.compactions, "label": "контекст сжимался"})
    if u.interrupts or u.rejections:
        sig.append({"kind": "interrupt", "ts": None, "n": u.interrupts + u.rejections,
                    "label": f"прервал {u.interrupts}, отклонил действий {u.rejections}"})
    # Several of a kind: keep the 3 largest.
    kept: dict[str, int] = defaultdict(int)
    out = []
    for s in sig:
        kept[s["kind"]] += 1
        if kept[s["kind"]] <= 3:
            out.append(s)
    return out


def _prompt_at(prompts: list[tuple[datetime, str]], ts: datetime) -> int:
    idx = -1
    for i, (t, _) in enumerate(prompts):
        if t <= ts:
            idx = i
    return idx


def summarize(u: Usage, tool: str, prompts: list[tuple[datetime, str]], ai: dict[str, Any]) -> dict[str, Any] | None:
    """meta.tokens of a session event: totals, where the cost went, top prompts, waste signals."""
    if not u:
        return None
    w = _weights(ai, tool)
    prices = ai.get("prices") or {}
    calls = u.calls
    tot = Counter()
    by_act: dict[str, float] = defaultdict(float)
    by_prompt: dict[int, float] = defaultdict(float)
    models: dict[str, float] = defaultdict(float)
    cost, priced = 0.0, False
    for c in calls:
        wc = weigh(c, w)
        tot.update(fresh=c.fresh, cache_write=c.cache_write, cache_read=c.cache_read, output=c.output,
                   thinking=c.thinking)
        cats = c.tools or [ANSWER]
        for cat in cats:
            by_act[cat] += wc / len(cats)
        by_prompt[c.prompt] += wc
        models[c.model or "?"] += wc
        p = cost_usd(c, prices)
        if p is not None:
            cost, priced = cost + p, True
    subs: dict[str, dict[str, float]] = {}
    for agent_type, su in u.subagents:
        s = subs.setdefault(agent_type or "agent", {"calls": 0, "tokens": 0, "weighted": 0.0})
        for c in su.calls:
            wc = weigh(c, w)
            s["calls"] += 1
            s["tokens"] += c.ctx + c.output
            s["weighted"] += wc
            by_act[f"{AGENT}: {agent_type or 'agent'}"] += wc
            by_prompt[_prompt_at(prompts, c.ts)] += wc
            models[c.model or "?"] += wc
            p = cost_usd(c, prices)
            if p is not None:
                cost, priced = cost + p, True
    inputs = tot["fresh"] + tot["cache_write"] + tot["cache_read"]
    ctxs = [c.ctx for c in calls]
    weighted = sum(by_act.values())
    nc, _ = new_context(u)
    top = sorted(((i, v) for i, v in by_prompt.items() if i >= 0), key=lambda kv: -kv[1])[:5]
    last_ts = max([c.ts for c in calls] + [c.ts for _, su in u.subagents for c in su.calls], default=None)
    main_w = sum(weigh(c, w) for c in calls)

    def until(i: int) -> str | None:
        """A prompt's cost runs until the next prompt: an autonomous run can last hours."""
        nxt = prompts[i + 1][0] if i + 1 < len(prompts) else last_ts
        return to_local_iso(nxt) if nxt else None
    return {
        "calls": len(calls),
        "fresh": tot["fresh"], "cache_write": tot["cache_write"], "cache_read": tot["cache_read"],
        "output": tot["output"], "thinking": tot["thinking"],
        "tokens": inputs + tot["output"] + sum(int(s["tokens"]) for s in subs.values()),
        "weighted": round(weighted),
        "main_weighted": round(main_w),
        "subagents_weighted": round(weighted - main_w),
        "cost_usd": round(cost, 2) if priced else None,
        "cache_hit": round(tot["cache_read"] / inputs, 3) if inputs else None,
        "peak_ctx": max(ctxs, default=0),
        "avg_ctx": round(sum(ctxs) / len(ctxs)) if ctxs else 0,
        "by_activity": {k: round(v) for k, v in sorted(by_act.items(), key=lambda kv: -kv[1]) if v >= 1},
        "new_context": {k: round(v) for k, v in sorted(nc.items(), key=lambda kv: -kv[1]) if v >= 1},
        "top_prompts": [{"i": i, "ts": to_local_iso(prompts[i][0]), "until": until(i), "weighted": round(v),
                         "text": clip(prompts[i][1], 140)} for i, v in top if i < len(prompts)],
        "subagents": {k: {"calls": int(v["calls"]), "tokens": int(v["tokens"]), "weighted": round(v["weighted"])}
                      for k, v in subs.items()},
        "models": {k: round(v) for k, v in sorted(models.items(), key=lambda kv: -kv[1])},
        "signals": _signals(u, ai, w),
        "errors": sum(1 for r in u.results if r.error),
        "compactions": u.compactions,
        "rate": [list(x) for x in (u.rate[:1] + u.rate[-1:] if len(u.rate) > 1 else u.rate)],
    }


# ---------------------------------------------------------------- the day

def limit_delta(samples: list[tuple[str, float, int | None]]) -> float | None:
    """Share of the Codex weekly limit used during the day: sum of increases within one limit window."""
    if not samples:
        return None
    total, prev = 0.0, None
    for _ts, pct, resets in sorted(samples):
        if prev is not None and prev[1] == resets and pct >= prev[0]:
            total += pct - prev[0]
        prev = (pct, resets)
    return round(total, 1)


def aggregate_day(events: list[Any]) -> dict[str, Any] | None:
    """Day-level AI usage from the ai_session events that carry meta.tokens."""
    sess = [e for e in events if e.kind == "ai_session" and isinstance(e.meta.get("tokens"), dict)]
    if not sess:
        return None
    sum_keys = ("calls", "fresh", "cache_write", "cache_read", "output", "tokens", "weighted", "errors", "compactions")
    tot: Counter[str] = Counter()
    by_act: Counter[str] = Counter()
    nc: Counter[str] = Counter()
    by_tool: Counter[str] = Counter()
    subs: Counter[str] = Counter()
    signals, prompts, rows, rate = [], [], [], []
    cost, priced, peak = 0.0, False, 0
    for e in sess:
        t = e.meta["tokens"]
        tot.update({k: t.get(k) or 0 for k in sum_keys})
        by_act.update(t.get("by_activity") or {})
        nc.update(t.get("new_context") or {})
        by_tool[e.source] += t.get("weighted") or 0
        subs.update({k: v["weighted"] for k, v in (t.get("subagents") or {}).items()})
        if t.get("cost_usd") is not None:
            cost, priced = cost + t["cost_usd"], True
        peak = max(peak, t.get("peak_ctx") or 0)
        rate += [tuple(x) for x in t.get("rate") or []]
        for s in t.get("signals") or []:
            signals.append(s | {"session": e.id, "session_title": e.title})
        for p in t.get("top_prompts") or []:
            prompts.append(p | {"session": e.id, "session_title": e.title})
        m = e.meta
        writes, files, links = len(m.get("agent_writes") or []), len(m.get("files_changed") or []), len(m.get("links") or [])
        rows.append({"id": e.id, "title": e.title, "source": e.source, "weighted": t.get("weighted") or 0,
                     "subagents_weighted": t.get("subagents_weighted"),
                     "tokens": t.get("tokens") or 0, "cache_hit": t.get("cache_hit"), "peak_ctx": t.get("peak_ctx"),
                     "cost_usd": t.get("cost_usd"), "files": files, "writes": writes, "links": links,
                     "signals": len(t.get("signals") or []),
                     "no_outcome": not (files or writes or links)})
    inputs = tot["fresh"] + tot["cache_write"] + tot["cache_read"]
    rows.sort(key=lambda r: -r["weighted"])
    heavy = sorted(r["weighted"] for r in rows)[len(rows) // 2] if rows else 0  # median session
    for r in rows:
        if r["no_outcome"] and r["weighted"] > heavy:
            signals.append({"kind": "no_outcome", "ts": None, "n": r["weighted"], "label": "сессия без изменённых файлов, PR и записей",
                            "session": r["id"], "session_title": r["title"]})
    return {
        **{k: tot[k] for k in sum_keys},
        "cost_usd": round(cost, 2) if priced else None,
        "cache_hit": round(tot["cache_read"] / inputs, 3) if inputs else None,
        "peak_ctx": peak,
        "by_tool": dict(by_tool),
        "by_activity": dict(by_act.most_common()),
        "new_context": dict(nc.most_common()),
        "subagents": dict(subs.most_common()),
        "top_prompts": sorted(prompts, key=lambda p: -p["weighted"])[:8],
        "sessions": rows,
        "signals": signals,
        "codex_limit_pct": limit_delta(rate),
    }
