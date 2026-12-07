from ...settings import AppConfig, Settings
from .apify import ApifyLinesProvider
from .base import BoardResult, LinesFetchError, LinesProvider
from .prizepicks import PrizePicksLinesProvider, filter_props, parse_projections


def make_lines_provider(settings: Settings, config: AppConfig) -> LinesProvider:
    if settings.lines_provider == "apify":
        token = settings.apify_token.get_secret_value() if settings.apify_token else None
        return ApifyLinesProvider(config, token)
    return PrizePicksLinesProvider(config)


__all__ = [
    "ApifyLinesProvider",
    "BoardResult",
    "LinesFetchError",
    "LinesProvider",
    "PrizePicksLinesProvider",
    "filter_props",
    "make_lines_provider",
    "parse_projections",
]
