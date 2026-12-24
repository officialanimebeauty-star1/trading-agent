"""Market-structure detection: swings, trend, S/R clusters, S/D zones, patterns, regime.

All detectors are causal: a function taking ``as_of_index`` slices the candles to
bars ``0..as_of_index`` before looking at anything, and swing points carry the
index at which they were confirmed (``index + right``) so a caller can never see
a swing whose right-hand bars are still in the future.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Sequence

from ..data.schemas import Candle
from .indicators import atr, true_range

# Candlestick pattern thresholds (documented rules, exercised in tests).
DOJI_MAX_BODY_RATIO = 0.10
PIN_BAR_MIN_WICK_RATIO = 0.60
PIN_BAR_MAX_BODY_RATIO = 0.25
HAMMER_WICK_MULTIPLIER = 2.0


class TrendDirection(str, Enum):
    UP = "up"
    DOWN = "down"
    RANGING = "ranging"


class SwingKind(str, Enum):
    HIGH = "high"
    LOW = "low"


class Regime(str, Enum):
    TRENDING_UP = "trending_up"
    TRENDING_DOWN = "trending_down"
    RANGING = "ranging"
    HIGH_VOLATILITY = "high_volatility"


@dataclass(frozen=True)
class SwingPoint:
    """A confirmed fractal swing high or low."""

    index: int
    ts: datetime
    price: float
    kind: SwingKind
    confirmed_index: int


@dataclass(frozen=True)
class PriceLevel:
    """A clustered support/resistance level."""

    price: float
    touches: int
    kind: str  # "support" | "resistance" | "level"


@dataclass(frozen=True)
class Zone:
    """A supply or demand zone derived from a swing and the impulse that left it."""

    kind: str  # "supply" | "demand"
    low: float
    high: float
    created_index: int
    confirmed_index: int


@dataclass(frozen=True)
class CandlePattern:
    """One detected candlestick pattern on a specific bar."""

    index: int
    ts: datetime
    name: str
    direction: str  # "bullish" | "bearish" | "neutral"


@dataclass(frozen=True)
class TrendAssessment:
    """Trend classification plus the swing evidence behind it."""

    direction: TrendDirection
    higher_highs: bool | None
    higher_lows: bool | None
    last_swing_high: float | None
    last_swing_low: float | None
    swing_high_count: int
    swing_low_count: int


@dataclass(frozen=True)
class RegimeAssessment:
    """Regime classification from ATR percentile plus trend structure."""

    regime: Regime
    trend: TrendDirection
    atr: float | None
    atr_percentile: float | None


def _slice(candles: Sequence[Candle], as_of_index: int | None) -> Sequence[Candle]:
    if as_of_index is None:
        return candles
    if as_of_index < 0 or as_of_index >= len(candles):
        raise ValueError(f"as_of_index {as_of_index} out of range for {len(candles)} candles")
    return candles[: as_of_index + 1]


def _check_window(left: int, right: int) -> None:
    if left < 1 or right < 1:
        raise ValueError("swing window must be at least 1 bar on each side")


def find_swings(
    candles: Sequence[Candle],
    left: int = 2,
    right: int = 2,
) -> list[SwingPoint]:
    """Fractal swing highs/lows.

    Bar ``i`` is a swing high when its high is strictly above every high in the
    ``left`` bars before and ``right`` bars after it; a swing low is the mirror
    with lows. Equal highs/lows do not qualify, so a level is reported once.
    The swing is only knowable at ``confirmed_index = i + right``.
    """
    _check_window(left, right)
    n = len(candles)
    swings: list[SwingPoint] = []
    for i in range(left, n - right):
        bar = candles[i]
        left_bars = candles[i - left : i]
        right_bars = candles[i + 1 : i + right + 1]
        is_high = all(b.high < bar.high for b in left_bars) and all(
            b.high < bar.high for b in right_bars
        )
        is_low = all(b.low > bar.low for b in left_bars) and all(
            b.low > bar.low for b in right_bars
        )
        confirmed = i + right
        if is_high:
            swings.append(SwingPoint(i, bar.ts, bar.high, SwingKind.HIGH, confirmed))
        if is_low:
            swings.append(SwingPoint(i, bar.ts, bar.low, SwingKind.LOW, confirmed))
    swings.sort(key=lambda s: (s.index, s.kind.value))
    return swings


def confirmed_swings(
    swings: Sequence[SwingPoint],
    as_of_index: int,
) -> list[SwingPoint]:
    """Only the swings whose confirmation bar is at or before ``as_of_index``."""
    return [s for s in swings if s.confirmed_index <= as_of_index]


def _assess_from_swings(swings: Sequence[SwingPoint]) -> TrendAssessment:
    highs = [s for s in swings if s.kind is SwingKind.HIGH]
    lows = [s for s in swings if s.kind is SwingKind.LOW]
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
    return TrendAssessment(
        direction=direction,
        higher_highs=higher_highs,
        higher_lows=higher_lows,
        last_swing_high=highs[-1].price if highs else None,
        last_swing_low=lows[-1].price if lows else None,
        swing_high_count=len(highs),
        swing_low_count=len(lows),
    )


def classify_trend(
    swings: Sequence[SwingPoint],
    as_of_index: int | None = None,
) -> TrendDirection:
    """Higher-highs + higher-lows = up, lower-highs + lower-lows = down, else ranging."""
    visible = swings if as_of_index is None else confirmed_swings(swings, as_of_index)
    return _assess_from_swings(visible).direction


def assess_trend(
    candles: Sequence[Candle],
    as_of_index: int | None = None,
    left: int = 2,
    right: int = 2,
) -> TrendAssessment:
    """Detect swings on bars up to ``as_of_index`` and classify the trend."""
    window = _slice(candles, as_of_index)
    last = len(window) - 1
    swings = find_swings(window, left=left, right=right)
    return _assess_from_swings(confirmed_swings(swings, last))


def cluster_price_levels(
    prices: Sequence[float],
    tolerance_pct: float = 0.5,
    reference_price: float | None = None,
) -> list[PriceLevel]:
    """Greedy cluster of nearby prices into support/resistance levels.

    Prices within ``tolerance_pct`` percent of a cluster's running mean join it.
    With ``reference_price`` set, levels below it are support, above it are
    resistance and an exact match is a plain level. Results are sorted by price
    descending.
    """
    if tolerance_pct <= 0:
        raise ValueError("tolerance_pct must be positive")
    if not prices:
        return []
    ordered = sorted(float(p) for p in prices)
    clusters: list[list[float]] = []
    means: list[float] = []
    for price in ordered:
        if clusters:
            mean = means[-1]
            if mean != 0 and abs(price - mean) / mean * 100.0 <= tolerance_pct:
                clusters[-1].append(price)
                means[-1] = sum(clusters[-1]) / len(clusters[-1])
                continue
        clusters.append([price])
        means.append(price)
    levels: list[PriceLevel] = []
    for group, mean in zip(clusters, means):
        if reference_price is None:
            kind = "level"
        elif mean < reference_price:
            kind = "support"
        elif mean > reference_price:
            kind = "resistance"
        else:
            kind = "level"
        levels.append(PriceLevel(price=mean, touches=len(group), kind=kind))
    levels.sort(key=lambda level: level.price, reverse=True)
    return levels


def find_support_resistance(
    candles: Sequence[Candle],
    as_of_index: int | None = None,
    left: int = 2,
    right: int = 2,
    tolerance_pct: float = 0.5,
) -> list[PriceLevel]:
    """Cluster confirmed swing highs/lows into levels relative to the latest close."""
    window = _slice(candles, as_of_index)
    if not window:
        return []
    last = len(window) - 1
    swings = confirmed_swings(find_swings(window, left=left, right=right), last)
    return cluster_price_levels(
        [s.price for s in swings],
        tolerance_pct=tolerance_pct,
        reference_price=window[last].close,
    )


def nearest_levels(
    levels: Sequence[PriceLevel],
    price: float,
) -> tuple[PriceLevel | None, PriceLevel | None]:
    """Return (nearest support below price, nearest resistance above price)."""
    supports = [lv for lv in levels if lv.price <= price]
    resistances = [lv for lv in levels if lv.price > price]
    support = max(supports, key=lambda lv: lv.price) if supports else None
    resistance = min(resistances, key=lambda lv: lv.price) if resistances else None
    return support, resistance


def find_zones(
    candles: Sequence[Candle],
    as_of_index: int | None = None,
    swing_left: int = 2,
    swing_right: int = 2,
    impulse_bars: int = 3,
    impulse_atr_mult: float = 1.5,
    atr_period: int = 14,
) -> list[Zone]:
    """Supply/demand zones from swings followed by an ATR-scaled impulse.

    A confirmed swing low is a demand zone when, within ``impulse_bars`` bars
    after it, some bar closes above the swing bar's high by more than
    ``impulse_atr_mult`` times the ATR at the swing. The zone spans the swing
    bar's low to the top of its body. A swing high is a supply zone on the
    mirror rule (close below the swing low by the same margin), spanning the
    bottom of its body to the high. ``confirmed_index`` is the impulse bar.
    """
    if impulse_bars < 1:
        raise ValueError("impulse_bars must be at least 1")
    if impulse_atr_mult <= 0:
        raise ValueError("impulse_atr_mult must be positive")
    window = _slice(candles, as_of_index)
    if not window:
        return []
    last = len(window) - 1
    swings = confirmed_swings(find_swings(window, left=swing_left, right=swing_right), last)
    atr_series = atr(window, atr_period)
    tr = true_range(window)

    zones: list[Zone] = []
    for swing in swings:
        base = window[swing.index]
        atr_at = atr_series[swing.index]
        if atr_at is None:
            available = tr[: swing.index + 1]
            atr_at = sum(available) / len(available) if available else 0.0
        threshold = impulse_atr_mult * atr_at
        end = min(last, swing.index + impulse_bars)
        for j in range(swing.index + 1, end + 1):
            candle = window[j]
            if swing.kind is SwingKind.LOW and candle.close > base.high + threshold:
                zones.append(
                    Zone(
                        kind="demand",
                        low=base.low,
                        high=max(base.open, base.close),
                        created_index=swing.index,
                        confirmed_index=max(j, swing.confirmed_index),
                    )
                )
                break
            if swing.kind is SwingKind.HIGH and candle.close < base.low - threshold:
                zones.append(
                    Zone(
                        kind="supply",
                        low=min(base.open, base.close),
                        high=base.high,
                        created_index=swing.index,
                        confirmed_index=max(j, swing.confirmed_index),
                    )
                )
                break
    zones.sort(key=lambda z: (z.confirmed_index, z.created_index))
    return zones


def _candle_patterns_at(
    prev: Candle | None,
    bar: Candle,
    index: int,
) -> list[CandlePattern]:
    found: list[CandlePattern] = []
    body = abs(bar.close - bar.open)
    range_ = bar.high - bar.low
    upper_wick = bar.high - max(bar.open, bar.close)
    lower_wick = min(bar.open, bar.close) - bar.low

    def add(name: str, direction: str) -> None:
        found.append(CandlePattern(index=index, ts=bar.ts, name=name, direction=direction))

    if prev is not None:
        prev_body = abs(prev.close - prev.open)
        prev_bullish = prev.close > prev.open
        prev_bearish = prev.close < prev.open
        cur_bullish = bar.close > bar.open
        cur_bearish = bar.close < bar.open
        if (
            prev_bearish
            and cur_bullish
            and body > prev_body > 0
            and bar.open <= prev.close
            and bar.close >= prev.open
        ):
            add("bullish_engulfing", "bullish")
        if (
            prev_bullish
            and cur_bearish
            and body > prev_body > 0
            and bar.open >= prev.close
            and bar.close <= prev.open
        ):
            add("bearish_engulfing", "bearish")
        if bar.high <= prev.high and bar.low >= prev.low:
            add("inside_bar", "neutral")

    if range_ > 0:
        if body <= DOJI_MAX_BODY_RATIO * range_:
            add("doji", "neutral")
        if (
            body > 0
            and body <= 0.5 * range_
            and lower_wick >= HAMMER_WICK_MULTIPLIER * body
            and upper_wick <= body
        ):
            add("hammer", "bullish")
        if (
            body > 0
            and body <= 0.5 * range_
            and upper_wick >= HAMMER_WICK_MULTIPLIER * body
            and lower_wick <= body
        ):
            add("shooting_star", "bearish")
        if body <= PIN_BAR_MAX_BODY_RATIO * range_ and max(lower_wick, upper_wick) >= (
            PIN_BAR_MIN_WICK_RATIO * range_
        ):
            if lower_wick > upper_wick:
                add("pin_bar", "bullish")
            elif upper_wick > lower_wick:
                add("pin_bar", "bearish")
            else:
                add("pin_bar", "neutral")
    found.sort(key=lambda p: p.name)
    return found


def detect_candlestick_patterns(
    candles: Sequence[Candle],
    as_of_index: int | None = None,
) -> list[CandlePattern]:
    """Detect the documented pattern list on bars up to ``as_of_index``.

    Documented patterns: bullish/bearish engulfing, hammer, shooting star, doji,
    bullish/bearish pin bar and inside bar. Thresholds are module constants
    (doji body <= 10% of range; pin bar wick >= 60% and body <= 25% of range;
    hammer/shooting-star wick >= 2x body with the opposite wick <= body).
    """
    window = _slice(candles, as_of_index)
    patterns: list[CandlePattern] = []
    for i, bar in enumerate(window):
        prev = window[i - 1] if i > 0 else None
        patterns.extend(_candle_patterns_at(prev, bar, i))
    return patterns


def patterns_on_bar(
    candles: Sequence[Candle],
    index: int | None = None,
) -> list[CandlePattern]:
    """Patterns on one bar (default: the last bar), using only bars up to it."""
    if not candles:
        return []
    idx = len(candles) - 1 if index is None else index
    if idx < 0 or idx >= len(candles):
        raise ValueError(f"index {idx} out of range for {len(candles)} candles")
    prev = candles[idx - 1] if idx > 0 else None
    return _candle_patterns_at(prev, candles[idx], idx)


def classify_regime(
    candles: Sequence[Candle],
    as_of_index: int | None = None,
    atr_period: int = 14,
    lookback: int = 100,
    high_volatility_percentile: float = 80.0,
    left: int = 2,
    right: int = 2,
) -> RegimeAssessment:
    """Regime from ATR percentile and trend structure.

    ``atr_percentile`` is the mid-rank percentile of the current ATR among the
    last ``lookback`` ATR readings (0-100; ties count half, so a flat ATR sits
    near 50 rather than 100). When it reaches ``high_volatility_percentile``
    the regime is HIGH_VOLATILITY; otherwise an up/down trend from
    :func:`assess_trend` maps to TRENDING_UP/TRENDING_DOWN and everything else to
    RANGING.
    """
    if lookback < 2:
        raise ValueError("lookback must be at least 2")
    if not 0 < high_volatility_percentile <= 100:
        raise ValueError("high_volatility_percentile must be in (0, 100]")
    window = _slice(candles, as_of_index)
    trend = assess_trend(window, left=left, right=right)
    atr_series = atr(window, atr_period)
    current_atr = atr_series[-1] if atr_series else None
    percentile: float | None = None
    if current_atr is not None:
        readings = [v for v in atr_series[-lookback:] if v is not None]
        if readings:
            below = sum(1 for v in readings if v < current_atr)
            equal = sum(1 for v in readings if v == current_atr)
            percentile = 100.0 * (below + 0.5 * equal) / len(readings)
    if percentile is not None and percentile >= high_volatility_percentile:
        regime = Regime.HIGH_VOLATILITY
    elif trend.direction is TrendDirection.UP:
        regime = Regime.TRENDING_UP
    elif trend.direction is TrendDirection.DOWN:
        regime = Regime.TRENDING_DOWN
    else:
        regime = Regime.RANGING
    return RegimeAssessment(
        regime=regime,
        trend=trend.direction,
        atr=current_atr,
        atr_percentile=percentile,
    )


__all__ = [
    "CandlePattern",
    "DOJI_MAX_BODY_RATIO",
    "PIN_BAR_MAX_BODY_RATIO",
    "PIN_BAR_MIN_WICK_RATIO",
    "PriceLevel",
    "Regime",
    "RegimeAssessment",
    "SwingKind",
    "SwingPoint",
    "TrendAssessment",
    "TrendDirection",
    "Zone",
    "assess_trend",
    "classify_regime",
    "classify_trend",
    "cluster_price_levels",
    "confirmed_swings",
    "detect_candlestick_patterns",
    "find_support_resistance",
    "find_swings",
    "find_zones",
    "nearest_levels",
    "patterns_on_bar",
]
