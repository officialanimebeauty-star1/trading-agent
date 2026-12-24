from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.data.schemas import Candle
from olamyad_agent.market.structure import (
    PriceLevel,
    Regime,
    SwingKind,
    TrendDirection,
    assess_trend,
    classify_regime,
    classify_trend,
    cluster_price_levels,
    confirmed_swings,
    detect_candlestick_patterns,
    find_support_resistance,
    find_swings,
    find_zones,
    nearest_levels,
    patterns_on_bar,
)

START = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _hl_candles(high_low: list[tuple[float, float]]) -> list[Candle]:
    out = []
    for i, (high, low) in enumerate(high_low):
        mid = (high + low) / 2.0
        out.append(Candle(START + timedelta(hours=i), mid, high, low, mid, 1.0))
    return out


def _ohlc_candles(rows: list[tuple[float, float, float, float]]) -> list[Candle]:
    return [
        Candle(START + timedelta(hours=i), o, h, l, c, 1.0)
        for i, (o, h, l, c) in enumerate(rows)
    ]


# Zigzag series (left=1, right=1 swings): peak 13 then 14, trough 9 then 10.
UP_CONSTANT = [
    (10, 8), (11, 9), (12, 10), (13, 11), (12, 10), (11, 9), (12, 10),
    (13, 11), (14, 12), (13, 11), (12, 10), (13, 11), (14, 12),
]
DOWN_CONSTANT = [(22 - low, 22 - high) for high, low in UP_CONSTANT]
# Peaks 13 -> 14 (higher) but troughs 9 -> 8 (lower): mixed structure.
RANGING_MIXED = [
    (10, 8), (11, 9), (12, 10), (13, 11), (12, 10), (11, 9), (12, 10),
    (13, 11), (14, 12), (13, 11), (12, 9), (11, 8), (12, 9), (13, 10),
]


class TestSwings(unittest.TestCase):
    def test_single_swing_high_and_low(self) -> None:
        peak = _hl_candles([(1, 0.5), (2, 1.5), (3, 2.5), (2, 1.5), (1, 0.5)])
        swings = find_swings(peak, left=1, right=1)
        self.assertEqual(len(swings), 1)
        self.assertEqual(swings[0].kind, SwingKind.HIGH)
        self.assertEqual(swings[0].index, 2)
        self.assertEqual(swings[0].price, 3.0)
        self.assertEqual(swings[0].confirmed_index, 3)

        trough = _hl_candles([(4, 3), (3, 2), (2, 1), (3, 2), (4, 3)])
        swings = find_swings(trough, left=1, right=1)
        self.assertEqual(len(swings), 1)
        self.assertEqual(swings[0].kind, SwingKind.LOW)
        self.assertEqual(swings[0].price, 1.0)

    def test_equal_highs_do_not_count_as_swing(self) -> None:
        candles = _hl_candles([(1, 0.5), (2, 1.5), (2, 1.5), (1, 0.5)])
        self.assertEqual(find_swings(candles, left=1, right=1), [])

    def test_confirmed_swings_hide_future_confirmation(self) -> None:
        candles = _hl_candles([(1, 0.5), (2, 1.5), (3, 2.5), (2, 1.5), (1, 0.5)])
        swings = find_swings(candles, left=1, right=1)
        self.assertEqual(confirmed_swings(swings, 2), [])
        self.assertEqual(len(confirmed_swings(swings, 3)), 1)

    def test_invalid_window_raises(self) -> None:
        with self.assertRaises(ValueError):
            find_swings(_hl_candles(UP_CONSTANT), left=0, right=1)


