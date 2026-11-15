"""LLM stage: turns the deterministic event set into a structured Russian day summary."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .mcp_gateway import cleanup_claude_project
from .models import Event, clip
from .stats import SOURCE_LABELS, known_jira_projects, workstream_key
from .timeutil import Day

_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "details", "workstream", "evidence"],
    "properties": {
        "title": {"type": "string"},
        "details": {"type": "string"},
        "workstream": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
    },
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "summary", "done", "in_progress", "workstreams", "meetings",
                 "communications", "insights", "tomorrow", "time_allocation"],
    "properties": {
        "headline": {"type": "string", "description": "Одна фраза — главный итог дня"},
        "summary": {"type": "string", "description": "2–4 коротких абзаца: как прошёл день"},
        "done": {"type": "array", "items": _ITEM, "description": "Завершённые результаты"},
        "in_progress": {"type": "array", "items": _ITEM, "description": "Начато/продвинуто, но не закрыто"},
        "workstreams": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "description", "minutes_estimate", "evidence"],
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "minutes_estimate": {"type": "integer"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "meetings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "takeaway", "evidence"],
                "properties": {
                    "title": {"type": "string"},
                    "takeaway": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "communications": {"type": "string", "description": "С кем и о чём шла переписка"},
        "insights": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "area", "title", "details"],
                "properties": {
                    "type": {"type": "string", "enum": ["positive", "risk", "pattern", "suggestion"]},
                    "area": {"type": "string", "enum": ["work", "ai"],
                             "description": "ai — про эффективность работы с AI-агентами (токены), work — остальное"},
                    "title": {"type": "string"},
                    "details": {"type": "string"},
                },
            },
        },
        "tomorrow": {"type": "array", "items": _ITEM, "description": "Хвосты и следующие шаги"},
        "time_allocation": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["category", "minutes"],
                "properties": {"category": {"type": "string"}, "minutes": {"type": "integer"}},
            },
        },
    },
}

INSTRUCTIONS = """Ты — аналитик рабочего дня. Ниже — ДЕТЕРМИНИРОВАННО собранные события одного дня
пользователя {name} ({email}) из Teams/Outlook, Jira, Confluence, GitHub, Bitbucket, Telegram и сессий
AI-агентов Claude Code / Codex, плюс уже посчитанные метрики.

Задача: составь честный отчёт «что я делал и что сделал» за рабочий день {date}. Правила:
- Рабочий день — интервал working_day (у меня он может заканчиваться после полуночи). Время с
  пометкой (+1) — после полуночи, это продолжение ТОГО ЖЕ рабочего дня, а не начало следующего.
  Длительность дня оценивай по first_activity…last_activity, не по календарным суткам.
- Мой обычный рабочий режим: {usual_hours}. Это норма, не риск и не «длинный день»; в insights
  отмечай только заметные отклонения от него (начал сильно раньше/закончил сильно позже обычного).
- Пиши по-русски, кратко и конкретно; названия тикетов, PR, репозиториев — как в данных.
- Опирайся ТОЛЬКО на события. Каждый пункт done/in_progress/tomorrow/meetings/workstreams должен
  ссылаться на id событий в evidence. Не выдумывай id и факты; если вывод — гипотеза, так и скажи.
- «Сделано» = есть признак завершения (merged/closed/resolved/отправлено/опубликовано, явный итог
  в last_answer сессии). Иначе — «в процессе».
- AI-сессии: user-промпты показывают, ЧТО пользователь делал руками агента; files_changed/links —
  результат. Объединяй сессии и PR/тикеты в один поток работы, если это одна задача.
- События с context_only=true, email_notification (автоматические письма) и входящие (email_received —
  письма от людей, адресованные мне напрямую в To/CC; teams_received) — контекст, не мои действия.
  email_received без моего ответа — кандидаты в «на завтра», если требуют реакции.
  email_notification (Workday, Jira, Bitbucket, HelpDesk…) НЕ превращай в «на завтра»/«ответить»:
  такие задачи часто закрываются кнопкой в боте Teams или в UI системы, и этого в данных не видно.
  email_received с unread=true — я его не открывал: время на него не тратил, не включай в
  коммуникации/time_allocation; если письмо от человека и похоже, что ждёт ответа, — в «на завтра».
