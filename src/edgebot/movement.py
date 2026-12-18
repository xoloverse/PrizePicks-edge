"""Market movement: how a pick's de-vigged fair probability changed over recent refreshes.

The sharp-book price moving toward a side while the PrizePicks line stays put is the classic
"stale line" signal. Kept in memory (resets on restart); one point per refresh per projection.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class Point:
    at: datetime
    fair_over: float
    pp_line: float
    has_pinnacle: bool


class MovementTracker:
    def __init__(self, keep_hours: float = 6, max_points: int = 60):
        self.keep = timedelta(hours=keep_hours)
        self._hist: dict[str, deque[Point]] = defaultdict(lambda: deque(maxlen=max_points))

    def update(self, picks, now: datetime) -> None:
        seen = set()
        for p in picks:
            pid = p.prop.projection_id
            seen.add(pid)
            h = self._hist[pid]
            line = p.prop.effective_line
            if h and h[-1].pp_line != line:
                h.clear()          # PrizePicks moved its line: old prices aren't comparable
            h.append(Point(now, p.fair_over, line, p.has_pinnacle))
            while h and now - h[0].at > self.keep:
                h.popleft()
        for pid in [k for k in self._hist if k not in seen]:
            if self._hist[pid] and now - self._hist[pid][-1].at > self.keep:
                del self._hist[pid]

    def change(self, projection_id: str, side: str, minutes: float, now: datetime) -> float | None:
        """Change in the side's fair probability over roughly the last `minutes` (None if no history)."""
        h = self._hist.get(projection_id)
        if not h or len(h) < 2:
            return None
        cutoff = now - timedelta(minutes=minutes)
        base = next((pt for pt in h if pt.at >= cutoff), None)
        if base is None or base is h[-1]:
            return None
        d = h[-1].fair_over - base.fair_over
        return d if side == "over" else -d