class TestTrend(unittest.TestCase):
    def test_uptrend_higher_highs_and_higher_lows(self) -> None:
        result = assess_trend(_hl_candles(UP_CONSTANT), left=1, right=1)
        self.assertEqual(result.direction, TrendDirection.UP)
        self.assertTrue(result.higher_highs)
        self.assertTrue(result.higher_lows)
        self.assertEqual(result.swing_high_count, 2)
        self.assertEqual(result.swing_low_count, 2)
        self.assertEqual(result.last_swing_high, 14.0)
        self.assertEqual(result.last_swing_low, 10.0)

    def test_downtrend_lower_highs_and_lower_lows(self) -> None:
        result = assess_trend(_hl_candles(DOWN_CONSTANT), left=1, right=1)
        self.assertEqual(result.direction, TrendDirection.DOWN)
        self.assertFalse(result.higher_highs)
        self.assertFalse(result.higher_lows)

    def test_mixed_structure_is_ranging(self) -> None:
        result = assess_trend(_hl_candles(RANGING_MIXED), left=1, right=1)
        self.assertEqual(result.direction, TrendDirection.RANGING)
        self.assertTrue(result.higher_highs)
        self.assertFalse(result.higher_lows)

    def test_no_swings_is_ranging(self) -> None:
        flat = _hl_candles([(10, 9)] * 10)
        self.assertEqual(assess_trend(flat).direction, TrendDirection.RANGING)
        self.assertEqual(classify_trend([]), TrendDirection.RANGING)

    def test_classify_trend_as_of_filter(self) -> None:
        candles = _hl_candles(UP_CONSTANT)
        swings = find_swings(candles, left=1, right=1)
        first_high = min(s.index for s in swings if s.kind is SwingKind.HIGH)
        before = classify_trend(swings, as_of_index=first_high)
        self.assertEqual(before, TrendDirection.RANGING)  # only one high confirmed


class TestLevels(unittest.TestCase):
    def test_cluster_price_levels(self) -> None:
        levels = cluster_price_levels(
            [100.0, 100.2, 100.4, 105.0, 105.1], tolerance_pct=0.5, reference_price=103.0
        )
        self.assertEqual(len(levels), 2)
        self.assertAlmostEqual(levels[0].price, 105.05, places=6)
        self.assertEqual(levels[0].touches, 2)
        self.assertEqual(levels[0].kind, "resistance")
        self.assertAlmostEqual(levels[1].price, 100.2, places=6)
        self.assertEqual(levels[1].touches, 3)
        self.assertEqual(levels[1].kind, "support")

    def test_cluster_no_reference_is_plain_level(self) -> None:
        levels = cluster_price_levels([10.0, 10.1], tolerance_pct=1.0)
        self.assertEqual(levels[0].kind, "level")

    def test_cluster_empty_and_invalid_tolerance(self) -> None:
        self.assertEqual(cluster_price_levels([]), [])
        with self.assertRaises(ValueError):
            cluster_price_levels([1.0], tolerance_pct=0.0)

    def test_support_resistance_relative_to_last_close(self) -> None:
        candles = _hl_candles(UP_CONSTANT)
        levels = find_support_resistance(candles, left=1, right=1)
        self.assertGreaterEqual(len(levels), 3)
        last_close = candles[-1].close
        for level in levels:
            if level.price < last_close:
                self.assertEqual(level.kind, "support")
            elif level.price > last_close:
                self.assertEqual(level.kind, "resistance")
        prices = [lv.price for lv in levels]
        self.assertEqual(prices, sorted(prices, reverse=True))

    def test_nearest_levels(self) -> None:
        levels = [
            PriceLevel(price=120.0, touches=2, kind="resistance"),
            PriceLevel(price=95.0, touches=1, kind="support"),
            PriceLevel(price=105.0, touches=3, kind="support"),
            PriceLevel(price=110.0, touches=1, kind="resistance"),
        ]
        support, resistance = nearest_levels(levels, 107.0)
        self.assertEqual(support.price, 105.0)
        self.assertEqual(resistance.price, 110.0)
        none_support, some_resistance = nearest_levels(levels, 90.0)
        self.assertIsNone(none_support)
        self.assertEqual(some_resistance.price, 95.0)


