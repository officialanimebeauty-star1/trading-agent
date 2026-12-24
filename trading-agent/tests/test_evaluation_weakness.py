from __future__ import annotations

import unittest

from olamyad_agent.evaluation import analyze_weakness, regime_for_trade
from tests.evaluation_helpers import make_trade


class TestWeaknessAnalysis(unittest.TestCase):
    def test_regime_falls_back_to_unknown(self) -> None:
        trade = make_trade(regime=None)
        self.assertEqual(regime_for_trade(trade), "unknown")
        self.assertEqual(regime_for_trade(make_trade(regime="ranging")), "ranging")

    def test_flags_underperforming_bucket_and_strategy(self) -> None:
        trades = []
        # trend_pullback trending_up: 25 winners -> healthy
        for i in range(25):
            trades.append(
                make_trade(
                    strategy_id="trend_pullback",
                    regime="trending_up",
                    net_pnl=100.0,
                    r_multiple=1.0,
                    entry_index=i,
                )
            )
        # trend_pullback ranging: 25 losers -> flagged
        for i in range(25):
            trades.append(
                make_trade(
                    strategy_id="trend_pullback",
                    regime="ranging",
                    net_pnl=-50.0,
                    r_multiple=-0.5,
                    entry_index=100 + i,
                )
            )
        # range_fade trending_up: only 5 trades -> insufficient data, never flagged
        for i in range(5):
            trades.append(
                make_trade(
                    strategy_id="range_fade",
                    regime="trending_up",
                    net_pnl=-100.0,
                    r_multiple=-1.0,
                    entry_index=200 + i,
                )
            )

        report = analyze_weakness(trades, min_sample=20)
        self.assertEqual(report.min_sample, 20)
        # deterministic sorted order: (strategy, regime)
        keys = [(b.strategy_id, b.regime) for b in report.buckets]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(
            keys,
            [
                ("range_fade", "trending_up"),
                ("trend_pullback", "ranging"),
                ("trend_pullback", "trending_up"),
            ],
        )
        by_key = {(b.strategy_id, b.regime): b for b in report.buckets}

        healthy = by_key[("trend_pullback", "trending_up")]
        self.assertFalse(healthy.insufficient_data)
        self.assertFalse(healthy.underperforming)
        self.assertEqual(healthy.reasons, ())
        self.assertAlmostEqual(healthy.metrics["win_rate"], 1.0)
        self.assertAlmostEqual(healthy.metrics["expectancy_r"], 1.0)

        weak = by_key[("trend_pullback", "ranging")]
        self.assertFalse(weak.insufficient_data)
        self.assertTrue(weak.underperforming)
        self.assertIn("expectancy_r_below_threshold", weak.reasons)
        self.assertIn("profit_factor_below_threshold", weak.reasons)
        self.assertAlmostEqual(weak.metrics["expectancy_r"], -0.5)
        self.assertLess(weak.metrics["win_rate"], 0.5)

        small = by_key[("range_fade", "trending_up")]
        self.assertTrue(small.insufficient_data)
        self.assertFalse(small.underperforming)
        self.assertEqual(small.reasons, ("insufficient_data",))
        self.assertIn("insufficient data", small.to_dict()["note"])
        self.assertEqual(small.to_dict()["sample_size"], 5)

        self.assertEqual(len(report.flagged_buckets), 1)
        self.assertEqual(report.flagged_buckets[0].regime, "ranging")
        self.assertEqual(len(report.insufficient_buckets), 1)

        strategies = {s.strategy_id: s for s in report.strategies}
        self.assertTrue(strategies["trend_pullback"].underperforming)
        self.assertEqual(strategies["trend_pullback"].flagged_regimes, ("ranging",))
        self.assertTrue(strategies["range_fade"].insufficient_data)
        self.assertFalse(strategies["range_fade"].underperforming)
        self.assertEqual([s.strategy_id for s in report.flagged_strategies], ["trend_pullback"])

        payload = report.to_dict()
        self.assertEqual(len(payload["buckets"]), 3)
        self.assertEqual(payload["min_sample"], 20)

    def test_min_win_rate_threshold(self) -> None:
        # 25 trades, all +1R but win rate 24/25; a 100% win-rate threshold flags it
        trades = [make_trade(net_pnl=10.0, r_multiple=0.1) for _ in range(24)]
        trades.append(make_trade(net_pnl=10.0, r_multiple=0.1))
        trades.append(make_trade(net_pnl=-1.0, r_multiple=-0.01))
        report = analyze_weakness(trades, min_sample=20, min_win_rate=0.99)
        bucket = report.buckets[0]
        self.assertTrue(bucket.underperforming)
        self.assertIn("win_rate_below_threshold", bucket.reasons)

    def test_empty_trades(self) -> None:
        report = analyze_weakness([], min_sample=20)
        self.assertEqual(report.buckets, ())
        self.assertEqual(report.strategies, ())
        self.assertEqual(report.flagged_buckets, ())
        with self.assertRaises(ValueError):
            analyze_weakness([], min_sample=0)


if __name__ == "__main__":
    unittest.main()
