from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.risk.engine import RiskEngine, cooldown_active
from olamyad_agent.risk.models import (
    AccountState,
    Direction,
    OpenPosition,
    OrderRequest,
    RejectionCode,
    RiskLimits,
)

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)


def limits(**overrides) -> RiskLimits:
    base = dict(
        risk_per_trade_pct=0.5,
        max_daily_loss_pct=3.0,
        max_drawdown_pct=10.0,
        max_open_positions=3,
        max_positions_per_symbol=1,
        max_trades_per_day=5,
        min_rr=1.5,
        max_consecutive_losses=3,
        cooldown_minutes=60,
        lot_step=0.001,
        min_notional=10.0,
    )
    base.update(overrides)
    return RiskLimits(**base)


def request(**overrides) -> OrderRequest:
    base = dict(symbol="BTC/USDT", direction=Direction.LONG, entry_price=100.0, stop_loss=98.0, take_profit=105.0)
    base.update(overrides)
    return OrderRequest(**base)


def state(**overrides) -> AccountState:
    base = dict(
        equity=10000.0,
        day_start_equity=10000.0,
        peak_equity=10000.0,
        open_positions=[],
        trades_today=0,
        consecutive_losses=0,
        last_loss_at=None,
        kill_switch_engaged=False,
        now=NOW,
    )
    base.update(overrides)
    return AccountState(**base)


class TestBaseline(unittest.TestCase):
    def test_clean_order_is_approved(self) -> None:
        decision = RiskEngine(limits()).evaluate(request(), state())
        self.assertTrue(decision.approved)
        self.assertEqual(decision.rejections, [])
        self.assertEqual(decision.quantity, 25.0)  # 50 risk / 2 stop distance
        self.assertAlmostEqual(decision.risk_pct_actual, 0.5)
        self.assertAlmostEqual(decision.notional, 2500.0)
        self.assertAlmostEqual(decision.rr, 2.5)

    def test_rejected_order_reports_zero_quantity(self) -> None:
        decision = RiskEngine(limits()).evaluate(request(), state(kill_switch_engaged=True))
        self.assertFalse(decision.approved)
        self.assertEqual(decision.quantity, 0.0)


