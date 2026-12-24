from __future__ import annotations

import json
import unittest
from datetime import timedelta

from olamyad_agent.backtest import BacktestConfig, run_backtest
from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.market.filters import NewsEvent, OpenExposure, Quote
from olamyad_agent.risk.models import Direction, RiskLimits
from olamyad_agent.strategies import BreakoutVolumeStrategy, FilterContext
from tests.backtest_helpers import EntrySpec, ScriptedStrategy, T0, make_candles
from tests.support import FIXTURES


def _fixture_candles():
    data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
    return normalize_rows(data["rows"])


def _config() -> BacktestConfig:
    return BacktestConfig(symbol="ETH/USDT", timeframe="1h", limits=RiskLimits())


class TestFilterIntegrationInBacktest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.candles = _fixture_candles()
        cls.strategy = BreakoutVolumeStrategy()
        cls.baseline = run_backtest(cls.candles, cls.strategy, _config())
        cls.first_signal_index = cls.baseline.candidates[0].bar_index
        cls.first_decision_time = cls.candles[cls.first_signal_index].ts + timedelta(hours=1)

    def test_baseline_has_signal_and_trade(self) -> None:
        self.assertEqual(self.first_signal_index, 24)
        self.assertTrue(any(t.entry_index == 25 for t in self.baseline.trades))
        self.assertEqual(self.baseline.filter_blocks, [])

    def test_news_event_blocks_the_setup_and_records_the_filter_block(self) -> None:
        event = NewsEvent(ts=self.first_decision_time, impact="high", title="CPI release")
        filters = FilterContext(events=(event,))
        result = run_backtest(self.candles, self.strategy, _config(), filters=filters)
        self.assertFalse(any(c.bar_index == 24 for c in result.candidates))
        self.assertFalse(any(t.entry_index == 25 for t in result.trades))
        blocks = [b for b in result.filter_blocks if b.index == 24]
        self.assertEqual(len(blocks), 1)
        self.assertIn("filter:news_blackout", blocks[0].reasons)
        self.assertTrue(any("CPI release" in d for d in blocks[0].details))
        self.assertEqual(result.rejections, [])
        payload = result.to_dict()
        json.dumps(payload)
        self.assertEqual(len(payload["filter_blocks"]), len(result.filter_blocks))
        # later setups are still evaluated after the blocked one
        self.assertTrue(any(c.bar_index > 24 for c in result.candidates))

    def test_news_outside_the_window_does_not_block(self) -> None:
        event = NewsEvent(
            ts=self.first_decision_time - timedelta(minutes=16), impact="high", title="old"
        )
        result = run_backtest(
            self.candles, self.strategy, _config(), filters=FilterContext(events=(event,))
        )
        self.assertTrue(any(c.bar_index == 24 for c in result.candidates))
        self.assertEqual(result.filter_blocks, [])

    def test_opposing_exposure_blocks_long_signals_but_not_short(self) -> None:
        baseline_long = [c.bar_index for c in self.baseline.candidates if c.side == "buy"]
        baseline_short = [c.bar_index for c in self.baseline.candidates if c.side == "sell"]
        self.assertTrue(baseline_long)
        self.assertTrue(baseline_short)
        filters = FilterContext(open_positions=(OpenExposure(symbol="ETH/USDT", side="sell"),))
        result = run_backtest(self.candles, self.strategy, _config(), filters=filters)
        self.assertEqual([c.bar_index for c in result.candidates if c.side == "buy"], [])
        self.assertEqual([c.bar_index for c in result.candidates if c.side == "sell"], baseline_short)
        blocked_indices = {b.index for b in result.filter_blocks}
        self.assertTrue(set(baseline_long).issubset(blocked_indices))
        for block in result.filter_blocks:
            self.assertIn("filter:conflicting_position", block.reasons)

    def test_correlated_opposing_exposure_blocks(self) -> None:
        filters = FilterContext(
            open_positions=(OpenExposure(symbol="BTC/USDT", side="sell"),),
            correlations={("ETH/USDT", "BTC/USDT"): 0.9},
        )
        result = run_backtest(self.candles, self.strategy, _config(), filters=filters)
        self.assertEqual([c for c in result.candidates if c.side == "buy"], [])
        self.assertTrue(any(c.side == "sell" for c in result.candidates))
        self.assertTrue(result.filter_blocks)
        for block in result.filter_blocks:
            self.assertIn("filter:correlated_conflict", block.reasons)

    def test_stale_quote_blocks_every_signal(self) -> None:
        stale = Quote(
            venue="binance",
            symbol="ETH/USDT",
            bid=2500.0,
            ask=2500.5,
            ts=self.candles[0].ts,
        )
        result = run_backtest(
            self.candles, self.strategy, _config(), filters=FilterContext(quotes=(stale,))
        )
        self.assertEqual(result.candidates, [])
        self.assertEqual(result.trades, [])
        self.assertTrue(result.filter_blocks)
        for block in result.filter_blocks:
            self.assertIn("filter:stale_quote", block.reasons)

    def test_future_quote_blocks(self) -> None:
        future = Quote(
            venue="binance",
            symbol="ETH/USDT",
            bid=2500.0,
            ask=2500.5,
            ts=self.first_decision_time + timedelta(minutes=5),
        )
        result = run_backtest(
            self.candles[:30], self.strategy, _config(), filters=FilterContext(quotes=(future,))
        )
        self.assertEqual([c for c in result.candidates if c.bar_index == 24], [])
        block = [b for b in result.filter_blocks if b.index == 24][0]
        self.assertIn("filter:future_quote", block.reasons)


class TestScriptedFilterWindow(unittest.TestCase):
    ROWS = [
        (99.5, 100.5, 99.4, 100.0),
        (100.0, 101.0, 99.5, 100.5),
        (100.5, 104.5, 100.2, 104.0),
    ]

    def _run(self, event_ts):
        candles = make_candles(self.ROWS)
        spec = EntrySpec(index=0, direction=Direction.LONG)
        config = BacktestConfig(
            symbol="BTC/USDT",
            timeframe="1h",
            limits=RiskLimits(min_rr=1.0),
        )
        decision_time = T0 + timedelta(hours=1)
        filters = FilterContext(events=(NewsEvent(ts=event_ts, impact="high"),))
        return run_backtest(candles, ScriptedStrategy([spec]), config, filters=filters), decision_time

    def test_window_edges(self) -> None:
        decision_time = make_candles(self.ROWS)[0].ts + timedelta(hours=1)
        blocked_exact, _ = self._run(decision_time)
        self.assertEqual(blocked_exact.candidates, [])
        self.assertEqual(len(blocked_exact.filter_blocks), 1)
        blocked_before, _ = self._run(decision_time + timedelta(minutes=14))
        self.assertEqual(blocked_before.candidates, [])
        allowed, _ = self._run(decision_time - timedelta(minutes=16))
        self.assertEqual(len(allowed.candidates), 1)
        self.assertEqual(len(allowed.trades), 1)
        self.assertEqual(allowed.filter_blocks, [])
        # the window edges are inclusive
        at_edge, _ = self._run(decision_time - timedelta(minutes=15))
        self.assertEqual(at_edge.candidates, [])
        self.assertEqual(len(at_edge.filter_blocks), 1)


if __name__ == "__main__":
    unittest.main()
