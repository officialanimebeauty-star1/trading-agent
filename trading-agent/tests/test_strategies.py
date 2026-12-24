from __future__ import annotations

import dataclasses
import json
import unittest
from datetime import timedelta

from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Timeframe
from olamyad_agent.market.filters import NewsEvent, OpenExposure, Quote
from olamyad_agent.market.structure import Regime, TrendDirection, Zone
from olamyad_agent.risk.models import Direction
from olamyad_agent.strategies import (
    BreakoutParams,
    BreakoutVolumeStrategy,
    FilterContext,
    MarketSeries,
    RangeFadeParams,
    RangeFadeStrategy,
    Strategy,
    TrendPullbackParams,
    TrendPullbackStrategy,
    get_strategy,
)
from olamyad_agent.strategies.base import StrategyParams
from tests.backtest_helpers import T0, make_candles, make_snapshot, make_structure
from tests.support import FIXTURES


def _decision_time(index: int):
    return T0 + timedelta(hours=index + 1)


# ---------------------------------------------------------------------------
# Trend pullback
# ---------------------------------------------------------------------------


def _pullback_long_setup():
    """Candles + features + structure where every long rule holds at index 5."""
    candles = make_candles(
        [
            (100.0, 102.0, 99.0, 101.0),
            (101.0, 103.0, 101.0, 102.0),
            (102.0, 103.0, 102.0, 102.5),
            (102.5, 104.0, 102.5, 103.5),
            (103.5, 104.5, 103.5, 104.0),
            (103.0, 105.5, 103.8, 105.0),  # bullish reclaim close above EMA21
        ]
    )
    features = {
        "close": 105.0,
        "open": 103.0,
        "ema_21": 104.0,
        "ema_50": 100.0,
        "ema_200": 95.0,
        "rsi_14": 55.0,
        "rsi_14@1": 52.0,
        "atr_14": 2.0,
    }
    structure = make_structure(5, trend=TrendDirection.UP, regime=Regime.TRENDING_UP)
    snapshot = make_snapshot(5, _decision_time(5), features, structure)
    return candles, snapshot


