"""Causal market view for strategies: precomputed indicator series + structure.

``MarketSeries`` computes every indicator series and structure list once over a
candle array and then serves per-bar snapshots (:class:`MarketSnapshot`) whose
feature view and structure are strictly causal: a snapshot at index ``i`` only
ever reads bars ``0..i``. Appending future bars to the array therefore cannot
change any snapshot or strategy decision already taken.

The series are the same definitions as ``market/indicators.py`` and
``market/structure.py`` (they call those functions); the equality is asserted
against the per-prefix functions in the tests.

Feature keys understood by :meth:`MarketSeries.feature_at` follow the naming of
``market/features.py``: ``close``, ``open``, ``high``, ``low``, ``volume``,
``ema_{p}``, ``rsi_{p}``, ``atr_{p}``, ``volume_sma_{p}``, ``volume_ratio_{p}``,
``bb_middle_{p}``, ``bb_upper_{p}``, ``bb_lower_{p}``, ``bb_width_{p}``,
``bb_percent_b_{p}``, ``trend_direction``, ``regime``, ``atr_percentile``.
Any key accepts a ``@k`` suffix to read the value ``k`` bars earlier
(``rsi_14@1`` is yesterday's RSI); values before bar 0 are ``None``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from ..data.schemas import Candle, Timeframe
from ..market.indicators import (
    BollingerBands,
    atr,
    bollinger_bands,
    ema,
    rsi,
    volume_sma,
)
from ..market.structure import (
    CandlePattern,
    PriceLevel,
    Regime,
    SwingPoint,
    TrendDirection,
    Zone,
    cluster_price_levels,
    confirmed_swings,
    find_swings,
    find_zones,
    nearest_levels,
    patterns_on_bar,
)

# Structure parameters reused from FeatureConfig defaults so snapshots agree
# with the Phase 2 feature layer.
DEFAULT_SWING_LEFT = 2
DEFAULT_SWING_RIGHT = 2
DEFAULT_SR_TOLERANCE_PCT = 0.5
DEFAULT_ZONE_IMPULSE_BARS = 3
DEFAULT_ZONE_IMPULSE_ATR_MULT = 1.5
DEFAULT_ATR_PERIOD = 14
DEFAULT_REGIME_LOOKBACK = 100
DEFAULT_HIGH_VOL_PERCENTILE = 80.0


@dataclass(frozen=True)
class StructureSnapshot:
    """Structure known at one bar close (confirmed swings and zones only)."""

    index: int
    trend: TrendDirection
    higher_highs: bool | None
    higher_lows: bool | None
    regime: Regime
    atr_percentile: float | None
    swings: tuple[SwingPoint, ...]
    zones: tuple[Zone, ...]
    patterns: tuple[CandlePattern, ...]
    last_swing_high: float | None
    last_swing_low: float | None
    nearest_support: PriceLevel | None = None
    nearest_resistance: PriceLevel | None = None


class FeatureView(Mapping[str, Any]):
    """Dict-like feature snapshot for one bar, computed lazily and cached."""

    def __init__(self, series: "MarketSeries", index: int) -> None:
        self._series = series
        self._index = index
        self._cache: dict[str, Any] = {}

    def __getitem__(self, key: str) -> Any:
        if key in self._cache:
            return self._cache[key]
        value = self._series.feature_at(self._index, key)
        self._cache[key] = value
        return value

    def __iter__(self) -> Iterator[str]:
        return iter(self._cache)

    def __len__(self) -> int:
        return len(self._cache)

    def as_dict(self) -> dict[str, Any]:
        """The feature values computed so far (a copy)."""
        return dict(self._cache)


@dataclass(frozen=True)
class MarketSnapshot:
    """Everything a strategy may read at one closed bar."""

    symbol: str
    timeframe: Timeframe
    index: int
    decision_time: datetime
    features: Mapping[str, Any] = field(default_factory=dict)
    structure: StructureSnapshot | None = None


def _atr_percentile(readings: Sequence[float], current: float) -> float:
    below = sum(1 for v in readings if v < current)
    equal = sum(1 for v in readings if v == current)
    return 100.0 * (below + 0.5 * equal) / len(readings)


class MarketSeries:
    """Precomputed causal indicator/structure series over one candle array."""

    def __init__(
        self,
        candles: Sequence[Candle],
        symbol: str,
        timeframe: Timeframe | str,
        *,
        swing_left: int = DEFAULT_SWING_LEFT,
        swing_right: int = DEFAULT_SWING_RIGHT,
        sr_tolerance_pct: float = DEFAULT_SR_TOLERANCE_PCT,
        zone_impulse_bars: int = DEFAULT_ZONE_IMPULSE_BARS,
        zone_impulse_atr_mult: float = DEFAULT_ZONE_IMPULSE_ATR_MULT,
        zone_atr_period: int = DEFAULT_ATR_PERIOD,
        regime_lookback: int = DEFAULT_REGIME_LOOKBACK,
        high_vol_percentile: float = DEFAULT_HIGH_VOL_PERCENTILE,
    ) -> None:
        self.candles: tuple[Candle, ...] = tuple(candles)
        self._candle_list = list(self.candles)
        self.symbol = symbol
        self.timeframe = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
        self.swing_left = swing_left
        self.swing_right = swing_right
        self.sr_tolerance_pct = sr_tolerance_pct
        self.regime_lookback = regime_lookback
        self.high_vol_percentile = high_vol_percentile
        self._closes = [c.close for c in self.candles]
        self._volumes = [c.volume for c in self.candles]
        self._ema: dict[int, list[float | None]] = {}
        self._rsi: dict[int, list[float | None]] = {}
        self._atr: dict[int, list[float | None]] = {}
        self._volume_sma: dict[int, list[float | None]] = {}
        self._bb: dict[tuple[int, float], BollingerBands] = {}
        self._swings: list[SwingPoint] = (
            find_swings(self._candle_list, left=swing_left, right=swing_right)
            if self.candles
            else []
        )
        self._zones: list[Zone] = (
            find_zones(
                self._candle_list,
                swing_left=swing_left,
                swing_right=swing_right,
                impulse_bars=zone_impulse_bars,
                impulse_atr_mult=zone_impulse_atr_mult,
                atr_period=zone_atr_period,
            )
            if self.candles
            else []
        )
        self._structure_cache: dict[int, StructureSnapshot] = {}
        self._snapshot_cache: dict[int, MarketSnapshot] = {}

    # -- series accessors -------------------------------------------------
    def _check_index(self, index: int) -> int:
        if index < 0 or index >= len(self.candles):
            raise ValueError(f"index {index} out of range for {len(self.candles)} candles")
        return index

    def ema(self, period: int) -> list[float | None]:
        if period not in self._ema:
            self._ema[period] = ema(self._closes, period)
        return self._ema[period]

    def rsi(self, period: int) -> list[float | None]:
        if period not in self._rsi:
            self._rsi[period] = rsi(self._closes, period)
        return self._rsi[period]

    def atr(self, period: int) -> list[float | None]:
        if period not in self._atr:
            self._atr[period] = atr(self._candle_list, period)
        return self._atr[period]

    def volume_sma(self, period: int) -> list[float | None]:
        if period not in self._volume_sma:
            self._volume_sma[period] = volume_sma(self._candle_list, period)
        return self._volume_sma[period]

    def bollinger(self, period: int, num_std: float = 2.0) -> BollingerBands:
        key = (period, num_std)
        if key not in self._bb:
            self._bb[key] = bollinger_bands(self._closes, period, num_std)
        return self._bb[key]

    # -- structure --------------------------------------------------------
    def swings_at(self, index: int) -> tuple[SwingPoint, ...]:
        self._check_index(index)
        return tuple(confirmed_swings(self._swings, index))

    def zones_at(self, index: int) -> tuple[Zone, ...]:
        self._check_index(index)
        return tuple(z for z in self._zones if z.confirmed_index <= index)

    def _trend_from_swings(
        self, swings: Sequence[SwingPoint]
    ) -> tuple[TrendDirection, bool | None, bool | None, float | None, float | None]:
        highs = [s for s in swings if s.kind.value == "high"]
        lows = [s for s in swings if s.kind.value == "low"]
        higher_highs: bool | None = None
        higher_lows: bool | None = None
        if len(highs) >= 2:
            higher_highs = highs[-1].price > highs[-2].price
        if len(lows) >= 2:
            higher_lows = lows[-1].price > lows[-2].price
        if higher_highs is True and higher_lows is True:
            direction = TrendDirection.UP
        elif higher_highs is False and higher_lows is False:
            direction = TrendDirection.DOWN
        else:
            direction = TrendDirection.RANGING
        return (
            direction,
            higher_highs,
            higher_lows,
            highs[-1].price if highs else None,
            lows[-1].price if lows else None,
        )

    def regime_at(self, index: int, trend: TrendDirection) -> tuple[Regime, float | None]:
        self._check_index(index)
        atr_series = self.atr(DEFAULT_ATR_PERIOD)
        current = atr_series[index] if atr_series else None
        percentile: float | None = None
        if current is not None:
            start = max(0, index - self.regime_lookback + 1)
            readings = [v for v in atr_series[start : index + 1] if v is not None]
            if readings:
                percentile = _atr_percentile(readings, current)
        if percentile is not None and percentile >= self.high_vol_percentile:
            regime = Regime.HIGH_VOLATILITY
        elif trend is TrendDirection.UP:
            regime = Regime.TRENDING_UP
        elif trend is TrendDirection.DOWN:
            regime = Regime.TRENDING_DOWN
        else:
            regime = Regime.RANGING
        return regime, percentile

    def _levels_at(self, index: int, swings: Sequence[SwingPoint]) -> tuple[
        PriceLevel | None, PriceLevel | None
    ]:
        if not swings:
            return None, None
        levels = cluster_price_levels(
            [s.price for s in swings],
            tolerance_pct=self.sr_tolerance_pct,
            reference_price=self.candles[index].close,
        )
        return nearest_levels(levels, self.candles[index].close)

    def structure_at(self, index: int) -> StructureSnapshot:
        self._check_index(index)
        cached = self._structure_cache.get(index)
        if cached is not None:
            return cached
        swings = self.swings_at(index)
        trend, higher_highs, higher_lows, last_high, last_low = self._trend_from_swings(swings)
        regime, atr_percentile = self.regime_at(index, trend)
        patterns = tuple(patterns_on_bar(self._candle_list, index))
        support, resistance = self._levels_at(index, swings)
        snapshot = StructureSnapshot(
            index=index,
            trend=trend,
            higher_highs=higher_highs,
            higher_lows=higher_lows,
            regime=regime,
            atr_percentile=atr_percentile,
            swings=swings,
            zones=self.zones_at(index),
            patterns=patterns,
            last_swing_high=last_high,
            last_swing_low=last_low,
            nearest_support=support,
            nearest_resistance=resistance,
        )
        self._structure_cache[index] = snapshot
        return snapshot

    # -- features ---------------------------------------------------------
    def feature_at(self, index: int, key: str) -> Any:
        self._check_index(index)
        if "@" in key:
            base, lag_text = key.rsplit("@", 1)
            lag = int(lag_text)
            if lag < 0:
                raise ValueError(f"negative lag in feature key {key!r}")
            if index - lag < 0:
                return None
            return self.feature_at(index - lag, base)
        bar = self.candles[index]
        if key == "close":
            return bar.close
        if key == "open":
            return bar.open
        if key == "high":
            return bar.high
        if key == "low":
            return bar.low
        if key == "volume":
            return bar.volume
        if key.startswith("ema_"):
            return self.ema(int(key[4:]))[index]
        if key.startswith("rsi_"):
            return self.rsi(int(key[4:]))[index]
        if key.startswith("atr_percentile"):
            return self.structure_at(index).atr_percentile
        if key.startswith("atr_"):
            return self.atr(int(key[4:]))[index]
        if key.startswith("volume_sma_"):
            return self.volume_sma(int(key[len("volume_sma_") :]))[index]
        if key.startswith("volume_ratio_"):
            period = int(key[len("volume_ratio_") :])
            avg = self.volume_sma(period)[index]
            if avg in (None, 0):
                return None
            return bar.volume / avg  # type: ignore[operator]
        if key.startswith("bb_percent_b_"):
            return self.bollinger(int(key[len("bb_percent_b_") :])).percent_b[index]
        if key.startswith("bb_"):
            parts = key.split("_")
            if len(parts) != 3:
                raise KeyError(f"unknown feature key {key!r}")
            _, field_name, period_text = parts
            bands = self.bollinger(int(period_text))
            mapping = {
                "middle": bands.middle,
                "upper": bands.upper,
                "lower": bands.lower,
                "width": bands.width,
            }
            if field_name not in mapping:
                raise KeyError(f"unknown feature key {key!r}")
            return mapping[field_name][index]
        if key == "trend_direction":
            return self.structure_at(index).trend.value
        if key == "regime":
            return self.structure_at(index).regime.value
        raise KeyError(f"unknown feature key {key!r}")

    def snapshot(self, index: int) -> MarketSnapshot:
        """Causal snapshot at bar ``index``: closes at ``bar.ts + timeframe``."""
        self._check_index(index)
        cached = self._snapshot_cache.get(index)
        if cached is not None:
            return cached
        bar = self.candles[index]
        decision_time = bar.ts + timedelta(seconds=self.timeframe.seconds)
        snapshot = MarketSnapshot(
            symbol=self.symbol,
            timeframe=self.timeframe,
            index=index,
            decision_time=decision_time.astimezone(timezone.utc),
            features=FeatureView(self, index),
            structure=self.structure_at(index),
        )
        self._snapshot_cache[index] = snapshot
        return snapshot


__all__ = [
    "DEFAULT_ATR_PERIOD",
    "DEFAULT_HIGH_VOL_PERCENTILE",
    "DEFAULT_REGIME_LOOKBACK",
    "DEFAULT_SR_TOLERANCE_PCT",
    "DEFAULT_SWING_LEFT",
    "DEFAULT_SWING_RIGHT",
    "DEFAULT_ZONE_IMPULSE_ATR_MULT",
    "DEFAULT_ZONE_IMPULSE_BARS",
    "FeatureView",
    "MarketSeries",
    "MarketSnapshot",
    "StructureSnapshot",
]
