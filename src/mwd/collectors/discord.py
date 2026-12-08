"""Discord: not connected yet (bot token only sees servers it was added to; user tokens violate ToS)."""

from __future__ import annotations

from typing import Any

from ..models import SourceResult
from ..timeutil import Day


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    return SourceResult("discord", status="disabled", warnings=["Discord collector is a stub"])


# ------------------------------------------------------------------ provider
from ..sources.provider import Provider  # noqa: E402

PROVIDER = Provider(name="discord", label="Discord", collect=collect, order=110,
                    off_fix="placeholder, collector not built yet")
