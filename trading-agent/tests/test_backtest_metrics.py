from __future__ import annotations

import json
import math
import unittest
from datetime import timedelta

from olamyad_agent.backtest import metrics as m
from olamyad_agent.backtest.models import TradeRecord
from olamyad_agent.risk.models import Direction
from tests.backtest_helpers import T0


def make_trade(net_pnl: float, r_multiple: float | None = None, planned_rr: float = 2.0) -> TradeRecord:
    r = net_pnl / 2.0 if r_multiple is None else r_multiple
    return TradeRecord(
        symbol="BTC/USDT",
        strategy_id="test",
        strategy_version="1",
        direction=Direction.LONG,
        entry_index=0,
        entry_time=T0,
        entry_price=100.0,
        initial_stop=98.0,
        final_stop=98.0,
        take_profit_1=104.0,
        take_profit_2=108.0,
        take_profit_3=112.0,
        planned_rr=planned_rr,
        quantity=1.0,
        risk_per_unit=2.0,
        risk_amount=2.0,
        notional=100.0,
        exit_index=1,
        exit_time=T0 + timedelta(hours=1),
        exits=(),
        entry_fee=0.0,
        exit_fees=0.0,
        fees=0.0,
        gross_pnl=net_pnl,
        net_pnl=net_pnl,
        r_multiple=r,
        mae=0.0,
        mfe=0.0,
        mae_r=0.0,
        mfe_r=0.0,
        bars_held=1,
        exit_reason="tp1",
    )


class TestTradeLogMetrics(unittest.TestCase):
    def setUp(self) -> None:
        self.trades = [
            make_trade(100.0, 2.0),
            make_trade(300.0, 6.0),
            make_trade(-100.0, -2.0),
            make_trade(-50.0, -1.0),
            make_trade(0.0, 0.0),
        ]

    def test_trade_counts_and_pnl(self) -> None:
        self.assertEqual(m.trade_count(self.trades), 5)
        self.assertEqual(len(m.winning_trades(self.trades)), 2)
        self.assertEqual(len(m.losing_trades(self.trades)), 2)
        self.assertAlmostEqual(m.net_pnl(self.trades), 250.0)
        self.assertAlmostEqual(m.gross_profit(self.trades), 400.0)
        self.assertAlmostEqual(m.gross_loss(self.trades), 150.0)

    def test_ratios_and_expectancy(self) -> None:
        self.assertAlmostEqual(m.win_rate(self.trades), 0.4)
        self.assertAlmostEqual(m.average_win(self.trades), 200.0)
        self.assertAlmostEqual(m.average_loss(self.trades), 75.0)
        self.assertAlmostEqual(m.payoff_ratio(self.trades), 200.0 / 75.0)
        self.assertAlmostEqual(m.expectancy(self.trades), 50.0)
        self.assertAlmostEqual(m.expectancy_r(self.trades), 1.0)
        self.assertAlmostEqual(m.profit_factor(self.trades), 400.0 / 150.0)
        self.assertAlmostEqual(m.avg_planned_rr(self.trades), 2.0)

    def test_edge_cases(self) -> None:
        self.assertIsNone(m.win_rate([]))
        self.assertIsNone(m.expectancy([]))
        self.assertIsNone(m.expectancy_r([]))
        self.assertIsNone(m.profit_factor([]))
        self.assertIsNone(m.payoff_ratio([]))
        self.assertIsNone(m.avg_planned_rr([]))
        self.assertIsNone(m.average_win([make_trade(-10.0)]))
        self.assertIsNone(m.average_loss([make_trade(10.0)]))
        self.assertEqual(m.net_pnl([]), 0.0)

        only_wins = [make_trade(10.0), make_trade(20.0)]
        self.assertTrue(math.isinf(m.profit_factor(only_wins)))
        self.assertIsNone(m.payoff_ratio(only_wins))
        self.assertEqual(m.win_rate(only_wins), 1.0)

        only_zero = [make_trade(0.0, 0.0)]
        self.assertIsNone(m.profit_factor(only_zero))
        self.assertEqual(m.win_rate(only_zero), 0.0)


