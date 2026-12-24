"""Canonical market-data schemas: Timeframe and Candle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum


class Timeframe(str, Enum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"

    @property
    def seconds(self) -> int:
        return _SECONDS[self]

    @property
    def milliseconds(self) -> int:
        return self.seconds * 1000

    @classmethod
    def parse(cls, value: str) -> "Timeframe":
        """Accept canonical values plus common variants (1H, 60m, 1D, 24h)."""
        key = value.strip().lower()
        aliases = {
            "1m": cls.M1, "1min": cls.M1,
            "5m": cls.M5, "5min": cls.M5,
            "15m": cls.M15, "15min": cls.M15,
            "1h": cls.H1, "60m": cls.H1, "1hour": cls.H1,
            "4h": cls.H4, "240m": cls.H4,
            "1d": cls.D1, "24h": cls.D1, "1day": cls.D1,
        }
        if key not in aliases:
            raise ValueError(f"unsupported timeframe: {value!r}")
        return aliases[key]


_SECONDS = {
    Timeframe.M1: 60,
    Timeframe.M5: 300,
    Timeframe.M15: 900,
    Timeframe.H1: 3600,
    Timeframe.H4: 14400,
    Timeframe.D1: 86400,
}


def ensure_utc(dt: datetime) -> datetime:
    """Return a timezone-aware UTC datetime. Naive datetimes are rejected for market data."""
    if dt.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class Candle:
    """Canonical OHLCV bar. `ts` is the bar open time in UTC, timezone-aware."""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    def __post_init__(self) -> None:
        if self.ts.tzinfo is None:
            raise ValueError("Candle.ts must be timezone-aware")
        object.__setattr__(self, "ts", self.ts.astimezone(timezone.utc))

    def as_tuple(self) -> tuple[datetime, float, float, float, float, float]:
        return (self.ts, self.open, self.high, self.low, self.close, self.volume)


@dataclass(frozen=True)
class Gap:
    """A contiguous run of missing bars between bar-open timestamps `start` and `end` inclusive."""

    start: datetime
    end: datetime
    missing_bars: int
