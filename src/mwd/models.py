from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Any

# Issue keys of trackers like Jira / YouTrack (ABC-123): tags of every event, filtered by known projects later.
ISSUE_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d{1,6})\b")


def stable_id(source: str, *parts: Any) -> str:
    h = hashlib.sha1("|".join([source, *map(str, parts)]).encode()).hexdigest()[:10]
    return f"{source}:{h}"


def clip(text: str | None, limit: int = 600) -> str:
    if not text:
        return ""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass
class Event:
    id: str
    source: str
    kind: str  # meeting | message | email | commit | pr | issue | page | ai_session | ...
    ts: str  # ISO-8601 with offset
    title: str
    body: str = ""
    end: str | None = None
    url: str | None = None
    actor: str | None = None
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        keys = set(ISSUE_KEY_RE.findall(f"{self.title} {self.body} {self.meta.get('branch', '')}"))
        self.tags = sorted(set(self.tags) | keys)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Event":
        return cls(**d)


@dataclass
class SourceResult:
    source: str
    status: str = "ok"  # ok | error | disabled | partial
    events: list[Event] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    raw: Any = None
    duration_s: float = 0.0

    def to_dict(self, with_raw: bool = False) -> dict[str, Any]:
        d = {
            "source": self.source,
            "status": self.status,
            "events": [e.to_dict() for e in self.events],
            "warnings": self.warnings,
            "duration_s": round(self.duration_s, 2),
        }
        if with_raw:
            d["raw"] = self.raw
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "SourceResult":
        return cls(
            source=d["source"],
            status=d["status"],
            events=[Event.from_dict(e) for e in d["events"]],
            warnings=d.get("warnings", []),
            raw=d.get("raw"),
            duration_s=d.get("duration_s", 0.0),
        )
