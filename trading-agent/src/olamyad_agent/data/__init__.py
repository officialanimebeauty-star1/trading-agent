"""Market data package: canonical candles, providers, gap detection, storage."""

from .ccxt_provider import CcxtProvider, ccxt_available
from .gaps import (
    align_floor,
    backfill_ranges,
    expected_timestamps,
    find_gaps,
    gaps_from_candles,
    is_stale,
)
from .normalization import (
    CandleValidationError,
    ms_to_datetime,
    normalize_row,
    normalize_rows,
    normalize_symbol,
    validate_candle,
)
from .provider import MarketDataProvider, ProviderUnavailable
from .schemas import Candle, Gap, Timeframe, ensure_utc
from .storage import (
    find_stored_gaps,
    get_candles,
    latest_candle_ts,
    stored_data_is_stale,
    upsert_candles,
)

__all__ = [
    "Candle",
    "CandleValidationError",
    "CcxtProvider",
    "Gap",
    "MarketDataProvider",
    "ProviderUnavailable",
    "Timeframe",
    "align_floor",
    "backfill_ranges",
    "ccxt_available",
    "ensure_utc",
    "expected_timestamps",
    "find_gaps",
    "find_stored_gaps",
    "gaps_from_candles",
    "get_candles",
    "is_stale",
    "latest_candle_ts",
    "ms_to_datetime",
    "normalize_row",
    "normalize_rows",
    "normalize_symbol",
    "stored_data_is_stale",
    "upsert_candles",
    "validate_candle",
]