class TestTrendPullback(unittest.TestCase):
    def test_long_setup_produces_valid_candidate(self) -> None:
        candles, snapshot = _pullback_long_setup()
        strategy = TrendPullbackStrategy()
        decision = strategy.evaluate(candles, snapshot)
        self.assertTrue(decision.setup_found)
        cand = decision.candidate
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.strategy_id, "trend_pullback")
        self.assertEqual(cand.strategy_version, TrendPullbackStrategy.version)
        self.assertEqual(cand.symbol, "BTC/USDT")
        self.assertEqual(cand.timeframe, Timeframe.H1)
        self.assertEqual(cand.direction, Direction.LONG)
        self.assertEqual(cand.side, "buy")
        self.assertEqual(cand.decision_time, _decision_time(5))
        self.assertEqual(cand.bar_index, 5)
        # stop = lowest low of last 5 bars (indices 1..5 : 101.0) - 0.5 * ATR(2)
        self.assertAlmostEqual(cand.stop_loss, 100.0)
        self.assertAlmostEqual(cand.reference_price, 105.0)
        risk = 5.0
        self.assertAlmostEqual(cand.take_profit_1, 105.0 + 1.8 * risk)
        self.assertAlmostEqual(cand.take_profit_2, 105.0 + 3.0 * risk)
        self.assertAlmostEqual(cand.take_profit_3, 105.0 + 4.5 * risk)
        self.assertAlmostEqual(cand.rr, 1.8)
        self.assertAlmostEqual(cand.rr_tp2, 3.0)
        self.assertAlmostEqual(cand.rr_tp3, 4.5)
        self.assertAlmostEqual(cand.entry_low, 104.5)
        self.assertAlmostEqual(cand.entry_high, 105.5)
        self.assertEqual(cand.invalidation_price, cand.stop_loss)
        self.assertIn("100", cand.invalidation)
        self.assertEqual(cand.expires_at, _decision_time(5) + timedelta(hours=1))
        self.assertEqual(cand.rationale["strategy_id"], "trend_pullback")
        self.assertEqual(cand.rationale["conditions"]["ema_stack_up"], True)
        self.assertEqual(cand.rationale["conditions"]["pullback_touched_fast_ema"], True)
        self.assertEqual(cand.rationale["values"]["rsi"], 55.0)
        self.assertEqual(cand.params["ema_fast"], 21)
        self.assertEqual(cand.to_dict()["direction"], "long")

    def test_each_broken_long_condition_blocks_setup(self) -> None:
        candles, snapshot = _pullback_long_setup()
        f = dict(snapshot.features)
        structure = snapshot.structure

        def snapshot_with(**feature_overrides):
            return make_snapshot(5, _decision_time(5), {**f, **feature_overrides}, structure)

        cases = {
            "structure_not_up": dataclasses.replace(
                snapshot,
                structure=make_structure(5, trend=TrendDirection.RANGING, regime=Regime.RANGING),
            ),
            "rsi_out_of_long_band": snapshot_with(rsi_14=72.0),
            "rsi_not_rising": snapshot_with(**{"rsi_14@1": 60.0}),
            "extended_above_fast_ema": snapshot_with(atr_14=0.3),
            "warmup": make_snapshot(
                5, _decision_time(5), {k: v for k, v in f.items() if k != "ema_200"}, structure
            ),
            "no_pullback_to_fast_ema": snapshot_with(ema_21=102.0),
        }
        strategy = TrendPullbackStrategy()
        for expected_reason, new_snapshot in cases.items():
            decision = strategy.evaluate(candles, new_snapshot)
            self.assertIsNone(decision.candidate, expected_reason)
            self.assertIn(expected_reason, decision.reasons, expected_reason)

    def test_bearish_candle_does_not_trigger_long(self) -> None:
        candles, snapshot = _pullback_long_setup()
        bearish = make_candles(
            [(c.open, c.high, c.low, c.close) for c in candles[:-1]]
            + [(106.0, 106.2, 103.8, 105.0)]  # close < open
        )
        decision = TrendPullbackStrategy().evaluate(bearish, snapshot)
        self.assertIsNone(decision.candidate)
        self.assertIn("no_bullish_reclaim", decision.reasons)

    def test_short_setup_mirrors_long(self) -> None:
        candles = make_candles(
            [
                (100.0, 101.0, 98.0, 99.0),
                (99.0, 99.0, 97.0, 98.0),
                (98.0, 98.0, 97.0, 97.5),
                (97.5, 97.5, 96.0, 96.5),
                (96.5, 96.5, 95.5, 96.0),
                (97.0, 96.5, 94.5, 95.0),  # bearish close below EMA21
            ]
        )
        features = {
            "close": 95.0,
            "open": 97.0,
            "ema_21": 96.0,
            "ema_50": 100.0,
            "ema_200": 105.0,
            "rsi_14": 50.0,
            "rsi_14@1": 52.0,
            "atr_14": 2.0,
        }
        structure = make_structure(5, trend=TrendDirection.DOWN, regime=Regime.TRENDING_DOWN)
        snapshot = make_snapshot(5, _decision_time(5), features, structure)
        decision = TrendPullbackStrategy().evaluate(candles, snapshot)
        cand = decision.candidate
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.direction, Direction.SHORT)
        self.assertEqual(cand.side, "sell")
        # stop = highest high of last 5 bars (99.0) + 0.5 * 2
        self.assertAlmostEqual(cand.stop_loss, 100.0)
        self.assertLess(cand.take_profit_1, cand.reference_price)
        self.assertAlmostEqual(cand.rr, 1.8)

    def test_non_positive_stop_is_rejected(self) -> None:
        candles, snapshot = _pullback_long_setup()
        huge_atr = make_snapshot(
            5, _decision_time(5), {**snapshot.features, "atr_14": 500.0}, snapshot.structure
        )
        decision = TrendPullbackStrategy().evaluate(candles, huge_atr)
        self.assertIsNone(decision.candidate)
        self.assertIn("stop_not_below_entry", decision.reasons)

    def test_params_validation(self) -> None:
        with self.assertRaises(ValueError):
            TrendPullbackParams(ema_fast=50, ema_slow=21)
        with self.assertRaises(ValueError):
            TrendPullbackParams(ema_trend=40)
        with self.assertRaises(ValueError):
            TrendPullbackParams(rsi_long_min=70, rsi_long_max=60)
        with self.assertRaises(ValueError):
            TrendPullbackParams(tp1_rr=3.0, tp2_rr=2.0)
        with self.assertRaises(ValueError):
            TrendPullbackParams(valid_bars=0)
        strategy = TrendPullbackStrategy()
        with self.assertRaises(ValueError):
            strategy.with_params(not_a_param=1)
        with self.assertRaises(TypeError):
            TrendPullbackStrategy(BreakoutParams())
        variant = strategy.with_params(ema_fast=13)
        self.assertEqual(variant.params.ema_fast, 13)
        self.assertEqual(strategy.params.ema_fast, 21)
        self.assertEqual(variant.describe()["strategy_id"], "trend_pullback")
        self.assertEqual(variant.describe()["version"], TrendPullbackStrategy.version)


