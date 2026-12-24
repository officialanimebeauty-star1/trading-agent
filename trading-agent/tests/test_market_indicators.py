from __future__ import annotations

import json
import math
import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Candle
from olamyad_agent.market import indicators as ind
from tests.support import FIXTURES


def _fixture_candles() -> list[Candle]:
    data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
    return normalize_rows(data["rows"])


def _candles(rows: list[tuple[float, float, float, float, float]]) -> list[Candle]:
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    return [
        Candle(
            ts=start + timedelta(minutes=i),
            open=o,
            high=h,
            low=l,
            close=c,
            volume=v,
        )
        for i, (o, h, l, c, v) in enumerate(rows)
    ]


class TestSmaEma(unittest.TestCase):
    def test_sma_hand_checked(self) -> None:
        self.assertEqual(
            ind.sma([1, 2, 3, 4, 5], 3),
            [None, None, 2.0, 3.0, 4.0],
        )

    def test_sma_period_one_is_identity(self) -> None:
        self.assertEqual(ind.sma([4.0, 2.5, 9.0], 1), [4.0, 2.5, 9.0])

    def test_sma_insufficient_history_is_all_none(self) -> None:
        self.assertEqual(ind.sma([1, 2], 5), [None, None])

    def test_sma_invalid_period_raises(self) -> None:
        with self.assertRaises(ValueError):
            ind.sma([1, 2, 3], 0)
        with self.assertRaises(ValueError):
            ind.sma([1, 2, 3], -2)

    def test_ema_hand_checked(self) -> None:
        # seed at index 2 = (10+12+11)/3 = 11, alpha = 2/4 = 0.5
        # idx3 = 0.5*13 + 0.5*11 = 12; idx4 = 0.5*15 + 0.5*12 = 13.5
        self.assertEqual(
            ind.ema([10, 12, 11, 13, 15], 3),
            [None, None, 11.0, 12.0, 13.5],
        )

    def test_ema_period_one_is_identity(self) -> None:
        self.assertEqual(ind.ema([10, 12, 11], 1), [10.0, 12.0, 11.0])

    def test_ema_set_keys_by_period(self) -> None:
        result = ind.ema_set([1, 2, 3, 4, 5], [2, 3])
        self.assertEqual(set(result), {2, 3})
        self.assertEqual(ind.sma_set([1, 2, 3], [2]), {2: [None, 1.5, 2.5]})


class TestRsi(unittest.TestCase):
    # StockCharts/Wilder-style 38-close series, period 14.
    CLOSES = [
        54.8, 56.8, 57.85, 59.85, 60.57, 61.1, 62.17, 60.6, 62.35, 62.15,
        62.35, 61.45, 62.8, 61.37, 62.5, 62.57, 60.8, 59.37, 60.35, 62.35,
        62.17, 62.55, 64.55, 64.37, 65.3, 64.42, 62.9, 61.6, 62.05, 60.05,
        59.7, 60.9, 60.25, 58.27, 58.7, 57.72, 58.1, 58.2,
    ]

    def test_rsi_hand_checked_first_values(self) -> None:
        # First 14 changes: gains sum 11.8, losses sum 4.1 -> avg 0.842857 / 0.292857
        # RS = 2.87804878 -> RSI = 100 - 100/(1+RS) = 74.21383648
        values = ind.rsi(self.CLOSES, 14)
        self.assertIsNone(values[13])
        self.assertAlmostEqual(values[14], 74.21383648, places=6)
        # Next bar gains +0.07: Wilder smoothing -> 74.33551618
        self.assertAlmostEqual(values[15], 74.33551618, places=6)

    def test_rsi_flat_series_is_50(self) -> None:
        values = ind.rsi([100.0] * 20, 14)
        self.assertIsNone(values[13])
        self.assertAlmostEqual(values[14], 50.0)
        self.assertAlmostEqual(values[-1], 50.0)

    def test_rsi_strictly_rising_is_100_falling_is_0(self) -> None:
        rising = ind.rsi([100 + i for i in range(20)], 14)
        falling = ind.rsi([100 - i for i in range(20)], 14)
        self.assertAlmostEqual(rising[-1], 100.0)
        self.assertAlmostEqual(falling[-1], 0.0)


