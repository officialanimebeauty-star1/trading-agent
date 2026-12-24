"""Range-fade rule strategy (v1): fade a demand/supply zone edge inside a range.

Full rule spec: docs/STRATEGIES.md. The regime gate requires the market to be
classed as RANGING (structure trend ranging and ATR percentile below the
high-volatility threshold). Long side:

1. A confirmed **demand zone** exists (Phase 2 ``find_zones``): confirmed at
   least ``min_zone_age_bars`` and at most ``max_zone_age_bars`` bars ago, and
   no bar since confirmation has closed below the zone's low.
2. The decision bar traded into the zone: its low reached
   ``zone.high + touch_atr * ATR`` or lower, while the close held at or above
   the zone's low and did not run more than ``max_close_beyond_atr`` ATR above
   the zone's high.
3. Reversal confirmation: the bar closes bullish (close > open) when
   ``require_reversal_candle`` is on, and RSI(``rsi_period``) <= ``rsi_long_max``.
4. Stop: ``zone.low - stop_atr_buffer * ATR``, below the close.

The short side is the mirror at a supply zone (close gap up = bearish close,
RSI >= ``rsi_short_min``, stop above the zone high). When several zones qualify
the one nearest the current price is used.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..data.schemas import Candle
from ..market.structure import Regime, Zone
from ..risk.models import Direction
from .base import BaseStrategy, Setup, StrategyParams, feature, make_entry_zone
from .context import MarketSnapshot


@dataclass(frozen=True)
class RangeFadeParams(StrategyParams):
    atr_period: int = 14
    rsi_period: int = 14
    rsi_long_max: float = 40.0
    rsi_short_min: float = 60.0
    touch_atr: float = 0.1
    max_close_beyond_atr: float = 1.0
    stop_atr_buffer: float = 0.5
    min_zone_age_bars: int = 3
    max_zone_age_bars: int = 120
    require_regime_ranging: bool = True
    require_reversal_candle: bool = True
    tp1_rr: float = 1.7
    tp2_rr: float = 2.6
    tp3_rr: float = 3.6
    entry_zone_atr: float = 0.25

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.atr_period < 1 or self.rsi_period < 2:
            raise ValueError("atr_period and rsi_period (>= 2) must be positive")
        if not 0.0 <= self.rsi_long_max <= 100.0:
            raise ValueError("rsi_long_max must be within [0, 100]")
        if not 0.0 <= self.rsi_short_min <= 100.0:
            raise ValueError("rsi_short_min must be within [0, 100]")
        if self.touch_atr < 0 or self.max_close_beyond_atr < 0 or self.stop_atr_buffer < 0:
            raise ValueError("ATR multipliers must be non-negative")
        if self.min_zone_age_bars < 0 or self.max_zone_age_bars < self.min_zone_age_bars:
            raise ValueError("zone age bounds must be ordered and non-negative")


class RangeFadeStrategy(BaseStrategy):
    """Fade the first touch of a supply/demand zone edge while the market ranges."""

    strategy_id = "range_fade"
    version = "1.0.0"
    PARAMS_CLS = RangeFadeParams

    def _setup(
        self, candles: Sequence[Candle], snapshot: MarketSnapshot
    ) -> tuple[Setup | None, tuple[str, ...]]:
        p = self.params
        if not isinstance(p, RangeFadeParams):
            raise TypeError("RangeFadeStrategy needs RangeFadeParams")
        st = snapshot.structure
        assert st is not None
        f = snapshot.features
        idx = snapshot.index
        bar = candles[idx]
        atr = feature(f, f"atr_{p.atr_period}")
        rsi_now = feature(f, f"rsi_{p.rsi_period}")
        if atr is None or atr <= 0 or rsi_now is None:
            return None, ("warmup",)
        if p.require_regime_ranging and st.regime is not Regime.RANGING:
            return None, ("regime_not_ranging",)

        demand = self._qualifying_zone(candles, st.zones, "demand", idx, atr, p)
        if demand is not None:
            zone, touched, broken, age_ok = demand
            if zone is not None and touched and not broken and age_ok:
                close = bar.close
                if p.require_reversal_candle and not close > bar.open:
                    return None, ("no_reversal_candle",)
                if rsi_now > p.rsi_long_max:
                    return None, ("rsi_filter",)
                stop = zone.low - p.stop_atr_buffer * atr
                if stop <= 0 or stop >= close:
                    return None, ("stop_not_below_entry",)
                entry_low, entry_high = make_entry_zone(close, atr, p.entry_zone_atr)
                return (
                    Setup(
                        direction=Direction.LONG,
                        reference_price=close,
                        entry_low=entry_low,
                        entry_high=entry_high,
                        stop_loss=stop,
                        invalidation=(
                            f"A close below the demand zone low {zone.low:.6g} "
                            f"(stop {stop:.6g}) invalidates the zone; the range premise "
                            "also fails if price closes outside the range."
                        ),
                        invalidation_price=stop,
                        conditions={
                            "regime_ranging": True,
                            "demand_zone_confirmed": True,
                            "zone_not_broken": True,
                            "zone_touched": True,
                            "bullish_reversal_candle": True,
                            "rsi_below_long_max": True,
                        },
                        values={
                            "close": close,
                            "open": bar.open,
                            "low": bar.low,
                            "atr": atr,
                            "rsi": rsi_now,
                            "zone_low": zone.low,
                            "zone_high": zone.high,
                            "zone_confirmed_index": float(zone.confirmed_index),
                            "zone_age_bars": float(idx - zone.confirmed_index),
                            "regime_atr_percentile": st.atr_percentile,
                        },
                    ),
                    (),
                )

        supply = self._qualifying_zone(candles, st.zones, "supply", idx, atr, p)
        if supply is not None:
            zone, touched, broken, age_ok = supply
            if zone is not None and touched and not broken and age_ok:
                close = bar.close
                if p.require_reversal_candle and not close < bar.open:
                    return None, ("no_reversal_candle",)
                if rsi_now < p.rsi_short_min:
                    return None, ("rsi_filter",)
                stop = zone.high + p.stop_atr_buffer * atr
                if stop <= close:
                    return None, ("stop_not_above_entry",)
                entry_low, entry_high = make_entry_zone(close, atr, p.entry_zone_atr)
                return (
                    Setup(
                        direction=Direction.SHORT,
                        reference_price=close,
                        entry_low=entry_low,
                        entry_high=entry_high,
                        stop_loss=stop,
                        invalidation=(
                            f"A close above the supply zone high {zone.high:.6g} "
                            f"(stop {stop:.6g}) invalidates the zone; the range premise "
                            "also fails if price closes outside the range."
                        ),
                        invalidation_price=stop,
                        conditions={
                            "regime_ranging": True,
                            "supply_zone_confirmed": True,
                            "zone_not_broken": True,
                            "zone_touched": True,
                            "bearish_reversal_candle": True,
                            "rsi_above_short_min": True,
                        },
                        values={
                            "close": close,
                            "open": bar.open,
                            "high": bar.high,
                            "atr": atr,
                            "rsi": rsi_now,
                            "zone_low": zone.low,
                            "zone_high": zone.high,
                            "zone_confirmed_index": float(zone.confirmed_index),
                            "zone_age_bars": float(idx - zone.confirmed_index),
                            "regime_atr_percentile": st.atr_percentile,
                        },
                    ),
                    (),
                )

        return None, ("no_zone_touch",)

    @staticmethod
    def _qualifying_zone(
        candles: Sequence[Candle],
        zones: Sequence[Zone],
        kind: str,
        idx: int,
        atr: float,
        p: RangeFadeParams,
    ) -> tuple[Zone | None, bool, bool, bool] | None:
        """Nearest zone whose bar has reached its edge; plus its flags."""
        bar = candles[idx]
        chosen: Zone | None = None
        for zone in zones:
            if zone.kind != kind:
                continue
            age = idx - zone.confirmed_index
            if age < p.min_zone_age_bars or age > p.max_zone_age_bars:
                continue
            if kind == "demand":
                broken = any(candles[j].close < zone.low for j in range(zone.confirmed_index, idx))
                touched = bar.low <= zone.high + p.touch_atr * atr
                held = bar.close > zone.low and (bar.close - zone.high) <= p.max_close_beyond_atr * atr
            else:
                broken = any(candles[j].close > zone.high for j in range(zone.confirmed_index, idx))
                touched = bar.high >= zone.low - p.touch_atr * atr
                held = bar.close < zone.high and (zone.low - bar.close) <= p.max_close_beyond_atr * atr
            if broken or not touched or not held:
                continue
            if chosen is None:
                chosen = zone
            elif kind == "demand" and zone.high > chosen.high:
                chosen = zone
            elif kind == "supply" and zone.low < chosen.low:
                chosen = zone
        if chosen is None:
            return None
        return chosen, True, False, True


__all__ = ["RangeFadeParams", "RangeFadeStrategy"]
