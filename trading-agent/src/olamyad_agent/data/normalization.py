"""Candle normalization and validation to the canonical Candle schema."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, Sequence

from .schemas import Candle


class CandleValidationError(ValueError):
    """Raised when a raw or normalized candle breaks OHLCV invariants."""


def ms_to_datetime(ms: int | float) -> datetime:
    """Convert epoch milliseconds (ccxt's format) to a UTC-aware datetime."""
    if ms < 0:
        raise CandleValidationError(f"negative timestamp: {ms}")
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)


def validate_candle(candle: Candle) -> Candle:
    """Check OHLCV invariants: prices > 0, high >= max(o,c), low <= min(o,c), volume >= 0."""
    prices = (candle.open, candle.high, candle.low, candle.close)
    if any(p <= 0 for p in prices):
        raise CandleValidationError(f"non-positive price in candle at {candle.ts.isoformat()}")
    if candle.high < max(candle.open, candle.close):
        raise CandleValidationError(
            f"high {candle.high} below open/close at {candle.ts.isoformat()}"
        )
    if candle.low > min(candle.open, candle.close):
        raise CandleValidationError(
            f"low {candle.low} above open/close at {candle.ts.isoformat()}"
        )
    if candle.high < candle.low:
        raise CandleValidationError(f"high below low at {candle.ts.isoformat()}")
    if candle.volume < 0:
        raise CandleValidationError(f"negative volume at {candle.ts.isoformat()}")
    return candle


def normalize_row(row: Sequence[object]) -> Candle:
    """Normalize one ccxt-style OHLCV row: [ms, open, high, low, close, volume].

    Also accepts 6+ fields with extra columns ignored (e.g. some venues append turnover).
    """
    if len(row) < 6:
        raise CandleValidationError(f"expected at least 6 fields, got {len(row)}")
    ts_raw, o, h, l, c, v = row[:6]
    if not isinstance(ts_raw, (int, float)):
        raise CandleValidationError(f"timestamp must be numeric, got {type(ts_raw).__name__}")
    try:
        candle = Candle(
            ts=ms_to_datetime(ts_raw),
            open=float(o),  # type: ignore[arg-type]
            high=float(h),  # type: ignore[arg-type]
            low=float(l),  # type: ignore[arg-type]
            close=float(c),  # type: ignore[arg-type]
            volume=float(v),  # type: ignore[arg-type]
        )
    except (TypeError, ValueError) as exc:
        raise CandleValidationError(str(exc)) from exc
    return validate_candle(candle)


def normalize_rows(rows: Iterable[Sequence[object]]) -> list[Candle]:
    """Normalize, validate, sort ascending by ts and de-duplicate (last row wins per ts)."""
    by_ts: dict[datetime, Candle] = {}
    for row in rows:
        candle = normalize_row(row)
        by_ts[candle.ts] = candle
    return [by_ts[ts] for ts in sorted(by_ts)]


def normalize_symbol(symbol: str) -> str:
    """Canonical symbol form: stripped, upper-case, single separator slashes ('BTC/USDT')."""
    return "/".join(part.strip().upper() for part in symbol.replace("-", "/").split("/") if part.strip())
