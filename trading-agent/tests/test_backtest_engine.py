from __future__ import annotations

import json
import unittest
from datetime import timedelta

from olamyad_agent.backtest import (
    BacktestConfig,
    CostModel,
    TradeRecord,
    TrailingStop,
    run_backtest,
)
from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.risk.engine import calculate_position_size
from olamyad_agent.risk.models import Direction, RiskLimits
from olamyad_agent.strategies import BreakoutVolumeStrategy
from tests.backtest_helpers import EntrySpec, ScriptedStrategy, T0, make_candles
from tests.support import FIXTURES


COSTS = CostModel(taker_fee_bps=10.0, maker_fee_bps=5.0, spread_bps=10.0, slippage_bps=5.0)


def make_limits(**overrides) -> RiskLimits:
    base = dict(
        risk_per_trade_pct=1.0,
        max_daily_loss_pct=50.0,
        max_drawdown_pct=50.0,
        max_open_positions=3,
        max_positions_per_symbol=1,
        max_trades_per_day=10,
        min_rr=1.0,
        max_consecutive_losses=5,
        cooldown_minutes=0,
        lot_step=0.001,
        min_notional=10.0,
    )
    base.update(overrides)
    return RiskLimits(**base)


def make_config(**overrides) -> BacktestConfig:
    base = dict(
        symbol="BTC/USDT",
        timeframe="1h",
        initial_equity=10_000.0,
        costs=COSTS,
        limits=make_limits(),
        allocations=(0.4, 0.3, 0.3),
    )
    base.update(overrides)
    return BacktestConfig(**base)


def long_entry(index: int = 0, **overrides) -> EntrySpec:
    base = dict(index=index, direction=Direction.LONG, reference_price=100.0, stop_loss=98.0,
                entry_low=99.0, entry_high=101.0)
    base.update(overrides)
    return EntrySpec(**base)


# Rows shared by the hand-checked tests: decision at bar 0, entry at bar 1 open.
BASE_ROWS = [
    (99.5, 100.5, 99.4, 100.0),   # 0 decision bar
    (100.0, 101.0, 99.5, 100.5),  # 1 entry at open 100.0
    (100.5, 104.5, 100.2, 104.0),  # 2 TP1 = 104
    (104.0, 108.2, 103.5, 107.0),  # 3 TP2 = 108
    (107.0, 107.5, 97.5, 99.0),   # 4 stop = 98
    (99.0, 100.0, 98.5, 99.5),    # 5 no position
]