class TestMacd(unittest.TestCase):
    def test_macd_hand_checked(self) -> None:
        # fast=2, slow=3, signal=2 on [10,12,11,13,15]
        # EMA2: [None, 11, 12.3333, 13.7778]; EMA3: [None, None, 11, 13]
        # line: [None, None, 0, 1/3, 11/18]; signal seeded at idx3=(0+1/3)/2=1/6
        # idx4 signal = 2/3*(11/18) + 1/3*(1/6) = 25/54
        result = ind.macd([10, 12, 11, 13, 15], fast=2, slow=3, signal=2)
        self.assertEqual(result.macd[:3], [None, None, 0.0])
        self.assertAlmostEqual(result.macd[3], 1 / 3, places=9)
        self.assertAlmostEqual(result.macd[4], 11 / 18, places=9)
        self.assertEqual(result.signal[:3], [None, None, None])
        self.assertAlmostEqual(result.signal[3], 1 / 6, places=9)
        self.assertAlmostEqual(result.signal[4], 25 / 54, places=9)
        self.assertAlmostEqual(result.histogram[4], 11 / 18 - 25 / 54, places=9)

    def test_macd_fast_must_be_smaller_than_slow(self) -> None:
        with self.assertRaises(ValueError):
            ind.macd([1, 2, 3], fast=5, slow=5)

    def test_macd_short_series_partial_warmup(self) -> None:
        result = ind.macd([1, 2, 3], fast=2, slow=3, signal=2)
        # slow EMA completes at index 2, so the MACD line exists there
        self.assertIsNone(result.macd[1])
        self.assertIsNotNone(result.macd[2])
        # the signal line needs two MACD values, so signal/histogram stay None
        self.assertTrue(all(v is None for v in result.signal))
        self.assertTrue(all(v is None for v in result.histogram))


class TestAtr(unittest.TestCase):
    def test_atr_hand_checked(self) -> None:
        candles = _candles([
            (9.0, 10.0, 8.0, 9.0, 1.0),     # TR0 = 2
            (8.5, 11.0, 7.0, 8.5, 1.0),     # TR1 = max(4, 2, 2) = 4
            (9.0, 10.0, 8.0, 9.0, 1.0),     # TR2 = max(2, 1.5, 0.5) = 2
            (11.5, 12.0, 9.0, 11.5, 1.0),   # TR3 = 3
            (12.0, 14.0, 13.0, 13.5, 1.0),  # TR4 = max(1, 2.5, 1.5) = 2.5
        ])
        values = ind.atr(candles, 3)
        self.assertEqual(values[:3], [None, None, None])
        # ATR3 = mean(TR1..TR3) = (4+2+3)/3 = 3
        self.assertAlmostEqual(values[3], 3.0)
        # ATR4 = (3*2 + 2.5)/3 = 2.8333333
        self.assertAlmostEqual(values[4], 2.8333333333, places=8)

    def test_true_range_uses_previous_close_gap(self) -> None:
        candles = _candles([
            (9.0, 10.0, 8.0, 9.0, 1.0),
            (15.0, 16.0, 14.0, 15.0, 1.0),  # gap up: |16-9|=7 beats high-low=2
        ])
        self.assertEqual(ind.true_range(candles), [2.0, 7.0])


class TestBollinger(unittest.TestCase):
    def test_bollinger_hand_checked(self) -> None:
        bands = ind.bollinger_bands([1, 2, 3, 4, 5], period=5, num_std=2.0)
        self.assertEqual(bands.middle[:4], [None, None, None, None])
        self.assertAlmostEqual(bands.middle[4], 3.0)
        sqrt2 = math.sqrt(2.0)
        self.assertAlmostEqual(bands.upper[4], 3.0 + 2 * sqrt2, places=9)
        self.assertAlmostEqual(bands.lower[4], 3.0 - 2 * sqrt2, places=9)
        self.assertAlmostEqual(bands.width[4], 4 * sqrt2 / 3.0, places=9)
        self.assertAlmostEqual(bands.percent_b[4], (5 - (3 - 2 * sqrt2)) / (4 * sqrt2), places=9)

    def test_bollinger_constant_series_has_zero_width_and_50_percent_b(self) -> None:
        bands = ind.bollinger_bands([7.0] * 10, period=5)
        self.assertAlmostEqual(bands.upper[-1], 7.0)
        self.assertAlmostEqual(bands.lower[-1], 7.0)
        self.assertAlmostEqual(bands.width[-1], 0.0)
        self.assertAlmostEqual(bands.percent_b[-1], 50.0)