class TestEveryLimitBlocks(unittest.TestCase):
    """One test per limit: a breach must block the order with its own rejection code."""

    def test_kill_switch_blocks_everything(self) -> None:
        decision = RiskEngine(limits()).evaluate(request(), state(kill_switch_engaged=True))
        self.assertFalse(decision.approved)
        self.assertIn(RejectionCode.KILL_SWITCH, decision.rejection_codes())

    def test_daily_loss_limit_blocks_at_threshold(self) -> None:
        # 3% loss of 10,000 = 300 -> equity 9,700
        engine = RiskEngine(limits(max_daily_loss_pct=3.0))
        blocked = engine.evaluate(request(), state(equity=9700.0, day_start_equity=10000.0))
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.DAILY_LOSS_LIMIT, blocked.rejection_codes())
        # just inside the limit is allowed
        allowed = engine.evaluate(request(), state(equity=9701.0, day_start_equity=10000.0))
        self.assertTrue(allowed.approved)

    def test_max_drawdown_blocks_at_threshold(self) -> None:
        engine = RiskEngine(limits(max_drawdown_pct=10.0))
        # keep day_start_equity equal to equity so only the drawdown limit is exercised
        blocked = engine.evaluate(
            request(), state(equity=9000.0, day_start_equity=9000.0, peak_equity=10000.0)
        )
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.MAX_DRAWDOWN, blocked.rejection_codes())
        allowed = engine.evaluate(
            request(), state(equity=9001.0, day_start_equity=9001.0, peak_equity=10000.0)
        )
        self.assertTrue(allowed.approved)

    def test_max_open_positions_blocks(self) -> None:
        engine = RiskEngine(limits(max_open_positions=2))
        positions = [
            OpenPosition(symbol="ETH/USDT", direction=Direction.LONG, quantity=1),
            OpenPosition(symbol="SOL/USDT", direction=Direction.SHORT, quantity=1),
        ]
        blocked = engine.evaluate(request(), state(open_positions=positions))
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.MAX_OPEN_POSITIONS, blocked.rejection_codes())
        allowed = engine.evaluate(request(), state(open_positions=positions[:1]))
        self.assertTrue(allowed.approved)

    def test_max_positions_per_symbol_blocks(self) -> None:
        engine = RiskEngine(limits(max_positions_per_symbol=1, max_open_positions=5))
        open_btc = [OpenPosition(symbol="BTC/USDT", direction=Direction.LONG, quantity=1)]
        blocked = engine.evaluate(request(symbol="BTC/USDT"), state(open_positions=open_btc))
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.MAX_POSITIONS_PER_SYMBOL, blocked.rejection_codes())
        allowed = engine.evaluate(request(symbol="ETH/USDT"), state(open_positions=open_btc))
        self.assertTrue(allowed.approved)

    def test_max_trades_per_day_blocks(self) -> None:
        engine = RiskEngine(limits(max_trades_per_day=3))
        blocked = engine.evaluate(request(), state(trades_today=3))
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.MAX_TRADES_PER_DAY, blocked.rejection_codes())
        allowed = engine.evaluate(request(), state(trades_today=2))
        self.assertTrue(allowed.approved)

    def test_rr_filter_blocks_below_minimum(self) -> None:
        engine = RiskEngine(limits(min_rr=2.0))
        # entry 100, stop 98 (risk 2), tp 103 -> rr 1.5 < 2.0
        blocked = engine.evaluate(request(take_profit=103.0), state())
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.RR_BELOW_MIN, blocked.rejection_codes())
        self.assertAlmostEqual(blocked.rr, 1.5)
        allowed = engine.evaluate(request(take_profit=104.0), state())  # rr 2.0
        self.assertTrue(allowed.approved)

    def test_rr_uses_first_target_side_validation(self) -> None:
        engine = RiskEngine(limits())
        blocked = engine.evaluate(request(take_profit=95.0), state())  # tp below long entry
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.INVALID_TAKE_PROFIT, blocked.rejection_codes())

    def test_consecutive_loss_cooldown_blocks_then_releases(self) -> None:
        engine = RiskEngine(limits(max_consecutive_losses=3, cooldown_minutes=60))
        fresh_loss = NOW - timedelta(minutes=10)
        blocked = engine.evaluate(
            request(), state(consecutive_losses=3, last_loss_at=fresh_loss)
        )
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.CONSECUTIVE_LOSS_COOLDOWN, blocked.rejection_codes())

        old_loss = NOW - timedelta(minutes=61)
        allowed = engine.evaluate(
            request(), state(consecutive_losses=3, last_loss_at=old_loss)
        )
        self.assertTrue(allowed.approved)

        below_threshold = engine.evaluate(
            request(), state(consecutive_losses=2, last_loss_at=fresh_loss)
        )
        self.assertTrue(below_threshold.approved)

    def test_consecutive_losses_without_timestamp_stays_blocked(self) -> None:
        self.assertTrue(cooldown_active(3, None, NOW, 3, 60))
        self.assertFalse(cooldown_active(2, NOW, NOW, 3, 60))

    def test_risk_per_trade_cap_controls_size(self) -> None:
        # configurable risk %: 1% of 10,000 = 100; stop distance 2 -> 50 units, risk exactly 100
        engine = RiskEngine(limits(risk_per_trade_pct=1.0))
        decision = engine.evaluate(request(), state())
        self.assertTrue(decision.approved)
        self.assertEqual(decision.quantity, 50.0)
        self.assertLessEqual(decision.quantity * 2.0, 100.0 + 1e-9)

    def test_invalid_stop_blocks(self) -> None:
        engine = RiskEngine(limits())
        blocked = engine.evaluate(request(stop_loss=101.0), state())
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.INVALID_STOP, blocked.rejection_codes())

    def test_min_notional_blocks(self) -> None:
        engine = RiskEngine(limits(min_notional=5000.0))  # notional 2500
        blocked = engine.evaluate(request(), state())
        self.assertFalse(blocked.approved)
        self.assertIn(RejectionCode.BELOW_MIN_NOTIONAL, blocked.rejection_codes())

    def test_multiple_breaches_all_reported(self) -> None:
        engine = RiskEngine(limits(max_open_positions=1, max_trades_per_day=1, kill_switch_engaged=True))
        st = state(
            equity=9000.0,
            day_start_equity=10000.0,
            peak_equity=10000.0,
            open_positions=[OpenPosition(symbol="BTC/USDT", direction=Direction.LONG, quantity=1)],
            trades_today=5,
            kill_switch_engaged=True,
        )
        decision = engine.evaluate(request(take_profit=101.0), st)
        codes = set(decision.rejection_codes())
        self.assertFalse(decision.approved)
        for expected in (
            RejectionCode.KILL_SWITCH,
            RejectionCode.DAILY_LOSS_LIMIT,
            RejectionCode.MAX_DRAWDOWN,
            RejectionCode.MAX_OPEN_POSITIONS,
            RejectionCode.MAX_POSITIONS_PER_SYMBOL,
            RejectionCode.MAX_TRADES_PER_DAY,
            RejectionCode.RR_BELOW_MIN,
        ):
            self.assertIn(expected, codes)


if __name__ == "__main__":
    unittest.main()
