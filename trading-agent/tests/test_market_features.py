from __future__ import annotations

import json
import math
import unittest
from datetime import datetime, timedelta, timezone

from dataclasses import replace

from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Candle, Timeframe
from olamyad_agent.market.features import (
    FEATURE_SET_VERSION,
    FeatureConfig,
    build_feature_history,
    build_feature_snapshot,
    build_feature_vector,
    load_feature_snapshot,
    load_feature_snapshots,
    reproduce_feature_values,
    store_feature_snapshot,
    store_feature_snapshots,
    verify_snapshot,
)
from olamyad_agent.market.indicators import atr, ema, macd, rsi, sma
from tests.support import FIXTURES, make_session, make_sqlite_engine

VENUE = "binance"
SYMBOL = "ETH/USDT"


def _candles() -> list[Candle]:
    data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
    return normalize_rows(data["rows"])


def _short_candles(n: int) -> list[Candle]:
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    out = []
    for i in range(n):
        price = 100.0 + (i % 5)
        out.append(
            Candle(
                ts=start + timedelta(hours=i),
                open=price,
                high=price + 2,
                low=price - 1,
                close=price + 1,
                volume=10.0 + i,
            )
        )
    return out


class TestFeatureVector(unittest.TestCase):
    def setUp(self) -> None:
        self.candles = _candles()

    def test_vector_is_json_serializable_and_finite(self) -> None:
        vector = build_feature_vector(self.candles)
        encoded = json.dumps(vector)
        self.assertEqual(json.loads(encoded), vector)
        for key, value in vector.items():
            if isinstance(value, float):
                self.assertTrue(math.isfinite(value), key)

    def test_required_feature_groups_present(self) -> None:
        vector = build_feature_vector(self.candles)
        for key in [
            "close", "return_1", "rsi_14", "macd", "macd_signal", "macd_hist",
            "ema_9", "ema_21", "ema_50", "ema_200", "sma_20", "sma_50", "sma_200",
            "atr_14", "atr_pct", "bb_middle", "bb_upper", "bb_lower", "bb_width",
            "bb_percent_b", "stoch_rsi_k", "stoch_rsi_d", "volume_sma_20",
            "volume_ratio", "trend_direction", "higher_highs", "higher_lows",
            "nearest_support", "nearest_resistance", "demand_zone_count",
            "supply_zone_count", "regime", "atr_percentile",
            "pattern_bullish_engulfing", "pattern_pin_bar_bullish",
        ]:
            self.assertIn(key, vector)

    def test_vector_matches_indicator_library(self) -> None:
        vector = build_feature_vector(self.candles)
        closes = [c.close for c in self.candles]
        self.assertEqual(vector["rsi_14"], round(rsi(closes, 14)[-1], 6))
        self.assertEqual(vector["ema_21"], round(ema(closes, 21)[-1], 6))
        self.assertEqual(vector["sma_20"], round(sma(closes, 20)[-1], 6))
        self.assertEqual(vector["atr_14"], round(atr(self.candles, 14)[-1], 6))
        macd_result = macd(closes)
        self.assertEqual(vector["macd_hist"], round(macd_result.histogram[-1], 6))

    def test_short_history_leaves_long_warmups_none(self) -> None:
        vector = build_feature_vector(_short_candles(30))
        self.assertIsNone(vector["ema_200"])
        self.assertIsNone(vector["sma_200"])
        self.assertIsNone(vector["macd_signal"])
        self.assertIsNone(vector["macd_hist"])
        self.assertIsNotNone(vector["rsi_14"])
        self.assertIsNotNone(vector["atr_14"])
        self.assertIsNotNone(vector["ema_21"])

    def test_pattern_flags_on_last_bar(self) -> None:
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        rows = [
            (10.0, 10.0, 8.5, 9.0),
            (8.8, 10.5, 8.5, 10.2),
        ]
        candles = [
            Candle(start + timedelta(hours=i), o, h, l, c, 1.0)
            for i, (o, h, l, c) in enumerate(rows)
        ]
        vector = build_feature_vector(candles)
        self.assertEqual(vector["pattern_bullish_engulfing"], 1)
        self.assertEqual(vector["pattern_bearish_engulfing"], 0)
        self.assertIn("bullish_engulfing:bullish", vector["candle_patterns"])
        self.assertGreaterEqual(vector["pattern_count"], 1)

    def test_high_volatility_regime_in_features(self) -> None:
        candles = _short_candles(30)
        start = candles[-1].ts + timedelta(hours=1)
        wild = [
            Candle(start + timedelta(hours=i), 100.0, 130.0 + i * 5, 70.0 - i * 5, 100.0, 1.0)
            for i in range(5)
        ]
        vector = build_feature_vector(candles + wild, config=FeatureConfig(regime_lookback=20))
        self.assertEqual(vector["regime"], "high_volatility")
        self.assertGreaterEqual(vector["atr_percentile"], 80.0)

    def test_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            build_feature_vector([])
        with self.assertRaises(ValueError):
            build_feature_vector(self.candles, index=999)
        with self.assertRaises(ValueError):
            build_feature_vector(self.candles, index=-1)

    def test_config_roundtrip(self) -> None:
        config = FeatureConfig(ema_periods=(5, 10), sma_periods=(7,), rsi_period=9)
        restored = FeatureConfig.from_dict(config.to_dict())
        self.assertEqual(restored, config)
        self.assertEqual(config.to_dict()["ema_periods"], [5, 10])