class TestRatioFunctions(unittest.TestCase):
    def test_equity_returns(self) -> None:
        returns = m.equity_returns([100.0, 110.0, 99.0])
        self.assertEqual(len(returns), 2)
        self.assertAlmostEqual(returns[0], 0.1, places=12)
        self.assertAlmostEqual(returns[1], -0.1, places=12)
        self.assertEqual(m.equity_returns([100.0]), [])
        self.assertEqual(m.equity_returns([]), [])

    def test_sharpe_hand_calculation(self) -> None:
        # returns [0.01, -0.01, 0.02, 0.0]: mean 0.005, sample std sqrt(5e-4/3)
        returns = [0.01, -0.01, 0.02, 0.0]
        std = math.sqrt(5e-4 / 3.0)
        per_period = 0.005 / std
        self.assertAlmostEqual(m.sharpe_ratio(returns, periods_per_year=1), per_period, places=9)
        self.assertAlmostEqual(
            m.sharpe_ratio(returns, periods_per_year=4), per_period * 2.0, places=9
        )
        # annual risk-free 4% with 4 periods -> 1% per period excess -> negative
        excess_mean = 0.005 - 0.01
        self.assertAlmostEqual(
            m.sharpe_ratio(returns, periods_per_year=4, risk_free=0.04),
            excess_mean / std * 2.0,
            places=9,
        )
        self.assertIsNone(m.sharpe_ratio([0.01]))
        self.assertIsNone(m.sharpe_ratio([0.01, 0.01, 0.01]))
        self.assertIsNone(m.sharpe_ratio([]))

    def test_sortino_hand_calculation(self) -> None:
        # returns [0.02, -0.01, -0.03, 0.04]: mean 0.005,
        # downside dev = sqrt((0 + 1e-4 + 9e-4 + 0)/4) = sqrt(2.5e-4)
        returns = [0.02, -0.01, -0.03, 0.04]
        dd = math.sqrt(2.5e-4)
        self.assertAlmostEqual(m.sortino_ratio(returns, periods_per_year=1), 0.005 / dd, places=9)
        self.assertAlmostEqual(
            m.sortino_ratio(returns, periods_per_year=4), 0.005 / dd * 2.0, places=9
        )
        # target 0.01: excess [0.01, -0.02, -0.04, 0.03], mean -0.005,
        # downside dev = sqrt((0 + 4e-4 + 1.6e-3 + 0)/4) = sqrt(5e-4)
        dd_target = math.sqrt(5e-4)
        self.assertAlmostEqual(
            m.sortino_ratio(returns, periods_per_year=4, target=0.01),
            -0.005 / dd_target * 2.0,
            places=9,
        )
        self.assertIsNone(m.sortino_ratio([0.01, 0.02, 0.03]))  # no downside
        self.assertIsNone(m.sortino_ratio([0.01]))


class TestDrawdown(unittest.TestCase):
    def test_max_drawdown_hand_calculation(self) -> None:
        equity = [100.0, 120.0, 90.0, 100.0, 130.0, 110.0, 125.0]
        stats = m.max_drawdown(equity)
        self.assertAlmostEqual(stats.max_drawdown_pct, 25.0)
        self.assertAlmostEqual(stats.max_drawdown_abs, 30.0)
        self.assertEqual(stats.peak_index, 1)
        self.assertEqual(stats.trough_index, 2)
        self.assertEqual(stats.recovery_index, 4)
        self.assertEqual(stats.duration_bars, 3)

    def test_drawdown_never_recovered(self) -> None:
        stats = m.max_drawdown([100.0, 90.0, 80.0, 70.0])
        self.assertAlmostEqual(stats.max_drawdown_pct, 30.0)
        self.assertAlmostEqual(stats.max_drawdown_abs, 30.0)
        self.assertEqual(stats.peak_index, 0)
        self.assertEqual(stats.trough_index, 3)
        self.assertIsNone(stats.recovery_index)
        self.assertEqual(stats.duration_bars, 3)

    def test_no_drawdown_and_empty(self) -> None:
        stats = m.max_drawdown([100.0, 110.0, 120.0])
        self.assertEqual(stats.max_drawdown_pct, 0.0)
        self.assertEqual(stats.max_drawdown_abs, 0.0)
        self.assertEqual(stats.duration_bars, 0)
        empty = m.max_drawdown([])
        self.assertEqual(empty.max_drawdown_pct, 0.0)
        self.assertEqual(empty.duration_bars, 0)

    def test_max_drawdown_duration(self) -> None:
        self.assertEqual(
            m.max_drawdown_duration([100.0, 120.0, 90.0, 100.0, 130.0, 110.0, 125.0]), 2
        )
        self.assertEqual(m.max_drawdown_duration([100.0, 110.0, 120.0]), 0)
        self.assertEqual(m.max_drawdown_duration([100.0, 99.0, 100.0, 98.0, 99.0, 101.0]), 2)
        self.assertEqual(m.max_drawdown_duration([100.0, 90.0, 80.0, 70.0]), 3)
        self.assertEqual(m.max_drawdown_duration([]), 0)

    def test_exposure(self) -> None:
        self.assertAlmostEqual(m.exposure(3, 10), 0.3)
        self.assertEqual(m.exposure(10, 10), 1.0)
        self.assertEqual(m.exposure(15, 10), 1.0)
        self.assertIsNone(m.exposure(0, 0))


