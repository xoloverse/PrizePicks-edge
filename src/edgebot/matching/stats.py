"""PrizePicks stat_type -> provider market key, loaded from stat_map.yaml."""
from __future__ import annotations

from pathlib import Path

import yaml


class StatMap:
    def __init__(self, table: dict[str, dict]):
        self.table: dict[str, dict[str, str]] = {
            k: dict(v or {}) for k, v in table.items() if not k.startswith("_")
        }

    @classmethod
    def load(cls, path: Path) -> "StatMap":
        with open(path, encoding="utf-8") as f:
            return cls(yaml.safe_load(f) or {})

    def lookup(self, league: str, stat_type: str) -> str | None:
        return self.table.get(league, {}).get(stat_type)

    def markets_for(self, league: str) -> list[str]:
        return sorted(set(self.table.get(league, {}).values()))