class TestHandCheckedTrade(unittest.TestCase):
    """One long trade, every number derived by hand from the cost model.

    Costs: taker 10 bps, maker 5 bps, spread 10 bps (half = 5 bps each side),
    slippage 5 bps (market fills only).
    Entry at bar 1 open 100.0 -> fill 100.0 * (1 + 0.0005 + 0.0005) = 100.1
    Risk budget 1% of 10,000 = 100; stop 98 -> distance 2.1
    qty = floor(100 / 2.1 / 0.001) * 0.001 = 47.619
    entry fee = 47.619 * 100.1 * 0.001 = 4.7666619
    TP1 fill = 104 (limit, maker), qty 0.4*47.619 = 19.0476:
        gross (104-100.1)*19.0476 = 74.28564, fee 19.0476*104*0.0005 = 0.9904752
    TP2 fill = 108, qty 0.3*47.619 = 14.2857:
        gross 7.9*14.2857 = 112.85703, fee 14.2857*108*0.0005 = 0.7714278
    stop at 98 on bar 4 (low 97.5), remaining 14.2857:
        fill 98 * (1 - 0.0005 - 0.0005) = 97.902
        gross (97.902-100.1)*14.2857 = -31.3999686, fee 14.2857*97.902*0.001 = 1.3985986
    net = 74.28564 + 112.85703 - 31.3999686 - 4.7666619 - 0.9904752
          - 0.7714278 - 1.3985986 = 147.8155379
    """

    def setUp(self) -> None:
        candles = make_candles(BASE_ROWS)
        self.strategy = ScriptedStrategy([long_entry(0)])
        self.config = make_config()
        self.result = run_backtest(candles, self.strategy, self.config)

    def test_exactly_one_trade_with_expected_entries_and_exits(self) -> None:
        self.assertEqual(len(self.result.trades), 1)
        trade = self.result.trades[0]
        self.assertEqual(trade.direction, Direction.LONG)
        self.assertEqual(trade.entry_index, 1)
        self.assertEqual(trade.entry_time, T0 + timedelta(hours=1))
        self.assertAlmostEqual(trade.entry_price, 100.1, places=10)
        self.assertAlmostEqual(trade.initial_stop, 98.0, places=10)
        self.assertAlmostEqual(trade.quantity, 47.619, places=10)
        self.assertAlmostEqual(trade.notional, 47.619 * 100.1, places=10)
        self.assertAlmostEqual(trade.entry_fee, 4.7666619, places=8)
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "tp2", "stop"])
        self.assertEqual([e.index for e in trade.exits], [2, 3, 4])
        self.assertEqual(trade.exit_index, 4)
        self.assertEqual(trade.exit_reason, "stop")
        self.assertEqual(trade.bars_held, 4)
        self.assertAlmostEqual(trade.take_profit_1, 104.0, places=10)
        self.assertAlmostEqual(trade.take_profit_2, 108.0, places=10)
        self.assertAlmostEqual(trade.take_profit_3, 112.0, places=10)
        self.assertAlmostEqual(trade.planned_rr, 2.0, places=10)

    def test_exit_fills_quantities_fees_and_gross_pnl(self) -> None:
        trade = self.result.trades[0]
        e1, e2, e3 = trade.exits
        self.assertAlmostEqual(e1.quantity, 19.0476, places=10)
        self.assertAlmostEqual(e1.price, 104.0, places=10)
        self.assertAlmostEqual(e1.gross_pnl, 74.28564, places=8)
        self.assertAlmostEqual(e1.fee, 0.9904752, places=9)
        self.assertAlmostEqual(e2.quantity, 14.2857, places=10)
        self.assertAlmostEqual(e2.price, 108.0, places=10)
        self.assertAlmostEqual(e2.gross_pnl, 112.85703, places=8)
        self.assertAlmostEqual(e2.fee, 0.7714278, places=9)
        self.assertAlmostEqual(e3.quantity, 14.2857, places=10)
        self.assertAlmostEqual(e3.price, 97.902, places=10)
        self.assertAlmostEqual(e3.gross_pnl, -31.3999686, places=7)
        self.assertAlmostEqual(e3.fee, 1.3985986014, places=8)
        self.assertAlmostEqual(e1.quantity + e2.quantity + e3.quantity, trade.quantity, places=10)

    def test_net_pnl_matches_hand_calculation(self) -> None:
        trade = self.result.trades[0]
        self.assertAlmostEqual(trade.gross_pnl, 74.28564 + 112.85703 - 31.3999686, places=7)
        self.assertAlmostEqual(trade.exit_fees, 0.9904752 + 0.7714278 + 1.3985986014, places=8)
        self.assertAlmostEqual(trade.fees, 7.9271635014, places=8)
        self.assertAlmostEqual(trade.net_pnl, 147.8155378986, places=7)
        self.assertAlmostEqual(self.result.final_equity, 10_000.0 + 147.8155378986, places=7)
        self.assertAlmostEqual(trade.r_multiple, 147.8155378986 / (47.619 * 2.1), places=9)

    def test_quantity_matches_risk_engine_sizing(self) -> None:
        expected_qty, _, rejections = calculate_position_size(
            equity=10_000.0,
            risk_per_trade_pct=1.0,
            entry_price=100.1,
            stop_loss=98.0,
            direction=Direction.LONG,
            lot_step=0.001,
            min_notional=10.0,
        )
        self.assertEqual(rejections, [])
        self.assertAlmostEqual(self.result.trades[0].quantity, expected_qty, places=12)

    def test_mae_mfe_are_recorded(self) -> None:
        trade = self.result.trades[0]
        # entry bar lows/highs: min low 97.5, max high 108.2
        self.assertAlmostEqual(trade.mae, 100.1 - 97.5, places=8)
        self.assertAlmostEqual(trade.mfe, 108.2 - 100.1, places=8)
        self.assertAlmostEqual(trade.mae_r, 2.6 / 2.1, places=8)
        self.assertAlmostEqual(trade.mfe_r, 8.1 / 2.1, places=8)

    def test_equity_curve_and_exposure(self) -> None:
        curve = self.result.equity_curve
        self.assertEqual(len(curve), 6)
        self.assertEqual([p.index for p in curve], list(range(6)))
        self.assertFalse(curve[0].in_position)
        self.assertTrue(curve[1].in_position)
        self.assertFalse(curve[4].in_position)
        # bar 1: balance = 10000 - entry fee; unrealized = 47.619 * (100.5 - 100.1)
        self.assertAlmostEqual(
            curve[1].equity, 10_000.0 - 4.7666619 + 47.619 * 0.4, places=6
        )
        self.assertEqual(self.result.bars_in_market, 4)
        perf = self.result.performance(periods_per_year=1)
        self.assertEqual(perf.trade_count, 1)
        self.assertAlmostEqual(perf.exposure, 4 / 6, places=10)
        self.assertEqual(perf.win_rate, 1.0)
        # equity peaks at bar 3 (marked at close 107 before the stop) and drops at bar 4
        peak = curve[3].equity
        trough = curve[4].equity
        self.assertAlmostEqual(perf.max_drawdown_pct, (peak - trough) / peak * 100.0, places=9)

    def test_result_dicts_are_json_serializable(self) -> None:
        payload = self.result.to_dict()
        json.dumps(payload)
        self.assertEqual(len(payload["trades"]), 1)
        self.assertEqual(payload["trades"][0]["exit_reason"], "stop")
        json.dumps(self.result.summary())


