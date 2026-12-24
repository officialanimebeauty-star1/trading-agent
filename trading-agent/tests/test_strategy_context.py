from __future__ import annotations

import json
import unittest

from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Timeframe
from olamyad_agent.market.features import build_feature_vector
from olamyad_agent.market.structure import (
    assess_trend,
    classify_regime,
    find_zones,
)
from olamyad_agent.strategies import MarketSeries
from tests.support import FIXTURES


def _fixture_candles():
    data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
    return normalize_rows(data["rows"])


class TestMarketSeriesCausality(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.candles = _fixture_candles()
        cls.series = MarketSeries(cls.candles, "ETH/USDT", "1h")

    def test_structure_matches_per_prefix_functions(self) -> None:
        for idx in (40, 100, 150, 200, 230, 259):
            prefix = self.candles[: idx + 1]
            st = self.series.structure_at(idx)
            self.assertEqual(st.trend, assess_trend(prefix).direction, idx)
            self.assertEqual(st.regime, classify_regime(prefix).regime, idx)
            self.assertEqual(list(st.zones), find_zones(prefix), idx)
            self.assertEqual(st.index, idx)

    def test_structure_matches_every_index(self) -> None:
        from olamyad_agent.market.structure import confirmed_swings, find_swings

        for idx in range(len(self.candles)):
            prefix = self.candles[: idx + 1]
            st = self.series.structure_at(idx)
            self.assertEqual(st.trend, assess_trend(prefix).direction, idx)
            self.assertEqual(st.regime, classify_regime(prefix).regime, idx)
            self.assertEqual(
                list(st.swings), confirmed_swings(find_swings(prefix), idx), idx
            )
            self.assertEqual(list(st.zones), find_zones(prefix), idx)

    def test_features_match_phase2_feature_vector(self) -> None:
        for idx in (60, 150, 259):
            prefix = self.candles[: idx + 1]
            ref = build_feature_vector(prefix)
            st = self.series.structure_at(idx)
            checks = {
                "close": ref["close"],
                "ema_21": ref["ema_21"],
                "ema_50": ref["ema_50"],
                "rsi_14": ref["rsi_14"],
                "atr_14": ref["atr_14"],
                "volume_sma_20": ref["volume_sma_20"],
                "bb_upper_20": ref["bb_upper"],
                "bb_lower_20": ref["bb_lower"],
                "bb_percent_b_20": ref["bb_percent_b"],
                "volume_ratio_20": ref["volume_ratio"],
                "regime": ref["regime"],
                "trend_direction": ref["trend_direction"],
                "atr_percentile": ref["atr_percentile"],
            }
            for key, expected in checks.items():
                actual = self.series.feature_at(idx, key)
                if isinstance(expected, str) or expected is None:
                    self.assertEqual(actual, expected, (idx, key))
                else:
                    self.assertAlmostEqual(actual, expected, places=5, msg=(idx, key))
            self.assertEqual(st.trend.value, ref["trend_direction"])
            self.assertEqual(st.regime.value, ref["regime"])

    def test_appending_future_bars_does_not_change_past_snapshots(self) -> None:
        full = MarketSeries(self.candles, "ETH/USDT", "1h")
        cut = 180
        short = MarketSeries(self.candles[:cut], "ETH/USDT", "1h")
        keys = [
            "close",
            "ema_21",
            "ema_50",
            "ema_200",
            "rsi_14",
            "rsi_14@1",
            "atr_14",
            "volume_ratio_20",
            "bb_upper_20",
            "trend_direction",
            "regime",
            "atr_percentile",
        ]
        for idx in (100, 150, cut - 1):
            st_full = full.structure_at(idx)
            st_short = short.structure_at(idx)
            self.assertEqual(st_full.trend, st_short.trend)
            self.assertEqual(st_full.regime, st_short.regime)
            self.assertEqual(st_full.zones, st_short.zones)
            self.assertEqual(st_full.last_swing_high, st_short.last_swing_high)
            self.assertEqual(st_full.last_swing_low, st_short.last_swing_low)
            snap_full = full.snapshot(idx)
            snap_short = short.snapshot(idx)
            self.assertEqual(snap_full.decision_time, snap_short.decision_time)
            for key in keys:
                self.assertEqual(full.feature_at(idx, key), short.feature_at(idx, key), (idx, key))
                self.assertEqual(snap_full.features[key], snap_short.features[key], (idx, key))

    def test_snapshot_decision_time_is_bar_close(self) -> None:
        snap = self.series.snapshot(10)
        bar = self.candles[10]
        self.assertEqual(snap.decision_time.tzinfo is not None, True)
        self.assertEqual(
            (snap.decision_time - bar.ts).total_seconds(), Timeframe.H1.seconds
        )
        self.assertEqual(snap.symbol, "ETH/USDT")
        self.assertEqual(snap.timeframe, Timeframe.H1)

    def test_lag_suffix_and_warmup_none(self) -> None:
        self.assertIsNone(self.series.feature_at(0, "rsi_14@1"))
        self.assertIsNone(self.series.feature_at(5, "ema_50"))
        self.assertIsNone(self.series.feature_at(0, "rsi_14"))
        value_now = self.series.feature_at(200, "rsi_14")
        value_prev = self.series.feature_at(200, "rsi_14@1")
        self.assertEqual(value_prev, self.series.feature_at(199, "rsi_14"))
        self.assertNotEqual(value_now, value_prev)
        with self.assertRaises(ValueError):
            self.series.feature_at(200, "rsi_14@-1")

    def test_unknown_feature_key_and_bad_index_raise(self) -> None:
        with self.assertRaises(KeyError):
            self.series.feature_at(100, "not_a_feature")
        with self.assertRaises(ValueError):
            self.series.feature_at(999, "close")
        with self.assertRaises(ValueError):
            self.series.snapshot(-1)

    def test_volume_ratio_none_during_warmup(self) -> None:
        self.assertIsNone(self.series.feature_at(3, "volume_ratio_20"))
        self.assertIsNotNone(self.series.feature_at(100, "volume_ratio_20"))


if __name__ == "__main__":
    unittest.main()
