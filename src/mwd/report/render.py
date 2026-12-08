from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, select_autoescape

from ..models import Event, SourceResult
from .. import sources as registry


def render_report(date: str, results: list[SourceResult], events: list[Event], stats: dict[str, Any],
                  summary: dict[str, Any] | None, out_path: Path, day_start: str = "", day_end: str = "") -> Path:
    order = registry.order()
    # captions name only the sources collected that day (results also list the switched-off ones)
    active = {r.source for r in results if r.status not in ("disabled", "not_ready")} or None
    data = {
        "date": date,
        "day_start": day_start or f"{date}T00:00:00",
        "day_end": day_end,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "summary": summary or {},
        "stats": stats,
        "events": [e.to_dict() for e in events],
        "sources": [
            {"source": r.source, "status": r.status, "warnings": r.warnings,
             "n_events": len(r.events), "duration_s": round(r.duration_s, 1)}
            for r in sorted(results, key=lambda r: order.index(r.source) if r.source in order else 99)
        ],
        "source_labels": registry.labels(),
        "source_order": order,
        # class + role of each kind: the page groups by meaning (meetings, broadcasts), not by kind names
        "kinds": {k.name: {"cls": k.cls, "role": k.role} for k in registry.all_kinds().values()},
        "class_sources": class_sources(active),
        # sources counted in stats.issues_touched (tracker issues I created/changed/commented): "Jira / GitHub"
        "tracker_label": " / ".join(registry.labels()[n] for n in registry.order() if (active is None or n in active)
                                    and any(k in ("issue_created", "issue_change", "issue_comment")
                                            for k in registry.providers()[n].kinds)),
    }
    return _render("template.html.j2", data, out_path, date=date)


def class_sources(active: "set[str] | None" = None) -> dict[str, list[str]]:
    """Labels of the sources that emit each class of events (for KPI captions: "Teams / Outlook + Telegram");
    active: only these sources (the day's collected ones)."""
    provs, labels = registry.providers(), registry.labels()
    out: dict[str, list[str]] = {}
    for n in registry.order():
        if active is not None and n not in active:
            continue
        for cls in registry.classes_of(provs[n]):
            out.setdefault(cls, []).append(labels[n])
    return out


def render_period(p: dict[str, Any], summary: dict[str, Any] | None, out_path: Path) -> Path:
    # Entity types (gh_pr, jira, …) with their role and labels: the page builds filters and tails from them.
    types = {t: {"prefix": et.prefix, "role": et.role, "label": et.label or t, "short": et.short or et.label or t}
             for t, et in registry.entity_types().items()}
    present = sorted({x["type"] for part in ("work_items", "chats") for x in p.get(part) or []}
                     | {x["type"] for tail in (p.get("tails") or {}).values() for x in tail})
    return _render("period.html.j2", p | {"summary": summary or {}, "entity_types": types, "types_present": present},
                   out_path, title=f"My period · {p['label']}")


def _render(template: str, data: dict[str, Any], out_path: Path, **context: Any) -> Path:
    # Safe inside <script type="application/json">: neutralise "</" and HTML comment openers.
    data_json = json.dumps(data, ensure_ascii=False, default=str).replace("</", "<\\/").replace("<!--", "\\u003c!--")
    env = Environment(loader=PackageLoader("mwd", "report"), autoescape=select_autoescape(["html", "j2"]))
    html = env.get_template(template).render(data_json=data_json, **context)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path