class TestExitRules(unittest.TestCase):
    def test_stop_wins_when_bar_covers_stop_and_targets(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (100.2, 113.0, 97.0, 100.0),  # hits 98 stop and all TPs in one bar
        ]
        result = run_backtest(make_candles(rows), ScriptedStrategy([long_entry(0)]), make_config())
        trade = result.trades[0]
        self.assertEqual(len(trade.exits), 1)
        self.assertEqual(trade.exits[0].reason, "stop")
        self.assertAlmostEqual(trade.exits[0].quantity, 47.619, places=10)
        self.assertAlmostEqual(trade.exits[0].price, 97.902, places=10)
        self.assertAlmostEqual(
            trade.net_pnl, (97.902 - 100.1) * 47.619 - 4.7666619 - 47.619 * 97.902 * 0.001,
            places=7,
        )
        self.assertAlmostEqual(trade.net_pnl, -114.0952192, places=6)
        self.assertEqual(trade.exit_reason, "stop")

    def test_gap_through_stop_fills_at_bar_open(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (95.0, 101.0, 94.0, 99.0),  # opens below the 98 stop
        ]
        result = run_backtest(make_candles(rows), ScriptedStrategy([long_entry(0)]), make_config())
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "stop")
        # mid = min(stop 98, open 95) = 95 -> fill 95 * (1 - 0.001) = 94.905
        self.assertAlmostEqual(trade.exits[0].price, 94.905, places=10)
        self.assertAlmostEqual(trade.net_pnl, -256.6666481, places=6)

    def test_all_three_targets_in_one_bar_close_the_trade(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (100.2, 115.0, 100.2, 114.0),
        ]
        result = run_backtest(make_candles(rows), ScriptedStrategy([long_entry(0)]), make_config())
        trade = result.trades[0]
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "tp2", "tp3"])
        self.assertEqual([round(e.price, 6) for e in trade.exits], [104.0, 108.0, 112.0])
        self.assertEqual(trade.exit_reason, "tp3")
        self.assertAlmostEqual(trade.exits[2].quantity, 14.2857, places=10)
        expected_gross = 3.9 * 19.0476 + 7.9 * 14.2857 + 11.9 * 14.2857
        self.assertAlmostEqual(trade.gross_pnl, expected_gross, places=6)
        self.assertGreater(trade.net_pnl, 0)

    def test_take_profit_gapped_through_fills_at_open_less_half_spread(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (106.0, 106.5, 105.5, 106.0),  # opens above TP1 104
        ]
        result = run_backtest(make_candles(rows), ScriptedStrategy([long_entry(0)]), make_config())
        trade = result.trades[0]
        self.assertEqual(trade.exits[0].reason, "tp1")
        # fill = max(104, 106 * 0.9995) = 105.947
        self.assertAlmostEqual(trade.exits[0].price, 105.947, places=9)
        self.assertAlmostEqual(trade.exits[0].gross_pnl, 111.3713172, places=6)
        # the rest is closed at the last bar's close (end_of_data)
        self.assertEqual(trade.exits[1].reason, "end_of_data")
        self.assertEqual(trade.exit_reason, "end_of_data")
        self.assertAlmostEqual(trade.exits[1].price, 106.0 * 0.999, places=9)

    def test_breakeven_stop_after_tp1(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (100.2, 104.5, 100.2, 104.0),  # TP1 fills, stop moves to entry 100.1
            (104.0, 104.2, 99.0, 100.0),   # trades back through 100.1
        ]
        config = make_config(breakeven_after_tp1=True)
        result = run_backtest(make_candles(rows), ScriptedStrategy([long_entry(0)]), config)
        trade = result.trades[0]
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "breakeven_stop"])
        stop_exit = trade.exits[1]
        self.assertAlmostEqual(stop_exit.quantity, 28.5714, places=10)
        # mid = min(100.1, open 104.0) = 100.1 -> fill 100.1 * 0.999
        self.assertAlmostEqual(stop_exit.price, 100.1 * 0.999, places=9)
        self.assertAlmostEqual(stop_exit.gross_pnl, -2.8599971, places=5)
        self.assertEqual(trade.exit_reason, "breakeven_stop")
        self.assertAlmostEqual(trade.final_stop, 100.1, places=10)

    def test_breakeven_is_off_by_default(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (100.2, 104.5, 100.2, 104.0),
            (104.0, 104.2, 99.0, 100.0),
        ]
        result = run_backtest(make_candles(rows), ScriptedStrategy([long_entry(0)]), make_config())
        trade = result.trades[0]
        # stop stays at 98, never hit on bar 3 (low 99) -> closed at end of data
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "end_of_data"])
        self.assertAlmostEqual(trade.final_stop, 98.0, places=10)

    def test_trailing_stop_after_tp1(self) -> None:
        flat = [(100.0, 100.5, 99.5, 100.0)] * 20
        rows = flat + [
            (100.0, 100.5, 99.5, 100.0),  # index 20: entry bar
            (100.0, 104.5, 100.0, 104.0),  # index 21: TP1; trailing stop = 104.5 - 1.0
            (104.0, 104.2, 103.2, 103.8),  # index 22: low 103.2 <= 103.5
        ]
        strategy = ScriptedStrategy([long_entry(19)])
        config = make_config(trailing=TrailingStop(activate_after_tp=1, atr_mult=1.0, atr_period=14))
        result = run_backtest(make_candles(rows), strategy, config)
        trade = result.trades[0]
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "trailing_stop"])
        # ATR(14) on the flat 1.0-range bars is exactly 1.0 -> stop = 104.5 - 1.0 = 103.5
        self.assertAlmostEqual(trade.final_stop, 103.5, places=9)
        self.assertAlmostEqual(trade.exits[1].price, 103.5 * 0.999, places=9)
        self.assertAlmostEqual(trade.exits[1].quantity, 28.5714, places=10)
        self.assertEqual(trade.exit_reason, "trailing_stop")

    def test_trailing_waits_for_activation_target(self) -> None:
        flat = [(100.0, 100.5, 99.5, 100.0)] * 20
        rows = flat + [
            (100.0, 100.5, 99.5, 100.0),  # 20 entry
            (100.0, 104.5, 100.0, 104.0),  # 21 TP1 only; trailing not active yet (needs TP2)
            (104.0, 108.5, 103.0, 108.0),  # 22 TP2; trailing stop = 108.5 - 1.0 = 107.5
            (108.0, 108.2, 106.0, 106.5),  # 23 low 106 <= 107.5
        ]
        strategy = ScriptedStrategy([long_entry(19)])
        config = make_config(trailing=TrailingStop(activate_after_tp=2, atr_mult=1.0, atr_period=14))
        result = run_backtest(make_candles(rows), strategy, config)
        trade = result.trades[0]
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "tp2", "trailing_stop"])
        self.assertAlmostEqual(trade.final_stop, 107.5, places=9)
        self.assertAlmostEqual(trade.exits[2].price, 107.5 * 0.999, places=9)

    def test_end_of_data_close_and_close_at_end_false(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (100.5, 101.5, 100.2, 101.0),
        ]
        candles = make_candles(rows)
        strategy = ScriptedStrategy([long_entry(0)])
        closed = run_backtest(candles, strategy, make_config(close_at_end=True))
        trade = closed.trades[0]
        self.assertEqual(trade.exit_reason, "end_of_data")
        self.assertAlmostEqual(trade.exits[0].price, 101.0 * 0.999, places=9)

        open_result = run_backtest(candles, strategy, make_config(close_at_end=False))
        self.assertEqual(open_result.trades, [])
        self.assertIsNotNone(open_result.open_trade)
        assert open_result.open_trade is not None
        self.assertAlmostEqual(open_result.open_trade["remaining"], 47.619, places=10)
        self.assertAlmostEqual(open_result.final_equity, open_result.equity_curve[-1].equity)


