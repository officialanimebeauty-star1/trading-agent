from __future__ import annotations

import json
import unittest

from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Candle, Timeframe
from olamyad_agent.market import indicators as ind
from olamyad_agent.market.features import (
    FEATURE_SET_VERSION,
    FeatureConfig,
    build_feature_snapshot,
    verify_snapshot,
)
from olamyad_agent.market.structure import (
    SwingKind,
    assess_trend,
    classify_regime,
    confirmed_swings,
    detect_candlestick_patterns,
    find_support_resistance,
    find_swings,
    find_zones,
)
from tests.support import FIXTURES


def _candles() -> list[Candle]:
    data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
    return normalize_rows(data["rows"])


def _structure_at(candles: list[Candle], idx: int) -> dict:
    window = candles[: idx + 1]
    swings = find_swings(window)
    confirmed = confirmed_swings(swings, len(window) - 1)
    trend = assess_trend(window)
    regime = classify_regime(window)
    levels = find_support_resistance(window)
    zones = find_zones(window)
    patterns = detect_candlestick_patterns(window)
    return {
        "as_of_index": idx,
        "swing_high_count": sum(1 for s in confirmed if s.kind is SwingKind.HIGH),
        "swing_low_count": sum(1 for s in confirmed if s.kind is SwingKind.LOW),
        "recent_swings": [
            {
                "index": s.index,
                "price": round(s.price, 6),
                "kind": s.kind.value,
                "confirmed_index": s.confirmed_index,
            }
            for s in confirmed[-6:]
        ],
        "trend": trend.direction.value,
        "higher_highs": trend.higher_highs,
        "higher_lows": trend.higher_lows,
        "regime": regime.regime.value,
        "atr_percentile": round(regime.atr_percentile, 6)
        if regime.atr_percentile is not None
        else None,
        "levels": [
            {"price": round(lv.price, 6), "touches": lv.touches, "kind": lv.kind}
            for lv in levels[:5]
        ],
        "zones": [
            {
                "kind": z.kind,
                "low": round(z.low, 6),
                "high": round(z.high, 6),
                "created_index": z.created_index,
                "confirmed_index": z.confirmed_index,
            }
            for z in zones
        ],
        "pattern_count": len(patterns),
        "pattern_names": sorted({p.name for p in patterns}),
    }


class TestGoldenFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.candles = _candles()
        cls.golden = json.loads((FIXTURES / "golden_phase2_features.json").read_text())

    def test_golden_config_matches_default(self) -> None:
        self.assertEqual(self.golden["config"], FeatureConfig().to_dict())
        self.assertEqual(self.golden["feature_set_version"], FEATURE_SET_VERSION)

    def test_golden_feature_vectors(self) -> None:
        for expected in self.golden["snapshots"]:
            idx = expected["index"]
            snap = build_feature_snapshot(
                "binance", "ETH/USDT", Timeframe.H1, self.candles, index=idx
            )
            self.assertEqual(snap.ts.isoformat(), expected["ts"], idx)
            self.assertEqual(snap.values, expected["values"], idx)

    def test_golden_snapshots_reproducible(self) -> None:
        for expected in self.golden["snapshots"]:
            snap = build_feature_snapshot(
                "binance", "ETH/USDT", Timeframe.H1, self.candles, index=expected["index"]
            )
            self.assertTrue(verify_snapshot(snap))

    def test_golden_snapshot_prefix_matches_full_history(self) -> None:
        for expected in self.golden["snapshots"]:
            idx = expected["index"]
            prefix_snap = build_feature_snapshot(
                "binance", "ETH/USDT", Timeframe.H1, self.candles[: idx + 1]
            )
            self.assertEqual(prefix_snap.values, expected["values"])


class TestGoldenIndicators(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.candles = _candles()[:80]
        cls.golden = json.loads((FIXTURES / "golden_phase2_indicators.json").read_text())
        closes = [c.close for c in cls.candles]
        macd_result = ind.macd(closes)
        bb = ind.bollinger_bands(closes, 20, 2.0)
        stoch = ind.stochastic_rsi(closes)
        cls.series = {
            "sma_20": ind.sma(closes, 20),
            "ema_9": ind.ema(closes, 9),
            "ema_21": ind.ema(closes, 21),
            "rsi_14": ind.rsi(closes, 14),
            "macd_line": macd_result.macd,
            "macd_signal": macd_result.signal,
            "macd_hist": macd_result.histogram,
            "atr_14": ind.atr(cls.candles, 14),
            "bb_middle": bb.middle,
            "bb_upper": bb.upper,
            "bb_lower": bb.lower,
            "stoch_rsi_k": stoch.k,
            "stoch_rsi_d": stoch.d,
            "volume_sma_20": ind.volume_sma(cls.candles, 20),
        }

    def test_golden_indicator_points(self) -> None:
        for name, points in self.golden["points"].items():
            series = self.series[name]
            for idx_str, expected in points.items():
                actual = series[int(idx_str)]
                if expected is None:
                    self.assertIsNone(actual, f"{name}@{idx_str}")
                else:
                    self.assertIsNotNone(actual, f"{name}@{idx_str}")
                    self.assertAlmostEqual(
                        round(actual, 8), expected, places=8, msg=f"{name}@{idx_str}"
                    )


class TestGoldenStructure(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.candles = _candles()
        cls.golden = json.loads((FIXTURES / "golden_phase2_structure.json").read_text())

    def test_golden_structure_snapshots(self) -> None:
        for expected in self.golden["snapshots"]:
            actual = _structure_at(self.candles, expected["as_of_index"])
            self.assertEqual(actual, expected)


class TestFixtureIntegrity(unittest.TestCase):
    def test_fixture_is_valid_and_contiguous(self) -> None:
        candles = _candles()
        self.assertEqual(len(candles), 260)
        for prev, cur in zip(candles, candles[1:]):
            self.assertEqual((cur.ts - prev.ts).total_seconds(), 3600)
            self.assertGreaterEqual(cur.high, max(cur.open, cur.close))
            self.assertLessEqual(cur.low, min(cur.open, cur.close))


if __name__ == "__main__":
    unittest.main()
