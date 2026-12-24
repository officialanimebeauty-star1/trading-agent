"""ccxt-backed market data provider.

ccxt is an optional dependency: importing this module never fails when ccxt is
missing; constructing a CcxtProvider without an injected exchange raises
ProviderUnavailable instead. Tests inject a fake exchange and never touch the
network.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .normalization import normalize_rows, normalize_symbol
from .provider import ProviderUnavailable
from .schemas import Candle, Timeframe

try:  # optional dependency
    import ccxt as _ccxt  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - depends on environment
    _ccxt = None


def ccxt_available() -> bool:
    return _ccxt is not None


class CcxtProvider:
    """Crypto market data through ccxt. Public read-only endpoints, no keys needed."""

    def __init__(
        self,
        exchange_id: str = "binance",
        exchange: Any | None = None,
        params: dict[str, Any] | None = None,
    ) -> None:
        if exchange is not None:
            self.exchange = exchange
            self.venue = getattr(exchange, "id", exchange_id)
        else:
            if _ccxt is None:
                raise ProviderUnavailable(
                    "ccxt is not installed; install the 'market-data' extra to use CcxtProvider"
                )
            self.venue = exchange_id
            self.exchange = getattr(_ccxt, exchange_id)({"enableRateLimit": True, **(params or {})})

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        if since is not None and since.tzinfo is None:
            raise ValueError("since must be timezone-aware")
        ms = int(since.astimezone(timezone.utc).timestamp() * 1000) if since else None
        raw = self.exchange.fetch_ohlcv(
            normalize_symbol(symbol),
            timeframe=timeframe.value,
            since=ms,
            limit=limit,
        )
        return normalize_rows(raw or [])