class TestEntryGates(unittest.TestCase):
    def test_rr_below_min_is_rejected_with_code(self) -> None:
        candles = make_candles(BASE_ROWS)
        config = make_config(limits=make_limits(min_rr=5.0))
        result = run_backtest(candles, ScriptedStrategy([long_entry(0)]), config)
        self.assertEqual(result.trades, [])
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(len(result.rejections), 1)
        rejection = result.rejections[0]
        self.assertEqual(rejection.reason, "risk")
        self.assertIn("rr_below_min", rejection.codes)
        self.assertEqual(rejection.index, 1)
        self.assertEqual(result.equity_curve[-1].equity, 10_000.0)
        self.assertEqual(result.bars_in_market, 0)

    def test_open_outside_entry_zone_is_skipped(self) -> None:
        rows = [(99.5, 100.5, 99.4, 100.0), (105.0, 106.0, 104.0, 105.0)]
        result = run_backtest(make_candles(rows), ScriptedStrategy([long_entry(0)]), make_config())
        self.assertEqual(result.trades, [])
        self.assertEqual(len(result.rejections), 1)
        self.assertEqual(result.rejections[0].reason, "missed_entry_zone")
        self.assertIn("outside entry zone", result.rejections[0].message)

    def test_zone_edge_is_inclusive(self) -> None:
        rows = [(99.5, 100.5, 99.4, 100.0), (100.0, 100.5, 99.5, 100.2), (100.2, 100.8, 99.8, 100.5)]
        strategy = ScriptedStrategy([long_entry(0, entry_low=99.0, entry_high=100.0)])
        result = run_backtest(make_candles(rows), strategy, make_config())
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.rejections, [])

    def test_max_trades_per_day_blocks_second_entry(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 100.3, 97.0, 97.5),   # entry at 100, stopped out in the same bar
            (100.0, 101.0, 99.5, 100.5),  # second entry attempt at this open
        ]
        strategy = ScriptedStrategy([long_entry(0), long_entry(1)])
        config = make_config(limits=make_limits(max_trades_per_day=1))
        result = run_backtest(make_candles(rows), strategy, config)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "stop")
        self.assertEqual(len(result.candidates), 2)
        self.assertEqual(len(result.rejections), 1)
        self.assertIn("max_trades_per_day", result.rejections[0].codes)

    def test_no_second_position_while_one_is_open(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (100.0, 101.0, 99.5, 100.5),
            (100.5, 101.5, 100.0, 101.0),
            (101.0, 102.0, 100.5, 101.5),
        ]
        strategy = ScriptedStrategy([long_entry(0), long_entry(1), long_entry(2)])
        result = run_backtest(make_candles(rows), strategy, make_config())
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason, "end_of_data")

    def test_rejected_entry_does_not_block_next_signal(self) -> None:
        rows = [
            (99.5, 100.5, 99.4, 100.0),
            (105.0, 106.0, 104.0, 105.0),  # missed zone
            (100.0, 101.0, 99.5, 100.5),   # next open is back in the zone
            (100.5, 101.5, 100.0, 101.0),
        ]
        strategy = ScriptedStrategy([long_entry(0), long_entry(1)])
        result = run_backtest(make_candles(rows), strategy, make_config())
        self.assertEqual(len(result.rejections), 1)
        self.assertEqual(result.rejections[0].reason, "missed_entry_zone")
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].entry_index, 2)