- teams_broadcast — объявления «всем» (@everyone, «коллеги, …»), на которые я НЕ отвечал: не моё время,
  не включай их в time_allocation и в «сделано»; упомяни в communications одной фразой, только если
  они важны (инцидент, блокер). broadcast=replied — я ответил в этом треде: это мой разговор.
- Время на коммуникации оценивай только по моим сообщениям/письмам и тредам, где я отвечал.
- Jira: мои действия — только jira_change (я сам изменил поля/статус; status_change=true — сменил
  статус) и jira_comment (мой комментарий). jira_activity — изменили другие (контекст, не «сделано»).
  Не пиши «закрыл/обновил тикет», если нет моего jira_change.
- via_agent — комментарий/ревью/изменение опубликовал мой AI-агент из указанной сессии (это всё равно моё
  действие; в выводах можно отметить долю работы, сделанной через агентов).
- Браузер: jira_view / confluence_view / bb_pr_view / gh_view — я открывал страницу; dwell_min —
  оценка времени на странице (до следующего перехода, максимум 15 мин). Просмотр ≠ изменение.
- Встречи: поле attendance. attended — я был в звонке Teams (call_minutes — фактическая длительность
  звонка); not_attended — меня не было в участниках; unknown — не проверить (Zoom, звонок не найден).
  Не утверждай, что я был на встрече с attendance=unknown; пиши «по календарю». takeaway — только
  если есть подтверждение в переписке, иначе пусто.
- time_allocation: оценка в минутах по категориям (встречи, код/AI-агенты, ревью, коммуникации,
  документация, …), согласуй с метриками: meeting_minutes — подтверждённые встречи,
  meeting_minutes_unknown — встречи без подтверждения (не считай их целиком), ai_minutes.
  Сумма time_allocation не должна заметно превышать active_minutes (детерминированное активное время)
  без явной причины — параллельная работа (агент + встреча) считается один раз.
- «Сделано» — только то, что подтверждено МОИМИ событиями (не context_only): мой merge/открытие PR,
  мой коммит, мой jira_change/comment, моё сообщение. Если PR смержил кто-то другой — это контекст.
- В meetings у каждой встречи укажи статус: был (attended), не был (not_attended), не проверить
  (unknown, Zoom), ещё не прошла (в будущем относительно времени сбора).
- insights: 3–6 наблюдений — фрагментация, переключения контекста, блокеры, что ускорило/замедлило,
  конкретные предложения (area=work).
- Эффективность AI-агентов (если в metrics есть ai_usage): ещё 1–3 пункта insights с area=ai —
  highlights (positive) и lowlights (risk), при необходимости один suggestion. Только по цифрам и
  сигналам из ai_usage, каждую цифру называй (≈ токенов, %, число вызовов). Как читать:
  weighted — «взвешенные токены» ≈ стоимость в input-токенах (чтение кэша дёшево, запись и вывод
  дороги); by_activity — на что ушла стоимость (каждый шаг агента заново читает весь контекст);
  new_context — что раздувало контекст (выдачи инструментов, мои промпты, ответы модели, пересборка
  кэша после паузы/смены модели, компакция); sessions — стоимость и результат каждой сессии (files,
  writes, links); signals — кандидаты в потери: cache_rebuild (пауза дольше TTL или смена модели —
  кэш собирается заново), big_context (шаги при огромном контексте), big_result (огромная выдача
  инструмента), repeat_read/repeat_cmd (повторы), error_streak, compaction, interrupt, no_outcome
  (дорогая сессия без видимого результата — может быть исследованием, не называй её бесполезной).
  Сессии называй по заголовку (title из ai_usage.sessions), не по id. Каждый сигнал относится только
  к своей сессии (session/session_title) — не приписывай сигналы одной сессии другой; суммы по дню
  (new_context, by_activity) — за все сессии, не за одну. weighted сессии включает её сабагентов
  (subagents_weighted); доля из сигнала big_context — от основного потока без сабагентов, так и пиши.
  top_prompts: стоимость промпта = всё, что агент делал от from до until (до следующего моего
  промпта); если интервал длинный — это автономная работа агента, а не один дорогой вопрос.
  Хорошо: высокий cache_hit, результат (PR, коммиты, файлы) при умеренной стоимости, сабагенты для
  разведки вместо роста основного контекста. Советы — конкретные и проверяемые: новая сессия/«/clear»
  между независимыми задачами, не держать контекст > 200k, читать файлы фрагментами, ограничивать
  вывод тестов/логов, не переключать модель посреди задачи, не делать долгих пауз посреди сессии.