class TestNoLookahead(unittest.TestCase):
    def test_future_bars_do_not_change_past_feature_vectors(self) -> None:
        candles = _candles()
        snapshots = [build_feature_snapshot(VENUE, SYMBOL, Timeframe.H1, candles, index=i)
                     for i in (50, 120, 200, 259)]
        for snap in snapshots:
            idx = len(snap.inputs["bars"]) - 1
            prefix_snap = build_feature_snapshot(
                VENUE, SYMBOL, Timeframe.H1, candles[: idx + 1]
            )
            self.assertEqual(snap.values, prefix_snap.values)
            self.assertEqual(snap.ts, prefix_snap.ts)

    def test_hash_of_vector_stable_when_appending_candles(self) -> None:
        candles = _candles()
        base = build_feature_vector(candles[:150])
        extended = build_feature_vector(candles[:200], index=149)
        self.assertEqual(base, extended)


class TestSnapshotsAndStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)
        self.candles = _candles()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_snapshot_metadata_and_version(self) -> None:
        snap = build_feature_snapshot(VENUE, SYMBOL, Timeframe.H1, self.candles, index=150)
        self.assertEqual(snap.venue, VENUE)
        self.assertEqual(snap.symbol, SYMBOL)
        self.assertEqual(snap.timeframe, Timeframe.H1)
        self.assertEqual(snap.feature_set_version, FEATURE_SET_VERSION)
        self.assertEqual(snap.ts, self.candles[150].ts)
        self.assertEqual(snap.inputs["bar_ts"], snap.ts.isoformat())
        self.assertEqual(len(snap.inputs["bars"]), 151)
        self.assertEqual(snap.inputs["config"], FeatureConfig().to_dict())
        self.assertTrue(verify_snapshot(snap))

    def test_store_and_load_snapshot_roundtrip(self) -> None:
        snap = build_feature_snapshot(VENUE, SYMBOL, Timeframe.H1, self.candles, index=150)
        self.assertEqual(store_feature_snapshot(self.session, snap), 1)
        self.session.commit()
        loaded = load_feature_snapshot(
            self.session, VENUE, SYMBOL, Timeframe.H1, snap.ts, FEATURE_SET_VERSION
        )
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.values, snap.values)
        self.assertEqual(loaded.inputs, snap.inputs)
        self.assertEqual(loaded.ts, snap.ts)
        self.assertEqual(loaded.ts.tzinfo, timezone.utc)
        self.assertEqual(loaded.feature_set_version, FEATURE_SET_VERSION)
        self.assertTrue(verify_snapshot(loaded))

    def test_snapshot_reproducible_from_stored_inputs(self) -> None:
        snap = build_feature_snapshot(VENUE, SYMBOL, Timeframe.H1, self.candles, index=180)
        store_feature_snapshot(self.session, snap)
        self.session.commit()
        loaded = load_feature_snapshot(
            self.session, VENUE, SYMBOL, Timeframe.H1, snap.ts
        )
        self.assertIsNotNone(loaded)
        recomputed = reproduce_feature_values(loaded)
        self.assertEqual(recomputed, loaded.values)
        self.assertEqual(recomputed, snap.values)

    def test_store_is_idempotent_and_updates_on_conflict(self) -> None:
        snap = build_feature_snapshot(VENUE, SYMBOL, Timeframe.H1, self.candles, index=100)
        store_feature_snapshot(self.session, snap)
        store_feature_snapshot(self.session, snap)
        self.session.commit()
        rows = load_feature_snapshots(self.session, VENUE, SYMBOL, Timeframe.H1)
        self.assertEqual(len(rows), 1)

        changed_values = dict(snap.values)
        changed_values["close"] = 1234.5
        updated = replace(snap, values=changed_values)
        store_feature_snapshot(self.session, updated)
        self.session.commit()
        rows = load_feature_snapshots(self.session, VENUE, SYMBOL, Timeframe.H1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].values["close"], 1234.5)

    def test_versions_are_isolated(self) -> None:
        snap = build_feature_snapshot(VENUE, SYMBOL, Timeframe.H1, self.candles, index=100)
        other = replace(snap, feature_set_version="v2")
        store_feature_snapshots(self.session, [snap, other])
        self.session.commit()
        self.assertEqual(len(load_feature_snapshots(self.session, VENUE, SYMBOL, Timeframe.H1)), 1)
        self.assertEqual(
            len(load_feature_snapshots(self.session, VENUE, SYMBOL, Timeframe.H1, "v2")), 1
        )

    def test_build_and_store_history(self) -> None:
        candles = self.candles[:12]
        history = build_feature_history(VENUE, SYMBOL, Timeframe.H1, candles)
        self.assertEqual(len(history), 12)
        self.assertEqual([s.ts for s in history], [c.ts for c in candles])
        self.assertTrue(all(verify_snapshot(s) for s in history))
        self.assertEqual(store_feature_snapshots(self.session, history), 12)
        self.session.commit()
        loaded = load_feature_snapshots(self.session, VENUE, SYMBOL, Timeframe.H1)
        self.assertEqual(len(loaded), 12)
        self.assertEqual(loaded[-1].values, history[-1].values)

    def test_load_missing_snapshot_returns_none(self) -> None:
        missing = load_feature_snapshot(
            self.session, VENUE, SYMBOL, Timeframe.H1, self.candles[0].ts
        )
        self.assertIsNone(missing)

    def test_timeframe_string_accepted(self) -> None:
        snap = build_feature_snapshot(VENUE, SYMBOL, "1h", self.candles, index=10)
        self.assertEqual(snap.timeframe, Timeframe.H1)


if __name__ == "__main__":
    unittest.main()