class TestShortSideAccounting(unittest.TestCase):
    def test_short_trade_hand_check(self) -> None:
        # Short: reference 100, stop 102, TP ladder 2/4/6 -> TP1 96, TP2 92, TP3 88
        rows = [
            (100.5, 100.6, 99.5, 100.0),  # 0 decision bar
            (100.0, 100.3, 99.0, 99.5),   # 1 entry at open 100 (sell at bid side + slip)
            (99.5, 100.0, 95.5, 96.0),    # 2 TP1 96
            (96.0, 96.5, 91.5, 92.0),     # 3 TP2 92
            (92.0, 103.0, 91.8, 102.0),   # 4 stop 102 (whole remainder)
        ]
        spec = EntrySpec(
            index=0, direction=Direction.SHORT, reference_price=100.0, stop_loss=102.0,
            entry_low=99.0, entry_high=101.0,
        )
        result = run_backtest(make_candles(rows), ScriptedStrategy([spec]), make_config())
        trade: TradeRecord = result.trades[0]
        # short entry fill = 100 * (1 - 0.001) = 99.9; stop distance = 102 - 99.9 = 2.1
        self.assertAlmostEqual(trade.entry_price, 99.9, places=10)
        self.assertAlmostEqual(trade.quantity, 47.619, places=10)
        e1, e2, e3 = trade.exits
        self.assertEqual([e.reason for e in trade.exits], ["tp1", "tp2", "stop"])
        # TP1 buy-limit fill at 96 (open 99.5 * 1.0005 = 99.55 -> min = 96)
        self.assertAlmostEqual(e1.price, 96.0, places=10)
        self.assertAlmostEqual(e1.gross_pnl, (99.9 - 96.0) * 19.0476, places=7)
        self.assertAlmostEqual(e1.fee, 19.0476 * 96.0 * 0.0005, places=9)
        self.assertAlmostEqual(e2.price, 92.0, places=10)
        # stop: high 103 >= 102, mid = max(102, open 92) = 102; buy at 102 * 1.001 = 102.102
        self.assertAlmostEqual(e3.price, 102.102, places=9)
        self.assertAlmostEqual(e3.gross_pnl, (99.9 - 102.102) * 14.2857, places=6)
        expected_net = (
            3.9 * 19.0476 + 7.9 * 14.2857 - 2.202 * 14.2857
            - 47.619 * 99.9 * 0.001
            - 19.0476 * 96.0 * 0.0005
            - 14.2857 * 92.0 * 0.0005
            - 14.2857 * 102.102 * 0.001
        )
        self.assertAlmostEqual(trade.net_pnl, expected_net, places=6)
        self.assertAlmostEqual(trade.r_multiple, expected_net / (47.619 * 2.1), places=9)