"""


def _hm(iso: str, day_iso: str) -> str:
    return iso[11:16] + ("(+1)" if day_iso and iso[:10] > day_iso else "")


def event_line(e: Event, body_limit: int, projects: set[str] | None = None, day_iso: str = "") -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": e.id,
        "t": _hm(e.ts, day_iso) + (f"–{_hm(e.end, day_iso)}" if e.end else ""),
        "src": e.source,
        "kind": e.kind,
        "title": e.title,
        "ws": workstream_key(e, projects),
    }
    if e.body:
        d["body"] = clip(e.body, body_limit)
    if e.actor:
        d["actor"] = e.actor
    m = e.meta
    for k in ("branch", "action", "n_prompts", "active_minutes", "links", "state", "context_only", "isOrganizer",
              "attendance", "attendance_reason", "my_response", "call_minutes", "call_participants", "bulk_update",
              "broadcast", "my_reply_at", "unread", "dwell_min", "status_change", "by", "via_agent"):
        if m.get(k) not in (None, [], ""):
            d[k] = m[k]
    if m.get("files_changed"):
        d["files_changed"] = [Path(f).name for f in m["files_changed"][:15]] + (
            [f"+{len(m['files_changed']) - 15}"] if len(m["files_changed"]) > 15 else [])
    if m.get("commits"):
        d["commits"] = [clip(c, 120) for c in m["commits"][:20]]
    if m.get("last_answer"):
        d["last_answer"] = clip(m["last_answer"], body_limit)
    if m.get("attendees"):
        d["attendees"] = len(m["attendees"])
    if m.get("recipients"):
        d["to"] = m["recipients"][:5]
    return d


def ai_brief(ai: dict[str, Any]) -> dict[str, Any]:
    """AI usage for the model: session ids (usable as evidence) instead of repeated titles."""
    return ai | {
        "signals": [x | {"session_title": clip(x.get("session_title") or "", 60)} for x in ai.get("signals", [])][:30],
        "top_prompts": [{"session": p["session"], "session_title": clip(p.get("session_title") or "", 60),
                         "from": p["ts"][11:16], "until": (p.get("until") or "")[11:16], "weighted": p["weighted"],
                         "text": clip(p["text"], 100)} for p in ai.get("top_prompts", [])[:6]],
        "sessions": [{k: v for k, v in r.items() if k not in ("source", "tokens")} for r in ai.get("sessions", [])[:10]],
    }


def build_input(day: Day, events: list[Event], stats: dict[str, Any], sources: dict[str, str],
                max_chars: int) -> str:
    st = {k: v for k, v in stats.items() if k not in ("workstreams", "by_kind", "ai_usage")}
    if stats.get("ai_usage"):
        st["ai_usage"] = ai_brief(stats["ai_usage"])
    projects = known_jira_projects(events)
    for limit in (900, 500, 300, 160, 80):
        payload = {
            "date": day.iso,
            "timezone": str(day.start.tzinfo),
            "sources": {SOURCE_LABELS.get(k, k): v for k, v in sources.items()},
            "metrics": st,
            "working_day": {"start": day.start.isoformat(timespec="minutes"), "end": day.end.isoformat(timespec="minutes")},
            "events": [event_line(e, limit, projects, day.iso) for e in events],
        }
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(text) <= max_chars:
            return text
    return text[:max_chars]


def run_claude(prompt: str, data: str, llm: dict[str, Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
    cmd = [
        "claude", "-p",
        "--model", llm["claude_model"],
        "--effort", llm["claude_effort"],
        "--output-format", "json",
        "--json-schema", json.dumps(schema or SCHEMA),
        "--no-session-persistence",
        "--tools", "",
    ]
    with tempfile.TemporaryDirectory(prefix="mwd-sum-") as cwd:
        try:
            proc = subprocess.run(cmd, input=f"{prompt}\n\nДАННЫЕ:\n{data}", capture_output=True, text=True,
                                  timeout=int(llm.get("timeout_s", 900)), cwd=cwd)
        finally:
            cleanup_claude_project(cwd)
    try:
        out = json.loads(proc.stdout)
    except json.JSONDecodeError:
        out = None
    # A failing SessionEnd hook (user plugins) makes claude exit non-zero after the answer is
    # already printed; a complete, non-error result is still valid.
    if not isinstance(out, dict) or (proc.returncode != 0 and out.get("type") != "result"):
        raise RuntimeError(f"claude failed: {proc.stderr.strip()[:500] or proc.stdout[:500]}")
    if out.get("is_error"):
        raise RuntimeError(f"claude error: {str(out.get('result'))[:500]}")
    if isinstance(out.get("structured_output"), dict):
        return out["structured_output"]
    return _json_from_text(out.get("result", ""))


def run_codex(prompt: str, data: str, llm: dict[str, Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mwd-sum-") as cwd:
        schema_p, out_p = Path(cwd) / "schema.json", Path(cwd) / "out.json"
        schema_p.write_text(json.dumps(schema or SCHEMA))
        cmd = [
            "codex", "exec",
            "-m", llm["codex_model"],
            "-c", f"model_reasoning_effort={llm['codex_effort']}",
            "--sandbox", "read-only",
            "--skip-git-repo-check",
            "--output-schema", str(schema_p),
            "-o", str(out_p),
            "-",
        ]
        proc = subprocess.run(cmd, input=f"{prompt}\n\nДАННЫЕ:\n{data}", capture_output=True, text=True,
                              timeout=int(llm.get("timeout_s", 900)), cwd=cwd)
        if proc.returncode != 0 or not out_p.exists():
            raise RuntimeError(f"codex failed: {proc.stderr.strip()[-500:]}")
        return _json_from_text(out_p.read_text())


def _json_from_text(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start : end + 1])


def validate_evidence(summary: dict[str, Any], known_ids: set[str]) -> list[str]:
    """Drop evidence ids the model invented; report how many were dropped."""
    dropped: list[str] = []
    for section in ("done", "in_progress", "workstreams", "meetings", "tomorrow"):
        for item in summary.get(section, []) or []:
            ev = item.get("evidence") or []
            good = [i for i in ev if i in known_ids]
            dropped += [i for i in ev if i not in known_ids]
            item["evidence"] = good
    return dropped


def summarize(day: Day, events: list[Event], stats: dict[str, Any], sources: dict[str, str],
              cfg: dict[str, Any], backend: str | None = None) -> tuple[dict[str, Any], str]:
    llm = cfg["llm"]
    backend = backend or llm["backend"]
    data = build_input(day, events, stats, sources, int(llm["max_input_chars"]))
    prompt = INSTRUCTIONS.format(name=cfg["identity"]["name"], email=cfg["identity"]["email"], date=day.iso,
                                 usual_hours=cfg["identity"].get("usual_hours") or "не указан")
    if backend == "claude":
        summary = run_claude(prompt, data, llm)
        model = f"{llm['claude_model']} (effort {llm['claude_effort']})"
    elif backend == "codex":
        summary = run_codex(prompt, data, llm)
        model = f"{llm['codex_model']} (effort {llm['codex_effort']})"
    else:
        raise ValueError(f"unknown llm backend {backend}")
    dropped = validate_evidence(summary, {e.id for e in events})
    summary["_meta"] = {"backend": backend, "model": model, "input_chars": len(data), "dropped_evidence": dropped,
                        "input_sha": hashlib.sha256(data.encode()).hexdigest()[:16]}
    return summary, data


# Token-usage stats (added later than the rest): a summary built before them stays valid without them.
AI_TOKEN_KEYS = ("ai_tokens", "ai_weighted", "ai_cache_hit", "ai_cost_usd", "ai_signals", "ai_usage")


def input_fingerprint(day: Day, events: list[Event], stats: dict[str, Any], sources: dict[str, str],
                      cfg: dict[str, Any], without_ai: bool = False) -> str:
    """Fingerprint of exactly what the LLM would see — a cached summary is valid only for the same input.
    without_ai: the same input minus token-usage stats (what a summary from before them was built on)."""
    if without_ai:
        stats = {k: v for k, v in stats.items() if k not in AI_TOKEN_KEYS}
    data = build_input(day, events, stats, sources, int(cfg["llm"]["max_input_chars"]))
    return hashlib.sha256(data.encode()).hexdigest()[:16]


# ---------------------------------------------------------------- period (week / month) summary
_P_ITEM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "details", "evidence"],
    "properties": {
        "title": {"type": "string"},
        "details": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"},
                     "description": "Ключи сущностей (gh:…, jira:…, bb:…, meeting:…) и/или даты YYYY-MM-DD"},
    },
}
PERIOD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "summary", "highlights", "trends", "stuck", "insights", "next_focus"],
    "properties": {
        "headline": {"type": "string", "description": "Одна фраза — главный итог периода"},
        "summary": {"type": "string", "description": "2–4 коротких абзаца: как прошёл период"},
        "highlights": {"type": "array", "items": _P_ITEM, "description": "Главные результаты периода"},
        "trends": {"type": "array", "items": _P_ITEM, "description": "Как менялась нагрузка и характер работы"},
        "stuck": {"type": "array", "items": _P_ITEM, "description": "Что тянется/застряло/ждёт"},
        "insights": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "area", "title", "details"],
                "properties": {
                    "type": {"type": "string", "enum": ["positive", "risk", "pattern", "suggestion"]},
                    "area": {"type": "string", "enum": ["work", "ai"],
                             "description": "ai — про эффективность работы с AI-агентами (токены), work — остальное"},
                    "title": {"type": "string"},
                    "details": {"type": "string"},
                },
            },
        },
        "next_focus": {"type": "array", "items": _P_ITEM, "description": "На чём сфокусироваться дальше"},
    },
}

PERIOD_INSTRUCTIONS = """Ты — аналитик рабочего периода ({label}) пользователя {name} ({email}).
Ниже — ДЕТЕРМИНИРОВАННО посчитанные агрегаты по дням, рабочие сущности (PR, issues, Jira-задачи) с
днями касания, статусами и связями, серии встреч, «хвосты» и заголовки дневных саммари.