class TestDeflatedSharpe(unittest.TestCase):
    def setUp(self) -> None:
        self.returns = [0.01, 0.02, -0.005, 0.015, 0.01, 0.02, 0.005, -0.002, 0.012, 0.008]

    def test_bounds_and_monotonic_in_trials(self) -> None:
        single = m.deflated_sharpe_ratio(self.returns, trials=1)
        self.assertIsNotNone(single)
        assert single is not None
        self.assertGreater(single, 0.5)
        self.assertLessEqual(single, 1.0)
        few = m.deflated_sharpe_ratio(self.returns, trials=10)
        many = m.deflated_sharpe_ratio(self.returns, trials=1000)
        assert few is not None and many is not None
        self.assertGreaterEqual(single, few)
        self.assertGreaterEqual(few, many)
        self.assertLess(many, 0.5)

    def test_negative_returns_score_low(self) -> None:
        losing = [-r for r in self.returns]
        value = m.deflated_sharpe_ratio(losing, trials=1)
        assert value is not None
        self.assertLess(value, 0.5)

    def test_undefined_cases(self) -> None:
        self.assertIsNone(m.deflated_sharpe_ratio([0.01, 0.02], trials=1))
        self.assertIsNone(m.deflated_sharpe_ratio(self.returns, trials=0))
        self.assertIsNone(m.deflated_sharpe_ratio([0.01] * 10, trials=5))


class TestSummarize(unittest.TestCase):
    def test_summary_fields(self) -> None:
        trades = [make_trade(100.0, 2.0), make_trade(-50.0, -1.0)]
        equity = [10_000.0, 10_050.0, 9_950.0, 10_250.0]
        report = m.summarize(
            trades,
            equity,
            initial_equity=10_000.0,
            bars=3,
            in_market_bars=1,
            periods_per_year=3,
        )
        self.assertEqual(report.trade_count, 2)
        self.assertAlmostEqual(report.net_pnl, 50.0)
        self.assertAlmostEqual(report.win_rate, 0.5)
        self.assertAlmostEqual(report.expectancy, 25.0)
        self.assertAlmostEqual(report.final_equity, 10_250.0)
        self.assertAlmostEqual(report.total_return_pct, 2.5)
        self.assertAlmostEqual(report.exposure, 1.0 / 3.0)
        self.assertEqual(report.winning_trades, 1)
        self.assertEqual(report.losing_trades, 1)
        returns = m.equity_returns(equity)
        self.assertAlmostEqual(report.sharpe, m.sharpe_ratio(returns, periods_per_year=3))
        self.assertAlmostEqual(report.sortino, m.sortino_ratio(returns, periods_per_year=3))
        self.assertAlmostEqual(
            report.max_drawdown_pct, m.max_drawdown(equity).max_drawdown_pct
        )
        payload = report.to_dict()
        json.dumps(payload)
        self.assertEqual(payload["trade_count"], 2)

    def test_infinite_profit_factor_is_json_safe(self) -> None:
        report = m.summarize([make_trade(10.0)], [10_000.0, 10_010.0], initial_equity=10_000.0)
        payload = report.to_dict()
        json.dumps(payload)
        self.assertIsNone(payload["profit_factor"])
        self.assertTrue(payload["profit_factor_infinite"])
        self.assertIsNone(report.exposure)

    def test_empty_inputs(self) -> None:
        report = m.summarize([], [], initial_equity=10_000.0, bars=0)
        self.assertEqual(report.trade_count, 0)
        self.assertEqual(report.net_pnl, 0.0)
        self.assertIsNone(report.win_rate)
        self.assertIsNone(report.sharpe)
        self.assertIsNone(report.exposure)
        self.assertEqual(report.max_drawdown_pct, 0.0)


if __name__ == "__main__":
    unittest.main()