class TestConfigAndCostValidation(unittest.TestCase):
    def test_costs_validate_and_price_fills(self) -> None:
        with self.assertRaises(ValueError):
            CostModel(taker_fee_bps=-1)
        with self.assertRaises(ValueError):
            CostModel(spread_bps=float("nan"))
        costs = CostModel(taker_fee_bps=0, maker_fee_bps=0, spread_bps=0, slippage_bps=0)
        self.assertEqual(costs.entry_fill(100.0, Direction.LONG), 100.0)
        self.assertEqual(costs.market_exit_fill(100.0, Direction.SHORT), 100.0)
        self.assertEqual(costs.fee(10.0, 100.0, maker=False), 0.0)
        self.assertEqual(costs.stop_trigger_mid(98.0, 95.0, Direction.LONG), 95.0)
        self.assertEqual(costs.stop_trigger_mid(98.0, 99.0, Direction.LONG), 98.0)
        self.assertEqual(costs.stop_trigger_mid(102.0, 105.0, Direction.SHORT), 105.0)
        self.assertEqual(costs.limit_tp_fill(104.0, 100.0, Direction.LONG), 104.0)
        self.assertEqual(costs.limit_tp_fill(104.0, 110.0, Direction.LONG), 110.0)

    def test_config_validation(self) -> None:
        with self.assertRaises(ValueError):
            BacktestConfig(allocations=(0.5, 0.5))
        with self.assertRaises(ValueError):
            BacktestConfig(allocations=(0.5, 0.3, 0.3))
        with self.assertRaises(ValueError):
            BacktestConfig(initial_equity=0)
        with self.assertRaises(ValueError):
            TrailingStop(activate_after_tp=3)
        with self.assertRaises(ValueError):
            TrailingStop(atr_mult=0)

    def test_run_validation(self) -> None:
        candles = make_candles(BASE_ROWS)
        with self.assertRaises(ValueError):
            run_backtest([], ScriptedStrategy([long_entry(0)]), make_config())
        with self.assertRaises(ValueError):
            run_backtest(candles, ScriptedStrategy([long_entry(0)]), make_config(), start_index=99)

    def test_start_index_skips_decisions_but_keeps_history(self) -> None:
        candles = make_candles(BASE_ROWS)
        strategy = ScriptedStrategy([long_entry(0), long_entry(3)])
        result = run_backtest(candles, strategy, make_config(), start_index=2)
        # entry scripted at index 0 is before start_index -> never evaluated
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(result.candidates[0].bar_index, 3)
        self.assertEqual(result.equity_curve[0].index, 2)
        self.assertEqual(result.bars, 4)