Правила:
- Пиши по-русски, кратко и конкретно. Ничего не выдумывай: только то, что есть в данных.
- Все цифры бери из данных как есть, не пересчитывай. Дни без данных — это «нет данных», не ноль.
- evidence — только ключи сущностей из данных (gh:…, bb:…, jira:…, meeting:…) или даты YYYY-MM-DD.
- «Сделано» = merged/closed по статусу или явно из дневных саммари. Открытый PR — не результат.
- act = мои действия, view = просмотры в браузере, ctx = чужая активность. Сущность только с view —
  это чтение, не работа над ней.
- trends: сравнивай дни внутри периода и средние с предыдущим периодом (delta_pct), если он есть.
- stuck: мои открытые PR и задачи с idle_days ≥ 2, длинные lifetime_days без закрытия.
- Обычный режим работы: {usual_hours}; отмечай только отклонения от него. Рабочий день может
  заканчиваться после полуночи (часы > 24 в window — это ночь следующего календарного дня).
- insights: area=work — про работу; если есть ai_usage — ещё 1–3 пункта area=ai: highlights/lowlights
  эффективности AI-агентов только по его цифрам (weighted — взвешенные токены ≈ стоимость в
  input-токенах; by_activity — на что ушла стоимость; by_project; subagents; signals — сколько раз
  за период: cache_rebuild, big_context, big_result, repeat_*, compaction, no_outcome; top_sessions —
  самые дорогие сессии и их результат). Тренд ai_weighted/ai_cache_hit — в trends, если заметен.