# ---------------------------------------------------------------------------
# Range fade
# ---------------------------------------------------------------------------


def _fade_long_setup(zone_confirmed: int = 12, idx: int = 20):
    rows = [(101.0, 101.5, 100.5, 101.0)] * (idx + 1)
    rows[idx] = (99.5, 101.3, 99.0, 101.0)  # tapped the zone and closed bullish
    candles = make_candles(rows)
    zone = Zone(kind="demand", low=98.0, high=100.0, created_index=10, confirmed_index=zone_confirmed)
    features = {"close": 101.0, "open": 99.5, "low": 99.0, "atr_14": 2.0, "rsi_14": 35.0}
    structure = make_structure(
        idx, trend=TrendDirection.RANGING, regime=Regime.RANGING, zones=(zone,)
    )
    snapshot = make_snapshot(idx, _decision_time(idx), features, structure)
    return candles, snapshot


class TestRangeFade(unittest.TestCase):
    def test_long_fade_at_demand_zone(self) -> None:
        candles, snapshot = _fade_long_setup()
        decision = RangeFadeStrategy().evaluate(candles, snapshot)
        cand = decision.candidate
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.direction, Direction.LONG)
        self.assertAlmostEqual(cand.stop_loss, 98.0 - 0.5 * 2.0)
        self.assertAlmostEqual(cand.reference_price, 101.0)
        risk = 101.0 - 97.0
        self.assertAlmostEqual(cand.take_profit_1, 101.0 + 1.7 * risk)
        self.assertAlmostEqual(cand.rr, 1.7)
        self.assertEqual(cand.rationale["values"]["zone_low"], 98.0)
        self.assertEqual(cand.rationale["values"]["zone_age_bars"], 8.0)

    def test_broken_zone_is_not_traded(self) -> None:
        candles, snapshot = _fade_long_setup()
        rows = [(101.0, 101.5, 100.5, 101.0)] * 21
        rows[15] = (100.0, 100.2, 97.0, 97.5)  # close below zone.low since confirmation
        rows[20] = (99.5, 101.3, 99.0, 101.0)
        broken = make_candles(rows)
        decision = RangeFadeStrategy().evaluate(broken, snapshot)
        self.assertIsNone(decision.candidate)

    def test_regime_must_be_ranging(self) -> None:
        candles, snapshot = _fade_long_setup()
        trending = dataclasses.replace(
            snapshot,
            structure=dataclasses.replace(snapshot.structure, regime=Regime.TRENDING_UP),
        )
        decision = RangeFadeStrategy().evaluate(candles, trending)
        self.assertIsNone(decision.candidate)
        self.assertIn("regime_not_ranging", decision.reasons)

    def test_requires_reversal_candle_and_rsi(self) -> None:
        candles, snapshot = _fade_long_setup()
        bearish_rows = [(101.0, 101.5, 100.5, 101.0)] * 21
        bearish_rows[20] = (101.5, 101.6, 99.0, 101.0)  # close < open
        bearish = make_candles(bearish_rows)
        decision = RangeFadeStrategy().evaluate(bearish, snapshot)
        self.assertIsNone(decision.candidate)
        self.assertIn("no_reversal_candle", decision.reasons)

        relaxed = RangeFadeStrategy().with_params(require_reversal_candle=False)
        self.assertIsNotNone(relaxed.evaluate(bearish, snapshot).candidate)

        hot = dataclasses.replace(
            snapshot, features={**snapshot.features, "rsi_14": 55.0}
        )
        decision = RangeFadeStrategy().evaluate(candles, hot)
        self.assertIsNone(decision.candidate)
        self.assertIn("rsi_filter", decision.reasons)

    def test_zone_must_be_old_enough_and_not_too_old(self) -> None:
        candles, snapshot = _fade_long_setup(zone_confirmed=19)  # age 1 < min 3
        self.assertIsNone(RangeFadeStrategy().evaluate(candles, snapshot).candidate)
        candles, snapshot = _fade_long_setup(zone_confirmed=12)
        max_age = RangeFadeStrategy().with_params(max_zone_age_bars=5)
        self.assertIsNone(max_age.evaluate(candles, snapshot).candidate)

    def test_short_fade_at_supply_zone(self) -> None:
        rows = [(99.0, 99.5, 98.5, 99.0)] * 21
        rows[20] = (100.2, 101.0, 98.8, 99.0)  # tapped supply and closed bearish
        candles = make_candles(rows)
        zone = Zone(kind="supply", low=100.0, high=102.0, created_index=10, confirmed_index=12)
        features = {"close": 99.0, "open": 100.2, "high": 101.0, "atr_14": 2.0, "rsi_14": 65.0}
        structure = make_structure(
            20, trend=TrendDirection.RANGING, regime=Regime.RANGING, zones=(zone,)
        )
        snapshot = make_snapshot(20, _decision_time(20), features, structure)
        decision = RangeFadeStrategy().evaluate(candles, snapshot)
        cand = decision.candidate
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.direction, Direction.SHORT)
        self.assertAlmostEqual(cand.stop_loss, 102.0 + 0.5 * 2.0)
        # high 101.0 >= zone.low - touch_atr*atr (100 - 0.2), close 99.0 < zone.high
        risk = 103.0 - 99.0
        self.assertAlmostEqual(cand.take_profit_1, 99.0 - 1.7 * risk)

    def test_params_validation(self) -> None:
        with self.assertRaises(ValueError):
            RangeFadeParams(rsi_long_max=150.0)
        with self.assertRaises(ValueError):
            RangeFadeParams(rsi_short_min=-1.0)
        with self.assertRaises(ValueError):
            RangeFadeParams(touch_atr=-0.1)
        with self.assertRaises(ValueError):
            RangeFadeParams(min_zone_age_bars=5, max_zone_age_bars=2)
        with self.assertRaises(ValueError):
            RangeFadeParams(tp1_rr=0)

    def test_nearest_zone_is_chosen(self) -> None:
        candles, snapshot = _fade_long_setup()
        far = Zone(kind="demand", low=90.0, high=92.0, created_index=5, confirmed_index=12)
        near = Zone(kind="demand", low=98.0, high=100.0, created_index=10, confirmed_index=12)
        structure = dataclasses.replace(snapshot.structure, zones=(far, near, far))
        decision = RangeFadeStrategy().evaluate(
            candles, dataclasses.replace(snapshot, structure=structure)
        )
        self.assertIsNotNone(decision.candidate)
        self.assertEqual(decision.candidate.rationale["values"]["zone_high"], 100.0)


