from __future__ import annotations

import unittest

from olamyad_agent.risk.engine import (
    calculate_position_size,
    compute_rr,
    daily_loss_pct,
    drawdown_pct,
    round_down_to_step,
)
from olamyad_agent.risk.models import Direction, RejectionCode


class TestComputeRR(unittest.TestCase):
    def test_long_rr(self) -> None:
        self.assertAlmostEqual(compute_rr(100, 98, 105, Direction.LONG), 2.5)

    def test_short_rr(self) -> None:
        self.assertAlmostEqual(compute_rr(100, 102, 95, Direction.SHORT), 2.5)

    def test_long_validation(self) -> None:
        with self.assertRaises(ValueError):
            compute_rr(100, 100, 105, Direction.LONG)
        with self.assertRaises(ValueError):
            compute_rr(100, 105, 110, Direction.LONG)  # stop above entry
        with self.assertRaises(ValueError):
            compute_rr(100, 98, 95, Direction.LONG)  # target below entry

    def test_short_validation(self) -> None:
        with self.assertRaises(ValueError):
            compute_rr(100, 98, 95, Direction.SHORT)  # stop below entry
        with self.assertRaises(ValueError):
            compute_rr(100, 102, 105, Direction.SHORT)  # target above entry


class TestRounding(unittest.TestCase):
    def test_round_down_to_step(self) -> None:
        self.assertAlmostEqual(round_down_to_step(1.23456, 0.001), 1.234)
        self.assertAlmostEqual(round_down_to_step(0.000019, 0.00001), 0.00001)
        self.assertEqual(round_down_to_step(0.000009, 0.00001), 0.0)
        self.assertAlmostEqual(round_down_to_step(3.0, 0.5), 3.0)

    def test_round_down_never_exceeds_input(self) -> None:
        for qty in (0.123456789, 7.777777, 0.3):
            self.assertLessEqual(round_down_to_step(qty, 0.001), qty + 1e-12)

    def test_invalid_step(self) -> None:
        with self.assertRaises(ValueError):
            round_down_to_step(1.0, 0)


class TestPositionSizing(unittest.TestCase):
    def test_basic_long_sizing(self) -> None:
        # equity 10,000, risk 0.5% = 50; stop distance 2 -> qty 25
        qty, risk_amount, rejections = calculate_position_size(
            equity=10000, risk_per_trade_pct=0.5,
            entry_price=100, stop_loss=98, direction=Direction.LONG,
            lot_step=0.001, min_notional=10,
        )
        self.assertEqual(rejections, [])
        self.assertAlmostEqual(risk_amount, 50.0)
        self.assertAlmostEqual(qty, 25.0)

    def test_basic_short_sizing(self) -> None:
        qty, risk_amount, rejections = calculate_position_size(
            equity=10000, risk_per_trade_pct=1.0,
            entry_price=100, stop_loss=104, direction=Direction.SHORT,
            lot_step=0.001, min_notional=10,
        )
        self.assertEqual(rejections, [])
        self.assertAlmostEqual(risk_amount, 100.0)
        self.assertAlmostEqual(qty, 25.0)

    def test_lot_step_rounds_down_so_risk_never_exceeds_budget(self) -> None:
        qty, risk_amount, rejections = calculate_position_size(
            equity=10000, risk_per_trade_pct=0.5,
            entry_price=100, stop_loss=97, direction=Direction.LONG,
            lot_step=0.1, min_notional=10,
        )
        self.assertEqual(rejections, [])
        actual_risk = qty * 3
        self.assertLessEqual(actual_risk, risk_amount + 1e-9)
        self.assertAlmostEqual(qty, 16.6)

    def test_tiny_stop_distance_gives_large_size_but_capped_risk(self) -> None:
        qty, risk_amount, rejections = calculate_position_size(
            equity=1000, risk_per_trade_pct=0.5,
            entry_price=100, stop_loss=99.9, direction=Direction.LONG,
            lot_step=0.01, min_notional=10,
        )
        self.assertEqual(rejections, [])
        self.assertAlmostEqual(qty * 0.1, risk_amount, places=6)

    def test_invalid_stop_long(self) -> None:
        qty, _, rejections = calculate_position_size(10000, 0.5, 100, 101, Direction.LONG)
        self.assertEqual(qty, 0.0)
        self.assertEqual([r.code for r in rejections], [RejectionCode.INVALID_STOP])

    def test_invalid_stop_short(self) -> None:
        _, _, rejections = calculate_position_size(10000, 0.5, 100, 99, Direction.SHORT)
        self.assertEqual([r.code for r in rejections], [RejectionCode.INVALID_STOP])

    def test_non_positive_equity(self) -> None:
        qty, _, rejections = calculate_position_size(0, 0.5, 100, 95, Direction.LONG)
        self.assertEqual(qty, 0.0)
        self.assertEqual([r.code for r in rejections], [RejectionCode.NON_POSITIVE_EQUITY])

    def test_zero_quantity_at_coarse_lot_step(self) -> None:
        qty, _, rejections = calculate_position_size(
            100, 0.5, 60000, 59000, Direction.LONG, lot_step=1.0, min_notional=0
        )
        self.assertEqual(qty, 0.0)
        self.assertIn(RejectionCode.ZERO_QUANTITY, [r.code for r in rejections])

    def test_min_notional_blocks(self) -> None:
        qty, _, rejections = calculate_position_size(
            equity=100, risk_per_trade_pct=0.5,  # risk 0.5
            entry_price=100, stop_loss=99.9,    # qty 5 -> notional 500
            direction=Direction.LONG, lot_step=0.01, min_notional=1000,
        )
        self.assertEqual(qty, 5.0)
        self.assertEqual([r.code for r in rejections], [RejectionCode.BELOW_MIN_NOTIONAL])


class TestLossMetrics(unittest.TestCase):
    def test_daily_loss_pct(self) -> None:
        self.assertEqual(daily_loss_pct(10000, 10000), 0.0)
        self.assertEqual(daily_loss_pct(10500, 10000), 0.0)
        self.assertAlmostEqual(daily_loss_pct(9700, 10000), 3.0)
        self.assertEqual(daily_loss_pct(100, 0), 0.0)

    def test_drawdown_pct(self) -> None:
        self.assertEqual(drawdown_pct(10000, 10000), 0.0)
        self.assertEqual(drawdown_pct(11000, 10000), 0.0)
        self.assertAlmostEqual(drawdown_pct(9000, 10000), 10.0)
        self.assertEqual(drawdown_pct(100, 0), 0.0)


if __name__ == "__main__":
    unittest.main()
