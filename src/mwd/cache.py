from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import SourceResult


class Cache:
    def __init__(self, data_dir: str, date: str):
        self.root = Path(data_dir).expanduser() / date
        (self.root / "sources").mkdir(parents=True, exist_ok=True)

    def save_source(self, res: SourceResult) -> None:
        self._write(self.root / "sources" / f"{res.source}.json", res.to_dict(with_raw=True))

    def load_source(self, name: str) -> SourceResult | None:
        p = self.root / "sources" / f"{name}.json"
        return SourceResult.from_dict(json.loads(p.read_text())) if p.exists() else None

    def save(self, name: str, data: Any) -> Path:
        p = self.root / name
        self._write(p, data)
        return p

    def load(self, name: str) -> Any:
        p = self.root / name
        return json.loads(p.read_text()) if p.exists() else None

    @staticmethod
    def _write(p: Path, data: Any) -> None:
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str))
        tmp.replace(p)
