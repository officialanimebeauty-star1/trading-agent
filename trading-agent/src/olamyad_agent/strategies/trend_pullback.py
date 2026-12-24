"""Trend-pullback rule strategy (v1).

Full rule spec: docs/STRATEGIES.md. Summary, long side:

1. EMA trend stack: EMA_fast > EMA_slow, close > EMA_fast, and (when
   ``ema_trend`` is set) EMA_slow > EMA_trend.
2. Structure agrees: confirmed swing structure is an uptrend (higher highs and
   higher lows), unless ``require_structure_trend`` is off.
3. Pullback: the lowest low of the last ``pullback_lookback`` bars (current bar
   included) came down to or through EMA_fast.
4. Reclaim trigger: the decision bar closes bullishly (close > open) above
   EMA_fast, RSI(``rsi_period``) is inside ``[rsi_long_min, rsi_long_max]``, and
   RSI is not falling versus the previous bar (when ``require_rsi_rising``).
5. Not extended: close is at most ``max_extension_atr`` ATRs above EMA_fast.
6. Stop: lowest low of the last ``stop_lookback`` bars minus
   ``stop_atr_buffer`` ATR, and it must sit below the close.

The short side mirrors every condition (EMA_fast < EMA_slow, downtrend
structure, rally into EMA_fast, bearish close below it, RSI band).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ..data.schemas import Candle
from ..market.structure import TrendDirection
from ..risk.models import Direction
from .base import BaseStrategy, Setup, StrategyParams, feature, make_entry_zone
from .context import MarketSnapshot


@dataclass(frozen=True)
class TrendPullbackParams(StrategyParams):
    ema_fast: int = 21
    ema_slow: int = 50
    ema_trend: int | None = 200
    rsi_period: int = 14
    rsi_long_min: float = 40.0
    rsi_long_max: float = 65.0
    rsi_short_min: float = 35.0
    rsi_short_max: float = 60.0
    pullback_lookback: int = 3
    stop_lookback: int = 5
    stop_atr_buffer: float = 0.5
    atr_period: int = 14
    max_extension_atr: float = 2.5
    require_structure_trend: bool = True
    require_rsi_rising: bool = True
    tp1_rr: float = 1.8
    tp2_rr: float = 3.0
    tp3_rr: float = 4.5
    entry_zone_atr: float = 0.25

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.ema_fast >= self.ema_slow:
            raise ValueError("ema_fast must be shorter than ema_slow")
        if self.ema_trend is not None and self.ema_slow >= self.ema_trend:
            raise ValueError("ema_slow must be shorter than ema_trend")
        if self.ema_fast < 1 or self.ema_slow < 1 or self.rsi_period < 2:
            raise ValueError("periods must be positive (rsi_period >= 2)")
        if not (0.0 <= self.rsi_long_min < self.rsi_long_max <= 100.0):
            raise ValueError("rsi_long_min/max must be within [0, 100] and ordered")
        if not (0.0 <= self.rsi_short_min < self.rsi_short_max <= 100.0):
            raise ValueError("rsi_short_min/max must be within [0, 100] and ordered")
        if self.pullback_lookback < 1 or self.stop_lookback < 1:
            raise ValueError("lookbacks must be at least 1")
        if self.stop_atr_buffer < 0 or self.max_extension_atr <= 0:
            raise ValueError("stop_atr_buffer must be >= 0 and max_extension_atr > 0")


class TrendPullbackStrategy(BaseStrategy):
    """Buy pullbacks in an uptrend, sell rallies in a downtrend."""

    strategy_id = "trend_pullback"
    version = "1.0.0"
    PARAMS_CLS = TrendPullbackParams

    def _setup(
        self, candles: Sequence[Candle], snapshot: MarketSnapshot
    ) -> tuple[Setup | None, tuple[str, ...]]:
        p = self.params
        if not isinstance(p, TrendPullbackParams):
            raise TypeError("TrendPullbackStrategy needs TrendPullbackParams")
        f = snapshot.features
        st = snapshot.structure
        assert st is not None
        idx = snapshot.index
        closes = candles
        close = closes[idx].close
        open_ = closes[idx].open
        ema_fast = feature(f, f"ema_{p.ema_fast}")
        ema_slow = feature(f, f"ema_{p.ema_slow}")
        ema_trend = feature(f, f"ema_{p.ema_trend}") if p.ema_trend is not None else None
        rsi_now = feature(f, f"rsi_{p.rsi_period}")
        rsi_prev = feature(f, f"rsi_{p.rsi_period}@1")
        atr = feature(f, f"atr_{p.atr_period}")
        if ema_fast is None or ema_slow is None or rsi_now is None or atr is None or atr <= 0:
            return None, ("warmup",)
        if p.ema_trend is not None and ema_trend is None:
            return None, ("warmup",)

        look_start = max(0, idx - p.pullback_lookback + 1)
        look_lows = [closes[j].low for j in range(look_start, idx + 1)]
        look_highs = [closes[j].high for j in range(look_start, idx + 1)]
        stop_start = max(0, idx - p.stop_lookback + 1)
        stop_lows = [closes[j].low for j in range(stop_start, idx + 1)]
        stop_highs = [closes[j].high for j in range(stop_start, idx + 1)]

        long_stack = ema_fast > ema_slow and close > ema_fast and (
            ema_trend is None or ema_slow > ema_trend
        )
        short_stack = ema_fast < ema_slow and close < ema_fast and (
            ema_trend is None or ema_slow < ema_trend
        )
        long_structure = (not p.require_structure_trend) or st.trend is TrendDirection.UP
        short_structure = (not p.require_structure_trend) or st.trend is TrendDirection.DOWN

        long_touch = min(look_lows) <= ema_fast
        short_touch = max(look_highs) >= ema_fast
        long_reclaim = close > ema_fast and close > open_
        short_reclaim = close < ema_fast and close < open_
        long_rsi = p.rsi_long_min <= rsi_now <= p.rsi_long_max
        short_rsi = p.rsi_short_min <= rsi_now <= p.rsi_short_max
        rsi_rising = (not p.require_rsi_rising) or (rsi_prev is not None and rsi_now >= rsi_prev)
        rsi_falling = (not p.require_rsi_rising) or (rsi_prev is not None and rsi_now <= rsi_prev)
        long_not_extended = (close - ema_fast) <= p.max_extension_atr * atr
        short_not_extended = (ema_fast - close) <= p.max_extension_atr * atr

        values: dict[str, float | None] = {
            "close": close,
            "ema_fast": ema_fast,
            "ema_slow": ema_slow,
            "ema_trend": ema_trend,
            "rsi": rsi_now,
            "rsi_prev": rsi_prev,
            "atr": atr,
            "recent_low": min(look_lows),
            "recent_high": max(look_highs),
            "stop_anchor_low": min(stop_lows),
            "stop_anchor_high": max(stop_highs),
            "extension_atr": (close - ema_fast) / atr,
        }

        if (
            long_stack
            and long_structure
            and long_touch
            and long_reclaim
            and long_rsi
            and rsi_rising
            and long_not_extended
        ):
            stop = min(stop_lows) - p.stop_atr_buffer * atr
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
                        f"Close below {stop:.6g} (below the pullback low minus "
                        f"{p.stop_atr_buffer} ATR); a close back under EMA{p.ema_slow} also "
                        "cancels the trend premise."
                    ),
                    invalidation_price=stop,
                    conditions={
                        "ema_stack_up": True,
                        "structure_trend_up": True,
                        "pullback_touched_fast_ema": True,
                        "bullish_reclaim": True,
                        "rsi_in_band": True,
                        "rsi_rising": True,
                        "not_extended": True,
                    },
                    values=values,
                ),
                (),
            )

        if (
            short_stack
            and short_structure
            and short_touch
            and short_reclaim
            and short_rsi
            and rsi_falling
            and short_not_extended
        ):
            stop = max(stop_highs) + p.stop_atr_buffer * atr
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
                        f"Close above {stop:.6g} (above the rally high plus "
                        f"{p.stop_atr_buffer} ATR); a close back over EMA{p.ema_slow} also "
                        "cancels the trend premise."
                    ),
                    invalidation_price=stop,
                    conditions={
                        "ema_stack_down": True,
                        "structure_trend_down": True,
                        "rally_touched_fast_ema": True,
                        "bearish_reclaim": True,
                        "rsi_in_band": True,
                        "rsi_falling": True,
                        "not_extended": True,
                    },
                    values=values,
                ),
                (),
            )

        failed = _failure_reasons(
            long_stack=long_stack,
            short_stack=short_stack,
            long_structure=long_structure,
            short_structure=short_structure,
            long_touch=long_touch,
            short_touch=short_touch,
            long_reclaim=long_reclaim,
            short_reclaim=short_reclaim,
            long_rsi=long_rsi,
            short_rsi=short_rsi,
            rsi_rising=rsi_rising,
            rsi_falling=rsi_falling,
            long_not_extended=long_not_extended,
            short_not_extended=short_not_extended,
        )
        return None, failed


def _failure_reasons(**checks: bool) -> tuple[str, ...]:
    """Name the side whose first broken condition explains 'no setup'."""
    long_keys = (
        ("long_stack", "ema_stack_not_up"),
        ("long_structure", "structure_not_up"),
        ("long_touch", "no_pullback_to_fast_ema"),
        ("long_reclaim", "no_bullish_reclaim"),
        ("long_rsi", "rsi_out_of_long_band"),
        ("rsi_rising", "rsi_not_rising"),
        ("long_not_extended", "extended_above_fast_ema"),
    )
    short_keys = (
        ("short_stack", "ema_stack_not_down"),
        ("short_structure", "structure_not_down"),
        ("short_touch", "no_rally_to_fast_ema"),
        ("short_reclaim", "no_bearish_reclaim"),
        ("short_rsi", "rsi_out_of_short_band"),
        ("rsi_falling", "rsi_not_falling"),
        ("short_not_extended", "extended_below_fast_ema"),
    )
    long_failed = [reason for key, reason in long_keys if not checks[key]]
    short_failed = [reason for key, reason in short_keys if not checks[key]]
    # report the side that got further through its checklist
    reasons = long_failed if len(long_failed) <= len(short_failed) else short_failed
    return tuple(reasons) if reasons else ("no_setup",)


__all__ = ["TrendPullbackParams", "TrendPullbackStrategy"]