class TestBacktestLookahead(unittest.TestCase):
    """The full engine over real strategies: appending future bars cannot change the past."""

    @classmethod
    def setUpClass(cls) -> None:
        data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
        cls.candles = normalize_rows(data["rows"])

    def test_truncated_and_full_runs_agree_on_the_past(self) -> None:
        cut = 120
        for strategy in (BreakoutVolumeStrategy(),):
            config = make_config(symbol="ETH/USDT")
            full = run_backtest(self.candles, strategy, config)
            short = run_backtest(self.candles[:cut], strategy, config)
            # decisions at bars 0..cut-2 must be identical
            full_cands = [c.to_dict() for c in full.candidates if c.bar_index <= cut - 2]
            short_cands = [c.to_dict() for c in short.candidates if c.bar_index <= cut - 2]
            self.assertEqual(full_cands, short_cands)
            self.assertTrue(len(full_cands) >= 1)
            # trades that finished before the cut are identical
            full_trades = [
                t.to_dict()
                for t in full.trades
                if t.exit_index <= cut - 2 and t.exit_reason != "end_of_data"
            ]
            short_trades = [
                t.to_dict()
                for t in short.trades
                if t.exit_index <= cut - 2 and t.exit_reason != "end_of_data"
            ]
            self.assertEqual(full_trades, short_trades)
            # equity up to the second to last bar is identical
            for a, b in zip(full.equity_curve[: cut - 1], short.equity_curve[: cut - 1]):
                self.assertEqual(a.equity, b.equity)
                self.assertEqual(a.index, b.index)

    def test_strategy_evaluations_are_deterministic(self) -> None:
        config = make_config(symbol="ETH/USDT")
        a = run_backtest(self.candles, BreakoutVolumeStrategy(), config).to_dict()
        b = run_backtest(self.candles, BreakoutVolumeStrategy(), config).to_dict()
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