# ---------------------------------------------------------------------------
# Breakout with volume
# ---------------------------------------------------------------------------


def _breakout_candles_long(idx: int = 20, close: float = 102.5, high: float = 103.0,
                           low: float = 98.8, open_: float = 99.0, volume: float = 200.0):
    rows = [(98.0, 100.0, 95.0, 98.0, 100.0)] * idx
    rows.append((open_, high, low, close, volume))
    return make_candles(rows)


class TestBreakoutVolume(unittest.TestCase):
    def test_long_breakout_with_volume(self) -> None:
        candles = _breakout_candles_long()
        features = {"atr_14": 1.0, "volume_sma_20": 100.0}
        snapshot = make_snapshot(
            20, _decision_time(20), features, make_structure(20, trend=TrendDirection.RANGING,
                                                             regime=Regime.RANGING)
        )
        decision = BreakoutVolumeStrategy().evaluate(candles, snapshot)
        cand = decision.candidate
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.direction, Direction.LONG)
        self.assertEqual(cand.strategy_id, "breakout_volume")
        self.assertAlmostEqual(cand.stop_loss, 102.5 - 1.5 * 1.0)
        self.assertAlmostEqual(cand.take_profit_1, 102.5 + 2.0 * 1.5)
        self.assertAlmostEqual(cand.take_profit_2, 102.5 + 3.0 * 1.5)
        self.assertAlmostEqual(cand.take_profit_3, 102.5 + 5.0 * 1.5)
        self.assertAlmostEqual(cand.rr, 2.0)
        self.assertAlmostEqual(cand.entry_low, 102.5 - 0.3)
        self.assertAlmostEqual(cand.entry_high, 102.5 + 0.3)
        self.assertEqual(cand.rationale["values"]["prior_high"], 100.0)
        self.assertAlmostEqual(cand.rationale["values"]["volume_ratio"], 2.0)
        self.assertEqual(cand.rationale["conditions"]["volume_confirmed"], True)

    def test_volume_breakout_close_and_atr_filters(self) -> None:
        features = {"atr_14": 1.0, "volume_sma_20": 100.0}
        structure = make_structure(20, trend=TrendDirection.RANGING, regime=Regime.RANGING)
        # low volume
        candles = _breakout_candles_long(volume=120.0)
        snap = make_snapshot(20, _decision_time(20), features, structure)
        decision = BreakoutVolumeStrategy().evaluate(candles, snap)
        self.assertIsNone(decision.candidate)
        self.assertIn("volume_below_threshold", decision.reasons)
        # close not above channel
        candles = _breakout_candles_long(close=100.0, high=100.5, open_=99.0, low=99.0)
        decision = BreakoutVolumeStrategy().evaluate(candles, snap)
        self.assertIsNone(decision.candidate)
        self.assertIn("no_channel_break", decision.reasons)
        # weak close in bar: (102.5-98.8)/(108-98.8)=0.40 < 0.5
        candles = _breakout_candles_long(high=108.0)
        decision = BreakoutVolumeStrategy().evaluate(candles, snap)
        self.assertIsNone(decision.candidate)
        self.assertIn("close_not_in_top_of_bar", decision.reasons)
        # ATR floor
        strict_atr = BreakoutVolumeStrategy().with_params(min_atr_pct=0.05)
        candles = _breakout_candles_long()
        decision = strict_atr.evaluate(candles, snap)
        self.assertIsNone(decision.candidate)
        self.assertIn("atr_below_floor", decision.reasons)

    def test_short_breakdown(self) -> None:
        rows = [(98.0, 100.0, 95.0, 98.0, 100.0)] * 20
        # make prior_low 95: rows already have low 95
        rows.append((94.0, 94.0, 91.8, 92.5, 300.0))
        candles = make_candles(rows)
        features = {"atr_14": 1.0, "volume_sma_20": 100.0}
        snapshot = make_snapshot(
            20, _decision_time(20), features, make_structure(20, trend=TrendDirection.DOWN,
                                                             regime=Regime.TRENDING_DOWN)
        )
        decision = BreakoutVolumeStrategy().evaluate(candles, snapshot)
        cand = decision.candidate
        self.assertIsNotNone(cand)
        assert cand is not None
        self.assertEqual(cand.direction, Direction.SHORT)
        self.assertAlmostEqual(cand.stop_loss, 92.5 + 1.5)
        self.assertAlmostEqual(cand.take_profit_1, 92.5 - 2.0 * 1.5)
        self.assertEqual(cand.rationale["values"]["prior_low"], 95.0)

    def test_warmup_and_params(self) -> None:
        candles = _breakout_candles_long(idx=5)
        features = {"atr_14": 1.0, "volume_sma_20": 100.0}
        snapshot = make_snapshot(
            5, _decision_time(5), features,
            make_structure(5, trend=TrendDirection.RANGING, regime=Regime.RANGING),
        )
        decision = BreakoutVolumeStrategy().evaluate(candles, snapshot)
        self.assertIsNone(decision.candidate)
        self.assertIn("warmup", decision.reasons)
        with self.assertRaises(ValueError):
            BreakoutParams(breakout_lookback=1)
        with self.assertRaises(ValueError):
            BreakoutParams(min_close_location=1.5)
        with self.assertRaises(ValueError):
            BreakoutParams(stop_atr_mult=0)


