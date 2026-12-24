from __future__ import annotations

import unittest
from datetime import timedelta

from sqlalchemy import select

from olamyad_agent.db.models import EvalReport, Fill, Order, Signal
from olamyad_agent.evaluation import (
    evaluate_live,
    load_closed_positions,
    persist_evaluation,
    positions_to_trades,
)
from tests.backtest_helpers import T0
from tests.evaluation_helpers import add_closed_position, add_equity
from tests.support import make_session, make_sqlite_engine


class TestEvaluator(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)
        # Trade 1: long, +40 on risk 20 -> +2R, closed at T0+1h
        self.pos1 = add_closed_position(
            self.session,
            strategy_name="trend_pullback",
            realized_pnl=40.0,
            exit_price=104.0,
            opened_at=T0,
            closed_at=T0 + timedelta(hours=1),
            exit_reason="tp1",
        )
        # Trade 2: different strategy, -30 on risk 20 -> -1.5R, closed at T0+2h
        self.pos2 = add_closed_position(
            self.session,
            strategy_name="range_fade",
            direction="short",
            entry_price=100.0,
            stop_loss=102.0,
            exit_price=103.0,
            realized_pnl=-30.0,
            opened_at=T0 + timedelta(hours=1),
            closed_at=T0 + timedelta(hours=2),
            regime="ranging",
        )
        add_equity(self.session, ts=T0, equity=10_000.0)
        add_equity(self.session, ts=T0 + timedelta(hours=2), equity=10_010.0)
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_evaluate_live_metrics_match_recorded_positions(self) -> None:
        report = evaluate_live(self.session, min_trades=2)
        self.assertEqual(report.trade_count, 2)
        self.assertEqual(report.sample_size, 2)
        self.assertFalse(report.insufficient_data)
        metrics = report.metrics
        self.assertAlmostEqual(metrics["win_rate"], 0.5)
        self.assertAlmostEqual(metrics["net_pnl"], 10.0)
        self.assertAlmostEqual(metrics["expectancy"], 5.0)
        self.assertAlmostEqual(metrics["expectancy_r"], 0.25)  # (2.0 + -1.5) / 2
        self.assertAlmostEqual(metrics["profit_factor"], 40.0 / 30.0)
        self.assertAlmostEqual(metrics["max_drawdown_pct"], 0.0)
        self.assertEqual(metrics["trade_count"], 2)
        self.assertEqual(report.counts["signals"], 2)
        self.assertEqual(report.counts["closed_positions"], 2)
        self.assertEqual(report.counts["positions"], 2)
        self.assertEqual(report.counts["open_positions"], 0)
        self.assertEqual(report.equity_points, 2)
        self.assertAlmostEqual(metrics["total_return_pct"], 0.1)
        # exposure: at T0 pos1 is open, at T0+2h both are closed -> 1/2
        self.assertAlmostEqual(metrics["exposure"], 0.5)

    def test_insufficient_data_is_explicit(self) -> None:
        report = evaluate_live(self.session, min_trades=20)
        self.assertTrue(report.insufficient_data)
        self.assertEqual(report.sample_size, 2)
        self.assertEqual(report.min_sample, 20)
        self.assertTrue(any("insufficient data" in note for note in report.notes))
        payload = report.to_dict()
        self.assertTrue(payload["insufficient_data"])
        self.assertEqual(payload["sample_size"], 2)

    def test_filter_by_strategy_and_window(self) -> None:
        trend = evaluate_live(self.session, strategy_name="trend_pullback", min_trades=1)
        self.assertEqual(trend.trade_count, 1)
        self.assertAlmostEqual(trend.metrics["net_pnl"], 40.0)
        self.assertAlmostEqual(trend.metrics["win_rate"], 1.0)

        early = evaluate_live(
            self.session,
            since=T0,
            until=T0 + timedelta(minutes=90),
            min_trades=1,
        )
        self.assertEqual(early.trade_count, 1)

        empty = evaluate_live(self.session, strategy_name="does_not_exist", min_trades=1)
        self.assertEqual(empty.trade_count, 0)
        self.assertTrue(empty.insufficient_data)
        self.assertIsNone(empty.metrics["win_rate"])
        self.assertIsNone(empty.metrics["expectancy"])

    def test_closed_position_exit_reason_and_counts_from_orders_fills(self) -> None:
        signal = self.session.get(Signal, self.pos1.signal_id)
        order = Order(
            signal_id=signal.id,
            idempotency_key="signal-1-entry",
            venue="paper",
            symbol="BTC/USDT",
            side="buy",
            quantity=10.0,
            status="filled",
        )
        self.session.add(order)
        self.session.flush()
        self.session.add(
            Fill(order_id=order.id, quantity=10.0, price=100.0, fee=0.5, filled_at=T0)
        )
        self.session.commit()

        report = evaluate_live(self.session, min_trades=1)
        self.assertEqual(report.counts["orders"], 1)
        self.assertEqual(report.counts["fills"], 1)

        rows = load_closed_positions(self.session)
        trades = positions_to_trades(self.session, rows)
        reasons = {t.rationale["position_id"]: t.exit_reason for t in trades}
        self.assertEqual(reasons[int(self.pos1.id)], "tp1")
        t1 = [t for t in trades if t.rationale["position_id"] == int(self.pos1.id)][0]
        self.assertAlmostEqual(t1.r_multiple, 2.0)
        self.assertAlmostEqual(t1.planned_rr, 2.0)
        self.assertAlmostEqual(t1.fees, 0.5)
        self.assertEqual(t1.exit_reason, "tp1")

    def test_short_trade_r_multiple_and_strategy_name(self) -> None:
        rows = load_closed_positions(self.session, strategy_name="range_fade")
        trades = positions_to_trades(self.session, rows)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].direction.value, "short")
        self.assertAlmostEqual(trades[0].r_multiple, -1.5)
        self.assertEqual(trades[0].rationale["regime"], "ranging")

    def test_missing_equity_notes_and_metrics_undefined(self) -> None:
        empty_engine = make_sqlite_engine()
        session = make_session(empty_engine)
        try:
            add_closed_position(session, realized_pnl=20.0)
            report = evaluate_live(session, min_trades=1)
            self.assertEqual(report.trade_count, 1)
            self.assertEqual(report.equity_points, 0)
            self.assertIsNone(report.metrics["sharpe"])
            self.assertIsNone(report.metrics["exposure"])
            self.assertTrue(any("no equity snapshots" in note for note in report.notes))
        finally:
            session.close()
            empty_engine.dispose()

    def test_persist_evaluation_writes_eval_report_row(self) -> None:
        report = evaluate_live(self.session, min_trades=2)
        row = persist_evaluation(self.session, report)
        self.session.commit()
        self.assertIsNotNone(row.id)
        stored = self.session.scalars(select(EvalReport)).all()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].report_type, "live")
        self.assertEqual(stored[0].trade_count, 2)
        self.assertEqual(stored[0].sample_size, 2)
        self.assertFalse(stored[0].insufficient_data)
        self.assertAlmostEqual(stored[0].metrics["net_pnl"], 10.0)
        self.assertEqual(stored[0].payload["sample_size"], 2)


if __name__ == "__main__":
    unittest.main()