class TestZones(unittest.TestCase):
    def test_demand_zone_after_upward_impulse(self) -> None:
        candles = _ohlc_candles([
            (99, 100, 98, 99),
            (98, 100, 97, 98),
            (97, 99, 95, 96),     # swing low at 2
            (96, 106, 96, 105),   # impulse bar closes above 99 + 1.5*ATR
            (105, 107, 104, 106),
        ])
        zones = find_zones(
            candles, swing_left=1, swing_right=1, impulse_bars=2,
            impulse_atr_mult=1.5, atr_period=2,
        )
        self.assertEqual(len(zones), 1)
        zone = zones[0]
        self.assertEqual(zone.kind, "demand")
        self.assertEqual(zone.low, 95.0)
        self.assertEqual(zone.high, 97.0)
        self.assertEqual(zone.created_index, 2)
        self.assertEqual(zone.confirmed_index, 3)

    def test_supply_zone_after_downward_impulse(self) -> None:
        candles = _ohlc_candles([
            (101, 102, 100, 101),
            (102, 103, 100, 102),
            (103, 105, 101, 104),  # swing high at 2
            (95, 104, 94, 95),     # impulse down
            (94, 96, 93, 94),
        ])
        zones = find_zones(
            candles, swing_left=1, swing_right=1, impulse_bars=2,
            impulse_atr_mult=1.5, atr_period=2,
        )
        self.assertEqual(len(zones), 1)
        zone = zones[0]
        self.assertEqual(zone.kind, "supply")
        self.assertEqual(zone.low, 103.0)
        self.assertEqual(zone.high, 105.0)
        self.assertEqual(zone.confirmed_index, 3)

    def test_no_zone_without_impulse(self) -> None:
        candles = _ohlc_candles([
            (99, 100, 98, 99),
            (98, 100, 97, 98),
            (97, 99, 95, 96),
            (96, 97, 95, 96.5),  # tiny bounce, far below threshold
            (96.5, 98, 95, 97),
        ])
        self.assertEqual(
            find_zones(candles, swing_left=1, swing_right=1, impulse_bars=2, atr_period=2),
            [],
        )

    def test_invalid_zone_args(self) -> None:
        candles = _ohlc_candles([(1, 2, 0.5, 1.5)] * 5)
        with self.assertRaises(ValueError):
            find_zones(candles, impulse_bars=0)
        with self.assertRaises(ValueError):
            find_zones(candles, impulse_atr_mult=0)


class TestCandlestickPatterns(unittest.TestCase):
    def _patterns(self, rows: list[tuple[float, float, float, float]]) -> list[tuple[str, str]]:
        return [(p.name, p.direction) for p in detect_candlestick_patterns(_ohlc_candles(rows))]

    def test_bullish_and_bearish_engulfing(self) -> None:
        bull = self._patterns([
            (10.0, 10.0, 8.5, 9.0),     # bearish bar, body 1
            (8.8, 10.5, 8.5, 10.2),     # bullish bar engulfs body
        ])
        self.assertIn(("bullish_engulfing", "bullish"), bull)
        self.assertNotIn(("bearish_engulfing", "bearish"), bull)

        bear = self._patterns([
            (9.0, 10.5, 9.0, 10.0),     # bullish bar, body 1
            (10.2, 10.5, 8.5, 8.8),     # bearish bar engulfs body
        ])
        self.assertIn(("bearish_engulfing", "bearish"), bear)

    def test_hammer_and_shooting_star(self) -> None:
        hammer = self._patterns([(9.5, 10.05, 8.5, 10.0)])
        self.assertIn(("hammer", "bullish"), hammer)
        star = self._patterns([(10.5, 11.5, 9.95, 10.0)])
        self.assertIn(("shooting_star", "bearish"), star)

    def test_doji(self) -> None:
        doji = self._patterns([(10.0, 10.5, 9.5, 10.0)])
        self.assertIn(("doji", "neutral"), doji)

    def test_pin_bars(self) -> None:
        bullish = self._patterns([(10.0, 10.25, 9.0, 10.2)])
        self.assertIn(("pin_bar", "bullish"), bullish)
        bearish = self._patterns([(10.2, 11.0, 9.75, 10.0)])
        self.assertIn(("pin_bar", "bearish"), bearish)

    def test_inside_bar(self) -> None:
        patterns = self._patterns([
            (10.0, 12.0, 8.0, 11.0),
            (10.5, 11.5, 9.0, 11.0),
        ])
        self.assertIn(("inside_bar", "neutral"), patterns)

    def test_outside_bar_is_not_inside_bar(self) -> None:
        patterns = self._patterns([
            (10.0, 11.0, 9.0, 10.5),
            (9.5, 12.0, 8.0, 10.0),
        ])
        self.assertNotIn(("inside_bar", "neutral"), patterns)

    def test_patterns_on_bar_uses_only_bars_up_to_it(self) -> None:
        rows = [
            (10.0, 10.0, 8.5, 9.0),
            (8.8, 10.5, 8.5, 10.2),
            (10.0, 10.5, 9.5, 10.0),
        ]
        candles = _ohlc_candles(rows)
        self.assertIn("bullish_engulfing", [p.name for p in patterns_on_bar(candles, 1)])
        self.assertIn("doji", [p.name for p in patterns_on_bar(candles)])