# ---------------------------------------------------------------------------
# Hard filters, protocol, registry, fixture integration, no lookahead
# ---------------------------------------------------------------------------


class TestHardFilterIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.candles, self.snapshot = _pullback_long_setup()
        self.strategy = TrendPullbackStrategy()

    def test_no_filter_inputs_allows_signal(self) -> None:
        decision = self.strategy.evaluate(self.candles, self.snapshot, FilterContext())
        self.assertTrue(decision.has_signal)
        self.assertTrue(decision.filter_result.allowed)

    def test_news_event_blocks_setup(self) -> None:
        filters = FilterContext(
            events=(NewsEvent(ts=self.snapshot.decision_time, impact="high", title="CPI"),)
        )
        decision = self.strategy.evaluate(self.candles, self.snapshot, filters)
        self.assertTrue(decision.setup_found)
        self.assertIsNone(decision.candidate)
        self.assertTrue(decision.blocked_by_filter)
        self.assertIn("filter:news_blackout", decision.reasons)
        self.assertTrue(any("CPI" in reason for reason in decision.reasons))

    def test_opposing_open_position_blocks_setup(self) -> None:
        filters = FilterContext(open_positions=(OpenExposure(symbol="BTC/USDT", side="sell"),))
        decision = self.strategy.evaluate(self.candles, self.snapshot, filters)
        self.assertIsNone(decision.candidate)
        self.assertIn("filter:conflicting_position", decision.reasons)

    def test_stale_quote_blocks_setup(self) -> None:
        stale = Quote(
            venue="binance",
            symbol="BTC/USDT",
            bid=104.9,
            ask=105.1,
            ts=self.snapshot.decision_time - timedelta(seconds=10),
        )
        decision = self.strategy.evaluate(
            self.candles, self.snapshot, FilterContext(quotes=(stale,))
        )
        self.assertIsNone(decision.candidate)
        self.assertIn("filter:stale_quote", decision.reasons)

    def test_non_directional_strategy_kind_is_rejected_by_layer(self) -> None:
        from olamyad_agent.market.filters import FilterReason, OrderIntent, arbitrage_strategy_filter

        result = arbitrage_strategy_filter(
            OrderIntent(symbol="BTC/USDT", side="buy", ts=self.snapshot.decision_time,
                        strategy_kind="latency_arbitrage")
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.ARBITRAGE_LOGIC,))


