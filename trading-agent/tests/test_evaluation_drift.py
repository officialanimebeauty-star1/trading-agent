from __future__ import annotations

import unittest
from datetime import timedelta

from olamyad_agent.evaluation import (
    band_from_backtest_metrics,
    drift_from_backtest_metrics,
    evaluate_drift,
    expectancy_band,
    rolling_window,
)
from olamyad_agent.evaluation.drift import LEVEL_ALERT, LEVEL_INSUFFICIENT, LEVEL_OK
from tests.backtest_helpers import T0
from tests.evaluation_helpers import make_trade


class TestDriftMonitor(unittest.TestCase):
    def test_expectancy_band_width(self) -> None:
        band = expectancy_band(0.5)
        # max(0.15, 0.5*0.5=0.25) = 0.25
        self.assertAlmostEqual(band.low, 0.25)
        self.assertAlmostEqual(band.high, 0.75)
        self.assertTrue(band.contains(0.25))
        self.assertTrue(band.contains(0.75))
        self.assertFalse(band.contains(0.76))
        # small expectation uses absolute tolerance
        small = expectancy_band(0.1)
        self.assertAlmostEqual(small.low, -0.05)
        self.assertAlmostEqual(small.high, 0.25)
        with self.assertRaises(ValueError):
            expectancy_band(float("nan"))

    def test_ok_in_band(self) -> None:
        trades = [make_trade(net_pnl=60.0, r_multiple=0.6) for _ in range(25)]
        report = evaluate_drift(
            trades,
            expected_expectancy_r=0.55,
            window=50,
            min_sample=20,
        )
        self.assertEqual(report.level, LEVEL_OK)
        self.assertFalse(report.is_alert)
        self.assertEqual(report.sample_size, 25)
        self.assertEqual(len(report.findings), 1)
        self.assertEqual(report.findings[0].metric, "expectancy_r")
        self.assertEqual(report.findings[0].level, LEVEL_OK)
        self.assertAlmostEqual(report.findings[0].live_value, 0.6)

    def test_alert_when_below_band(self) -> None:
        trades = [make_trade(net_pnl=-60.0, r_multiple=-0.6) for _ in range(25)]
        report = evaluate_drift(trades, expected_expectancy_r=0.5, min_sample=20)
        self.assertEqual(report.level, LEVEL_ALERT)
        self.assertTrue(report.is_alert)
        self.assertEqual(len(report.alerts), 1)
        finding = report.alerts[0]
        self.assertEqual(finding.level, LEVEL_ALERT)
        self.assertLess(finding.live_value, finding.low)
        self.assertIn("below", finding.message)
        self.assertIn("ALERT", finding.message)
        self.assertTrue(finding.to_dict()["is_alert"])

    def test_alert_when_above_band(self) -> None:
        trades = [make_trade(net_pnl=200.0, r_multiple=2.0) for _ in range(25)]
        report = evaluate_drift(trades, expected_expectancy_r=0.5, min_sample=20)
        self.assertEqual(report.level, LEVEL_ALERT)
        self.assertIn("above", report.alerts[0].message)

    def test_win_rate_alert_uses_binomial_band(self) -> None:
        # 25 wins out of 25 vs expected 50%: far outside z=2 band
        trades = [make_trade(net_pnl=10.0, r_multiple=0.1) for _ in range(25)]
        report = evaluate_drift(
            trades,
            expected_expectancy_r=0.1,
            expected_win_rate=0.5,
            min_sample=20,
        )
        self.assertEqual(report.level, LEVEL_ALERT)
        metrics = {f.metric: f for f in report.findings}
        self.assertEqual(metrics["win_rate"].level, LEVEL_ALERT)
        self.assertGreater(metrics["win_rate"].z_score, 2.0)
        self.assertEqual(metrics["win_rate"].level, LEVEL_ALERT)
        self.assertEqual(metrics["expectancy_r"].level, LEVEL_OK)

    def test_win_rate_in_band(self) -> None:
        trades = []
        for i in range(24):
            trades.append(make_trade(net_pnl=10.0 if i < 12 else -10.0, r_multiple=0.1))
        report = evaluate_drift(
            trades,
            expected_expectancy_r=0.0,
            expected_win_rate=0.5,
            min_sample=20,
        )
        metrics = {f.metric: f for f in report.findings}
        self.assertEqual(metrics["win_rate"].level, LEVEL_OK)
        self.assertAlmostEqual(metrics["win_rate"].live_value, 0.5)

    def test_insufficient_sample_never_alerts(self) -> None:
        trades = [make_trade(net_pnl=500.0, r_multiple=5.0) for _ in range(5)]
        report = evaluate_drift(trades, expected_expectancy_r=0.5, min_sample=20)
        self.assertEqual(report.level, LEVEL_INSUFFICIENT)
        self.assertFalse(report.is_alert)
        self.assertEqual(report.alerts, ())
        self.assertEqual(report.findings[0].level, LEVEL_INSUFFICIENT)
        self.assertIn("insufficient data", report.findings[0].message)
        self.assertIsNone(report.findings[0].live_value)

    def test_win_rate_only_baseline_insufficient_sample(self) -> None:
        trades = [make_trade(net_pnl=10.0) for _ in range(5)]
        report = evaluate_drift(trades, expected_win_rate=0.5, min_sample=20)
        self.assertEqual(report.level, LEVEL_INSUFFICIENT)
        self.assertEqual(len(report.findings), 1)
        self.assertEqual(report.findings[0].metric, "win_rate")
        self.assertEqual(report.findings[0].expected, 0.5)
        # and with enough trades only the win rate is checked
        many = [make_trade(net_pnl=10.0) for _ in range(25)]
        alert = evaluate_drift(many, expected_win_rate=0.5, min_sample=20)
        self.assertEqual(alert.level, LEVEL_ALERT)
        self.assertEqual([f.metric for f in alert.findings], ["win_rate"])

    def test_no_baseline_is_insufficient(self) -> None:
        trades = [make_trade(net_pnl=10.0) for _ in range(30)]
        report = evaluate_drift(trades, min_sample=20)
        self.assertEqual(report.level, LEVEL_INSUFFICIENT)
        self.assertFalse(report.is_alert)
        self.assertIsNone(report.backtest_baseline)
        self.assertIn("no backtest baseline", report.findings[0].message)

    def test_rolling_window_uses_last_n_trades_by_exit_time(self) -> None:
        old_losers = [
            make_trade(
                net_pnl=-100.0,
                r_multiple=-1.0,
                exit_time=T0 + timedelta(hours=i),
            )
            for i in range(30)
        ]
        recent_winners = [
            make_trade(
                net_pnl=50.0,
                r_multiple=0.5,
                exit_time=T0 + timedelta(hours=100 + i),
            )
            for i in range(20)
        ]
        # pass in scrambled order; rolling window sorts by exit_time
        combined = list(reversed(old_losers + recent_winners))
        window = rolling_window(combined, 20)
        self.assertEqual(len(window), 20)
        self.assertTrue(all(t.net_pnl > 0 for t in window))
        report = evaluate_drift(
            combined,
            expected_expectancy_r=0.5,
            window=20,
            min_sample=20,
        )
        self.assertEqual(report.level, LEVEL_OK)
        self.assertEqual(report.sample_size, 20)
        self.assertAlmostEqual(report.findings[0].live_value, 0.5)

    def test_band_from_backtest_metrics_and_drift(self) -> None:
        band = band_from_backtest_metrics({"expectancy_r": 0.4, "win_rate": 0.4})
        self.assertIsNotNone(band)
        self.assertAlmostEqual(band.center, 0.4)
        self.assertAlmostEqual(band.low, 0.2)
        self.assertAlmostEqual(band.high, 0.6)
        self.assertIsNone(band_from_backtest_metrics({}))
        self.assertIsNone(band_from_backtest_metrics({"expectancy_r": None}))

        trades = [make_trade(net_pnl=-80.0, r_multiple=-0.8) for _ in range(22)]
        report = drift_from_backtest_metrics(
            trades,
            {"expectancy_r": 0.4, "win_rate": 0.4},
            min_sample=20,
        )
        self.assertEqual(report.level, LEVEL_ALERT)
        self.assertEqual(report.backtest_baseline["expectancy_r"], 0.4)
        metrics = {f.metric: f for f in report.findings}
        self.assertEqual(metrics["expectancy_r"].level, LEVEL_ALERT)
        self.assertEqual(metrics["win_rate"].level, LEVEL_ALERT)

    def test_to_dict_is_json_friendly(self) -> None:
        trades = [make_trade(net_pnl=10.0) for _ in range(3)]
        payload = evaluate_drift(trades, expected_expectancy_r=0.1, min_sample=20).to_dict()
        self.assertEqual(payload["level"], LEVEL_INSUFFICIENT)
        self.assertEqual(payload["sample_size"], 3)
        self.assertIn("findings", payload)


if __name__ == "__main__":
    unittest.main()
