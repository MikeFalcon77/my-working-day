from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, select_autoescape

from ..models import Event, SourceResult
from ..stats import SOURCE_LABELS, SOURCE_ORDER


def render_report(date: str, results: list[SourceResult], events: list[Event], stats: dict[str, Any],
                  summary: dict[str, Any] | None, out_path: Path, day_start: str = "", day_end: str = "") -> Path:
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
            for r in sorted(results, key=lambda r: SOURCE_ORDER.index(r.source) if r.source in SOURCE_ORDER else 99)
        ],
        "source_labels": SOURCE_LABELS,
        "source_order": SOURCE_ORDER,
    }
    # Safe inside <script type="application/json">: neutralise "</" and HTML comment openers.
    data_json = json.dumps(data, ensure_ascii=False, default=str).replace("</", "<\\/").replace("<!--", "\\u003c!--")
    env = Environment(loader=PackageLoader("mwd", "report"), autoescape=select_autoescape(["html", "j2"]))
    html = env.get_template("template.html.j2").render(date=date, data_json=data_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return out_path