class TestStrategyProtocolAndRegistry(unittest.TestCase):
    def test_strategies_satisfy_protocol(self) -> None:
        for strategy in (TrendPullbackStrategy(), RangeFadeStrategy(), BreakoutVolumeStrategy()):
            self.assertIsInstance(strategy, Strategy)
            self.assertTrue(strategy.strategy_id)
            self.assertTrue(strategy.version)
            self.assertIsInstance(strategy.params, StrategyParams)

    def test_registry_lookup(self) -> None:
        self.assertIsInstance(get_strategy("trend_pullback"), TrendPullbackStrategy)
        self.assertIsInstance(get_strategy("range_fade"), RangeFadeStrategy)
        self.assertIsInstance(get_strategy("breakout_volume"), BreakoutVolumeStrategy)
        custom = get_strategy("breakout_volume", breakout_lookback=10)
        self.assertEqual(custom.params.breakout_lookback, 10)  # type: ignore[attr-defined]
        with self.assertRaises(KeyError):
            get_strategy("nope")

    def test_strategy_decision_to_dict_is_json_serializable(self) -> None:
        candles, snapshot = _pullback_long_setup()
        decision = TrendPullbackStrategy().evaluate(candles, snapshot)
        payload = decision.to_dict()
        json.dumps(payload)
        self.assertEqual(payload["candidate"]["strategy_id"], "trend_pullback")


class TestStrategiesOnFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
        cls.candles = normalize_rows(data["rows"])
        cls.series = MarketSeries(cls.candles, "ETH/USDT", "1h")

    def _all_decisions(self, strategy, n=None):
        limit = len(self.candles) if n is None else n
        return [
            strategy.evaluate(self.candles, self.series.snapshot(i)) for i in range(limit)
        ]

    def test_candidate_invariants_hold_for_every_signal(self) -> None:
        for strategy in (TrendPullbackStrategy(), RangeFadeStrategy(), BreakoutVolumeStrategy()):
            decisions = self._all_decisions(strategy)
            signals = [d.candidate for d in decisions if d.candidate is not None]
            for cand in signals:
                self.assertEqual(cand.strategy_id, strategy.strategy_id)
                self.assertEqual(cand.timeframe, Timeframe.H1)
                self.assertLess(cand.rr, cand.rr_tp2)
                self.assertLess(cand.rr_tp2, cand.rr_tp3)
                if cand.direction is Direction.LONG:
                    self.assertLess(cand.stop_loss, cand.reference_price)
                    self.assertLess(cand.reference_price, cand.take_profit_1)
                else:
                    self.assertGreater(cand.stop_loss, cand.reference_price)
                    self.assertGreater(cand.reference_price, cand.take_profit_1)
                self.assertTrue(cand.decision_time.tzinfo is not None)
                self.assertGreater(cand.expires_at, cand.decision_time)

    def test_fixture_breakout_produces_signals_and_no_warmup_signals(self) -> None:
        decisions = self._all_decisions(BreakoutVolumeStrategy())
        signals = [(d.index, d.candidate) for d in decisions if d.candidate is not None]
        self.assertGreaterEqual(len(signals), 3)
        for index, cand in signals:
            self.assertGreaterEqual(index, 20)
            self.assertEqual(cand.bar_index, index)
        # nothing before warm-up completes
        for d in decisions[:15]:
            self.assertIsNone(d.candidate)

    def test_decisions_do_not_change_when_future_bars_are_appended(self) -> None:
        strategies = [TrendPullbackStrategy(), RangeFadeStrategy(), BreakoutVolumeStrategy()]
        cut = 120
        short_series = MarketSeries(self.candles[:cut], "ETH/USDT", "1h")
        for strategy in strategies:
            full = [
                strategy.evaluate(self.candles, self.series.snapshot(i)).to_dict()
                for i in range(cut)
            ]
            truncated = [
                strategy.evaluate(self.candles[:cut], short_series.snapshot(i)).to_dict()
                for i in range(cut)
            ]
            self.assertEqual(full, truncated, strategy.strategy_id)

    def test_signal_at_known_breakout_bar_is_identical_in_truncated_history(self) -> None:
        strategy = BreakoutVolumeStrategy()
        full_decision = strategy.evaluate(self.candles, self.series.snapshot(24))
        short_series = MarketSeries(self.candles[:25], "ETH/USDT", "1h")
        short_decision = strategy.evaluate(self.candles[:25], short_series.snapshot(24))
        self.assertIsNotNone(full_decision.candidate)
        self.assertEqual(full_decision.to_dict(), short_decision.to_dict())

    def test_evaluate_requires_structure(self) -> None:
        candles, snapshot = _pullback_long_setup()
        broken = dataclasses.replace(snapshot, structure=None)
        with self.assertRaises(ValueError):
            TrendPullbackStrategy().evaluate(candles, broken)


if __name__ == "__main__":
    unittest.main()