class TestStochasticRsi(unittest.TestCase):
    def test_warmup_indices(self) -> None:
        # rsi_period=3 -> first RSI at 3; raw needs 3 RSI readings -> 5;
        # k=SMA(3) of raw -> first at 7; d=SMA(3) of k -> first at 9.
        closes = [10, 12, 11, 13, 15, 14, 16, 15, 17, 19, 18, 20]
        result = ind.stochastic_rsi(
            closes, rsi_period=3, stoch_period=3, k_smooth=3, d_smooth=3
        )
        self.assertIsNone(result.k[6])
        self.assertIsNotNone(result.k[7])
        self.assertIsNone(result.d[8])
        self.assertIsNotNone(result.d[9])
        self.assertAlmostEqual(result.k[7], 21.848739495798302, places=6)
        self.assertAlmostEqual(result.d[9], 44.0702667074558, places=6)

    def test_flat_rsi_gives_50(self) -> None:
        result = ind.stochastic_rsi(
            [100.0] * 30, rsi_period=3, stoch_period=3, k_smooth=3, d_smooth=3
        )
        self.assertAlmostEqual(result.k[-1], 50.0)
        self.assertAlmostEqual(result.d[-1], 50.0)

    def test_values_stay_within_0_100_on_fixture(self) -> None:
        closes = [c.close for c in _fixture_candles()]
        result = ind.stochastic_rsi(closes)
        for value in result.k + result.d:
            if value is not None:
                self.assertGreaterEqual(value, 0.0)
                self.assertLessEqual(value, 100.0)


class TestVolumeSma(unittest.TestCase):
    def test_volume_sma_hand_checked(self) -> None:
        candles = _candles([
            (1, 1, 1, 1, 10),
            (1, 1, 1, 1, 20),
            (1, 1, 1, 1, 30),
            (1, 1, 1, 1, 40),
        ])
        self.assertEqual(ind.volume_sma(candles, 2), [None, 15.0, 25.0, 35.0])

    def test_last_value_helper(self) -> None:
        self.assertEqual(ind.last_value([None, 2.0]), 2.0)
        self.assertIsNone(ind.last_value([None, None]))
        self.assertIsNone(ind.last_value([]))


class TestBackendEquivalence(unittest.TestCase):
    def tearDown(self) -> None:
        ind.set_pure_python(False)

    def test_numpy_and_pure_paths_match(self) -> None:
        candles = _fixture_candles()
        closes = [c.close for c in candles]

        def compute():
            return {
                "sma": ind.sma(closes, 20),
                "ema": ind.ema(closes, 21),
                "rsi": ind.rsi(closes, 14),
                "macd": ind.macd(closes).histogram,
                "atr": ind.atr(candles, 14),
                "bb_upper": ind.bollinger_bands(closes, 20).upper,
                "stoch_k": ind.stochastic_rsi(closes).k,
                "vol": ind.volume_sma(candles, 20),
            }

        ind.set_pure_python(False)
        numpy_result = compute()
        ind.set_pure_python(True)
        self.assertEqual(ind.backend_in_use(), "python")
        pure_result = compute()

        for name, series in numpy_result.items():
            other = pure_result[name]
            self.assertEqual(len(series), len(other), name)
            for a, b in zip(series, other):
                self.assertEqual(a is None, b is None, name)
                if a is not None and b is not None:
                    self.assertAlmostEqual(a, b, places=8, msg=name)


class TestIndicatorCausality(unittest.TestCase):
    def test_past_values_unchanged_when_future_bars_added(self) -> None:
        candles = _fixture_candles()
        short = candles[:120]
        closes_long = [c.close for c in candles]
        closes_short = [c.close for c in short]
        for name, fn_short, fn_long in [
            ("rsi", ind.rsi(closes_short, 14), ind.rsi(closes_long, 14)),
            ("ema", ind.ema(closes_short, 21), ind.ema(closes_long, 21)),
            ("sma", ind.sma(closes_short, 20), ind.sma(closes_long, 20)),
            ("macd", ind.macd(closes_short).histogram, ind.macd(closes_long).histogram),
            ("atr", ind.atr(short, 14), ind.atr(candles, 14)),
            (
                "bb",
                ind.bollinger_bands(closes_short, 20).upper,
                ind.bollinger_bands(closes_long, 20).upper,
            ),
            (
                "stoch",
                ind.stochastic_rsi(closes_short).k,
                ind.stochastic_rsi(closes_long).k,
            ),
        ]:
            for i in range(len(short)):
                a, b = fn_short[i], fn_long[i]
                self.assertEqual(a is None, b is None, f"{name}@{i}")
                if a is not None and b is not None:
                    self.assertAlmostEqual(a, b, places=9, msg=f"{name}@{i}")


if __name__ == "__main__":
    unittest.main()
