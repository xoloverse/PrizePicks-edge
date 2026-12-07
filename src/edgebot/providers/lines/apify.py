"""Stub for a paid Apify PrizePicks scraper.

Not wired up: it costs money, and the actor's output schema has to be checked
before writing a parser. To enable it later:
  1. Choose an Apify PrizePicks actor and confirm its pricing with the owner.
  2. Run it once and save a sample dataset item under tests/fixtures/.
  3. Map dataset items to `Prop` here, then set LINES_PROVIDER=apify.
"""
from __future__ import annotations

from ...settings import AppConfig
from .base import BoardResult, LinesProvider


class ApifyLinesProvider(LinesProvider):
    name = "apify"

    def __init__(self, config: AppConfig, token: str | None):
        if not token:
            raise ValueError("APIFY_TOKEN is not set; ApifyLinesProvider cannot be used.")
        self.config = config
        self._token = token

    async def fetch_board(self, leagues: list[str]) -> BoardResult:
        raise NotImplementedError(
            "ApifyLinesProvider is a stub. Pick an actor, verify its output, then implement the mapping."
        )