"""


def build_period_input(p: dict[str, Any], limit: int) -> str:
    def item(x: dict[str, Any]) -> dict[str, Any]:
        return {k: x.get(k) for k in ("key", "title", "status", "author", "my_item", "act", "view", "agent", "ctx",
                                      "days_active", "first_date", "last_date", "lifetime_days", "idle_days")} | {
            "days": sorted(d for d, c in x["days"].items() if c["act"] or c["view"]),
            "links": [lk["key"] for lk in x["links"][:4]]}

    data = {
        "period": {k: p[k] for k in ("label", "start", "end", "days_with_data", "worked_days", "prev", "pr_split")},
        "totals": p["totals"],
        "days": [{"date": d["date"], "weekday": d["weekday"], "has_data": d["has_data"], "window": d["window"],
                  "values": d["values"], "headline": d["headline"]} for d in p["days"]],
        "work_items": [item(x) for x in p["work_items"][:60]],
        "my_open_prs": [x["key"] for x in p["tails"]["my_open_prs"]],
        "jira_open": [x["key"] for x in p["tails"]["jira_open"]],
        "meetings": [{k: m[k] for k in ("key", "title", "n", "attended", "missed", "unknown", "minutes")}
                     for m in p["meetings"][:20]],
        "repos": [{"key": r["key"], "days_active": r["days_active"], "act": r["act"]} for r in p["repos"][:10]],
    }
    if p.get("ai"):
        data["ai_usage"] = p["ai"] | {"top_sessions": [
            {k: r.get(k) for k in ("date", "title", "weighted", "cache_hit", "peak_ctx", "files", "writes", "links",
                                   "signals", "no_outcome")} for r in p["ai"]["top_sessions"]]}
    text = json.dumps(data, ensure_ascii=False, default=str)
    while len(text) > limit and data["work_items"]:
        data["work_items"] = data["work_items"][: len(data["work_items"]) * 3 // 4]
        text = json.dumps(data, ensure_ascii=False, default=str)
    return text


def summarize_period(p: dict[str, Any], cfg: dict[str, Any], backend: str | None = None) -> dict[str, Any]:
    llm = cfg["llm"]
    backend = backend or llm["backend"]
    data = build_period_input(p, int(llm["max_input_chars"]))
    prompt = PERIOD_INSTRUCTIONS.format(label=p["label"], name=cfg["identity"]["name"], email=cfg["identity"]["email"],
                                        usual_hours=cfg["identity"].get("usual_hours") or "не указан")
    if backend == "claude":
        out = run_claude(prompt, data, llm, PERIOD_SCHEMA)
        model = f"{llm['claude_model']} (effort {llm['claude_effort']})"
    elif backend == "codex":
        out = run_codex(prompt, data, llm, PERIOD_SCHEMA)
        model = f"{llm['codex_model']} (effort {llm['codex_effort']})"
    else:
        raise ValueError(f"unknown llm backend {backend}")
    known = {x["key"] for x in p["work_items"]} | {m["key"] for m in p["meetings"]} | {d["date"] for d in p["days"]}
    dropped: list[str] = []
    for section in ("highlights", "trends", "stuck", "next_focus"):
        for it in out.get(section) or []:
            ev = it.get("evidence") or []
            dropped += [i for i in ev if i not in known]
            it["evidence"] = [i for i in ev if i in known]
    out["_meta"] = {"backend": backend, "model": model, "input_chars": len(data), "dropped_evidence": dropped,
                    "input_sha": _sha(data)}
    return out


def _sha(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()[:16]


def period_fingerprint(p: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Same hash as summarize_period stores: a cached summary is valid only for identical input."""
    return _sha(build_period_input(p, int(cfg["llm"]["max_input_chars"])))
