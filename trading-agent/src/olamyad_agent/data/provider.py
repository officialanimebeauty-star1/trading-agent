"""Market-data provider protocol."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from .schemas import Candle, Timeframe


class ProviderUnavailable(RuntimeError):
    """Raised when a provider's optional dependency or credentials are absent."""


@runtime_checkable
class MarketDataProvider(Protocol):
    """Every data source implements this. Candles come back canonical and validated."""

    venue: str

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        """Return up to `limit` candles from `since` (inclusive, UTC), oldest first."""
        ...
