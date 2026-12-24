"""Breakout-with-volume rule strategy (v1).

Full rule spec: docs/STRATEGIES.md. Long side, evaluated at the close of bar i:

1. Channel: ``prior_high`` is the highest high of the previous
   ``breakout_lookback`` bars (bar i excluded).
2. Breakout close: close > ``prior_high``.
3. Volume confirmation: bar volume >= ``volume_mult`` x the ``volume_ma_period``
   simple moving average of volume (which must be available and positive).
4. Strong close: (close - low) / (high - low) >= ``min_close_location``.
5. Volatility floor: ATR(``atr_period``) / close >= ``min_atr_pct``.
6. Stop: close - ``stop_atr_mult`` ATR (must be positive and below the close).

The short side breaks the prior low with the close in the bottom part of the
bar (close location <= 1 - ``min_close_location``) and places the stop
``stop_atr_mult`` ATR above the close.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..data.schemas import Candle
from ..risk.models import Direction
from .base import BaseStrategy, Setup, StrategyParams, feature, make_entry_zone
from .context import MarketSnapshot


@dataclass(frozen=True)
class BreakoutParams(StrategyParams):
    breakout_lookback: int = 20
    volume_ma_period: int = 20
    volume_mult: float = 1.5
    atr_period: int = 14
    stop_atr_mult: float = 1.5
    min_close_location: float = 0.5
    min_atr_pct: float = 0.0
    tp1_rr: float = 2.0
    tp2_rr: float = 3.0
    tp3_rr: float = 5.0
    entry_zone_atr: float = 0.3

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.breakout_lookback < 2 or self.volume_ma_period < 1 or self.atr_period < 1:
            raise ValueError("breakout_lookback >= 2 and volume_ma_period/atr_period >= 1")
        if self.volume_mult <= 0:
            raise ValueError("volume_mult must be positive")
        if self.stop_atr_mult <= 0:
            raise ValueError("stop_atr_mult must be positive")
        if not 0.0 <= self.min_close_location <= 1.0:
            raise ValueError("min_close_location must be within [0, 1]")
        if self.min_atr_pct < 0:
            raise ValueError("min_atr_pct must be non-negative")


class BreakoutVolumeStrategy(BaseStrategy):
    """Trade a close through the prior channel high/low on above-average volume."""

    strategy_id = "breakout_volume"
    version = "1.0.0"
    PARAMS_CLS = BreakoutParams

    def _setup(
        self, candles: Sequence[Candle], snapshot: MarketSnapshot
    ) -> tuple[Setup | None, tuple[str, ...]]:
        p = self.params
        if not isinstance(p, BreakoutParams):
            raise TypeError("BreakoutVolumeStrategy needs BreakoutParams")
        idx = snapshot.index
        if idx < p.breakout_lookback:
            return None, ("warmup",)
        f = snapshot.features
        bar = candles[idx]
        atr = feature(f, f"atr_{p.atr_period}")
        vol_avg = feature(f, f"volume_sma_{p.volume_ma_period}")
        if atr is None or atr <= 0:
            return None, ("warmup",)
        prior = candles[idx - p.breakout_lookback : idx]
        prior_high = max(c.high for c in prior)
        prior_low = min(c.low for c in prior)
        bar_range = bar.high - bar.low
        close_location = (bar.close - bar.low) / bar_range if bar_range > 0 else 0.5
        volume_ok = bool(vol_avg not in (None, 0) and bar.volume >= p.volume_mult * vol_avg)
        atr_ok = (atr / bar.close) >= p.min_atr_pct if bar.close > 0 else False

        values = {
            "close": bar.close,
            "prior_high": prior_high,
            "prior_low": prior_low,
            "atr": atr,
            "volume": bar.volume,
            "volume_sma": vol_avg,
            "volume_ratio": (bar.volume / vol_avg) if vol_avg not in (None, 0) else None,
            "close_location": close_location,
            "atr_pct_of_price": atr / bar.close if bar.close > 0 else None,
        }

        long_break = bar.close > prior_high
        long_close_ok = close_location >= p.min_close_location
        if long_break and volume_ok and long_close_ok and atr_ok:
            stop = bar.close - p.stop_atr_mult * atr
            if stop <= 0 or stop >= bar.close:
                return None, ("stop_not_below_entry",)
            entry_low, entry_high = make_entry_zone(bar.close, atr, p.entry_zone_atr)
            return (
                Setup(
                    direction=Direction.LONG,
                    reference_price=bar.close,
                    entry_low=entry_low,
                    entry_high=entry_high,
                    stop_loss=stop,
                    invalidation=(
                        f"Close back below the broken channel high {prior_high:.6g} "
                        f"(stop {stop:.6g}) invalidates the breakout."
                    ),
                    invalidation_price=stop,
                    conditions={
                        "close_above_prior_high": True,
                        "volume_confirmed": True,
                        "strong_close": True,
                        "atr_floor": True,
                    },
                    values=values,
                ),
                (),
            )

        short_break = bar.close < prior_low
        short_close_ok = close_location <= 1.0 - p.min_close_location
        if short_break and volume_ok and short_close_ok and atr_ok:
            stop = bar.close + p.stop_atr_mult * atr
            if stop <= bar.close:
                return None, ("stop_not_above_entry",)
            entry_low, entry_high = make_entry_zone(bar.close, atr, p.entry_zone_atr)
            return (
                Setup(
                    direction=Direction.SHORT,
                    reference_price=bar.close,
                    entry_low=entry_low,
                    entry_high=entry_high,
                    stop_loss=stop,
                    invalidation=(
                        f"Close back above the broken channel low {prior_low:.6g} "
                        f"(stop {stop:.6g}) invalidates the breakdown."
                    ),
                    invalidation_price=stop,
                    conditions={
                        "close_below_prior_low": True,
                        "volume_confirmed": True,
                        "strong_close": True,
                        "atr_floor": True,
                    },
                    values=values,
                ),
                (),
            )

        reasons: list[str] = []
        if not (long_break or short_break):
            reasons.append("no_channel_break")
        if not volume_ok:
            reasons.append("volume_below_threshold")
        if long_break and not long_close_ok:
            reasons.append("close_not_in_top_of_bar")
        if short_break and not short_close_ok:
            reasons.append("close_not_in_bottom_of_bar")
        if not atr_ok:
            reasons.append("atr_below_floor")
        return None, tuple(reasons) if reasons else ("no_setup",)


__all__ = ["BreakoutParams", "BreakoutVolumeStrategy"]
