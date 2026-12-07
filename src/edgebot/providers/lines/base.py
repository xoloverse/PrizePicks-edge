"""LinesProvider interface: anything that can produce today's PrizePicks board."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

from ...domain import Prop


class LinesFetchError(RuntimeError):
    pass


@dataclass
class BoardResult:
    fetched_at: datetime
    props: list[Prop] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)   # league -> error message
    from_cache: dict[str, bool] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors


class LinesProvider(ABC):
    name: str

    @abstractmethod
    async def fetch_board(self, leagues: list[str]) -> BoardResult:
        """Fetch props for the given league keys (config keys like "NBA").

        Must not raise for a single league failing: record it in
        BoardResult.errors so /status can report it.
        """

    async def aclose(self) -> None:  # pragma: no cover - default no-op
        return None