class TestRegime(unittest.TestCase):
    def test_trending_up_regime(self) -> None:
        candles = _hl_candles(UP_CONSTANT)
        result = classify_regime(candles, atr_period=3, lookback=10, left=1, right=1)
        self.assertEqual(result.regime, Regime.TRENDING_UP)
        self.assertEqual(result.trend, TrendDirection.UP)
        self.assertAlmostEqual(result.atr_percentile, 50.0)

    def test_trending_down_regime(self) -> None:
        candles = _hl_candles(DOWN_CONSTANT)
        result = classify_regime(candles, atr_period=3, lookback=10, left=1, right=1)
        self.assertEqual(result.regime, Regime.TRENDING_DOWN)

    def test_ranging_regime(self) -> None:
        candles = _hl_candles([(10.0, 9.0)] * 20)
        result = classify_regime(candles, atr_period=3, lookback=10)
        self.assertEqual(result.regime, Regime.RANGING)
        self.assertEqual(result.trend, TrendDirection.RANGING)

    def test_high_volatility_overrides_trend(self) -> None:
        base = _hl_candles(UP_CONSTANT * 4)
        start = base[-1].ts + timedelta(hours=1)
        wild = [
            Candle(start + timedelta(hours=i), 100.0, 115.0 + 5 * i, 80.0 - 5 * i, 100.0, 1.0)
            for i in range(5)
        ]
        candles = base + wild
        result = classify_regime(candles, atr_period=3, lookback=20, left=1, right=1)
        self.assertEqual(result.regime, Regime.HIGH_VOLATILITY)
        self.assertGreaterEqual(result.atr_percentile, 80.0)

    def test_insufficient_atr_leaves_percentile_none(self) -> None:
        candles = _hl_candles(UP_CONSTANT[:2])
        result = classify_regime(candles, atr_period=14)
        self.assertIsNone(result.atr)
        self.assertIsNone(result.atr_percentile)

    def test_invalid_regime_args(self) -> None:
        candles = _hl_candles(UP_CONSTANT)
        with self.assertRaises(ValueError):
            classify_regime(candles, lookback=1)
        with self.assertRaises(ValueError):
            classify_regime(candles, high_volatility_percentile=0)


class TestStructureCausality(unittest.TestCase):
    def test_as_of_index_matches_truncated_prefix(self) -> None:
        candles = _hl_candles(UP_CONSTANT + RANGING_MIXED)
        cut = 16
        prefix = candles[: cut + 1]
        self.assertEqual(
            [s for s in find_swings(candles, left=1, right=1) if s.index <= cut - 1],
            [s for s in find_swings(prefix, left=1, right=1) if s.index <= cut - 1],
        )
        self.assertEqual(
            assess_trend(candles, as_of_index=cut, left=1, right=1),
            assess_trend(prefix, left=1, right=1),
        )
        self.assertEqual(
            classify_regime(candles, as_of_index=cut, atr_period=3, lookback=10, left=1, right=1),
            classify_regime(prefix, atr_period=3, lookback=10, left=1, right=1),
        )
        self.assertEqual(
            find_support_resistance(candles, as_of_index=cut, left=1, right=1),
            find_support_resistance(prefix, left=1, right=1),
        )
        self.assertEqual(
            find_zones(candles, as_of_index=cut, swing_left=1, swing_right=1),
            find_zones(prefix, swing_left=1, swing_right=1),
        )
        self.assertEqual(
            detect_candlestick_patterns(candles, as_of_index=cut),
            detect_candlestick_patterns(prefix),
        )

    def test_out_of_range_as_of_index_raises(self) -> None:
        candles = _hl_candles(UP_CONSTANT)
        with self.assertRaises(ValueError):
            assess_trend(candles, as_of_index=99)


if __name__ == "__main__":
    unittest.main()
