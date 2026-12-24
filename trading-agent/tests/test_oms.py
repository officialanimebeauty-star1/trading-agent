from __future__ import annotations

import unittest
from datetime import timedelta

from sqlalchemy import select

from olamyad_agent.db.models import (
    AuditLog,
    EquitySnapshot,
    Fill,
    Order,
    OrderStatus,
    Position,
    PositionStatus,
    Signal as SignalRow,
)
from olamyad_agent.execution.modes import ExecutionMode, set_execution_mode
from olamyad_agent.execution.oms import (
    STATUS_ALREADY_TERMINAL,
    STATUS_AWAITING_APPROVAL,
    STATUS_BLOCKED,
    STATUS_CLOSED,
    STATUS_DUPLICATE,
    STATUS_FILLED,
    STATUS_OVERRIDE_EXPIRED,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
)
from olamyad_agent.notifications import NotificationKind
from olamyad_agent.risk.kill_switch import engage_kill_switch
from olamyad_agent.signals.confidence import (
    estimate_confidence,
    outcomes_from_signals,
    setup_bucket,
)
from olamyad_agent.signals.models import Outcome
from olamyad_agent.signals.order_intent import create_order_intent
from tests.backtest_helpers import T0
from tests.execution_helpers import SYMBOL, candle, make_approved_intent, make_oms
from tests.signal_helpers import make_account_state, persist_signal
from tests.support import make_session

NOW = T0 + timedelta(hours=2)


class _OMSBase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine, self.session, self.broker, self.notifier, self.oms = make_oms()
        self.broker.set_price(SYMBOL, 100.0, NOW)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def _fill(self, *, now=NOW, **intent_kwargs):
        sig, decision = make_approved_intent(self.session, now=now, **intent_kwargs)
        result = self.oms.approve(decision.order_id, now=now)
        self.assertEqual(result.status, STATUS_FILLED)
        return sig, decision, result


class TestManualApprovalAndLifecycle(_OMSBase):
    def test_manual_approval_gates_every_order(self) -> None:
        sig, decision = make_approved_intent(self.session, now=NOW)
        result = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(result.status, STATUS_AWAITING_APPROVAL)
        self.assertEqual(result.reason, "manual_approval_required")
        order = self.session.get(Order, decision.order_id)
        self.assertEqual(order.status, OrderStatus.PENDING.value)
        self.assertEqual(self.broker.list_orders(), [])
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertEqual(self.notifier.of_kind(NotificationKind.ORDER_FILLED), [])

        approved = self.oms.approve(decision.order_id, now=NOW + timedelta(minutes=1))
        self.assertEqual(approved.status, STATUS_FILLED)
        self.assertEqual(approved.order_id, decision.order_id)
        self.assertEqual(approved.broker_order_id, "paper-ord-000001")
        self.assertTrue(approved.position_id is not None)

        order = self.session.get(Order, decision.order_id)
        self.assertEqual(order.status, OrderStatus.FILLED.value)
        self.assertEqual(order.broker_order_id, "paper-ord-000001")
        self.assertEqual(order.mode, ExecutionMode.MANUAL_APPROVAL.value)
        self.assertIsNotNone(order.filled_at)

        position = self.session.get(Position, approved.position_id)
        self.assertEqual(position.status, PositionStatus.OPEN.value)
        self.assertEqual(position.direction, "long")
        self.assertAlmostEqual(position.quantity, 25.0)  # 10000 * 0.5% / 2 stop distance
        self.assertAlmostEqual(position.entry_price, 100.02)
        self.assertAlmostEqual(position.stop_loss, 98.0)
        self.assertAlmostEqual(position.tp1, 105.0)
        self.assertAlmostEqual(position.tp2, 110.0)
        self.assertAlmostEqual(position.tp3, 115.0)

        fills = self.session.scalars(select(Fill)).all()
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].venue_fill_id, "paper-fill-000001")
        self.assertAlmostEqual(fills[0].price, 100.02)
        self.assertAlmostEqual(fills[0].fee, 25.0 * 100.02 * 0.0005)
        self.assertEqual(fills[0].order_id, decision.order_id)

        refreshed = self.session.get(SignalRow, sig.id)
        self.assertEqual(refreshed.status, "executed")

        events = self.notifier.of_kind(NotificationKind.ORDER_FILLED)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["symbol"], SYMBOL)
        self.assertAlmostEqual(events[0].payload["price"], 100.02)

        actions = [row.action for row in self.session.scalars(select(AuditLog)).all()]
        for expected in (
            "order_awaiting_approval",
            "order_approved",
            "order_submitted",
            "order_filled",
            "position_opened",
        ):
            self.assertIn(expected, actions)

        # Submitting the same intent again is idempotent.
        again = self.oms.submit_intent(decision, now=NOW + timedelta(minutes=2))
        self.assertEqual(again.status, STATUS_DUPLICATE)
        self.assertEqual(len(self.broker.list_orders()), 1)
        again_approve = self.oms.approve(decision.order_id, now=NOW + timedelta(minutes=3))
        self.assertEqual(again_approve.status, STATUS_DUPLICATE)

    def test_stop_hit_closes_position_records_pnl_equity_and_loss_outcome(self) -> None:
        sig, decision, result = self._fill()
        bar = candle(ts=T0 + timedelta(hours=3), open_=99.0, high=100.0, low=97.0, close=98.5)
        closed = self.oms.on_candle(SYMBOL, "1h", bar)
        self.assertEqual(len(closed), 1)
        outcome = closed[0]
        self.assertEqual(outcome.reason, "stop")
        self.assertEqual(outcome.outcome, Outcome.LOSS)

        position = self.session.get(Position, result.position_id)
        self.assertEqual(position.status, PositionStatus.CLOSED.value)
        self.assertEqual(position.direction, "long")
        self.assertAlmostEqual(position.exit_price, 97.9804)
        broker_pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(broker_pos.status, PositionStatus.CLOSED)
        self.assertAlmostEqual(position.realized_pnl, broker_pos.realized_pnl)
        self.assertLess(position.realized_pnl, 0)
        # exact per-unit math from PaperBroker scaled by quantity 25
        self.assertAlmostEqual(position.realized_pnl, -2.1386002 * 25.0)

        fills = self.session.scalars(select(Fill)).all()
        self.assertEqual(len(fills), 2)
        self.assertEqual(len({f.venue_fill_id for f in fills}), 2)

        snapshot = self.session.scalars(select(EquitySnapshot)).one()
        self.assertEqual(snapshot.source, "paper")
        balance = self.broker.get_balance()
        self.assertAlmostEqual(snapshot.equity, balance.equity)
        self.assertAlmostEqual(snapshot.balance, balance.balance)
        self.assertAlmostEqual(snapshot.realized_pnl_day, position.realized_pnl)
        self.assertAlmostEqual(snapshot.unrealized_pnl, 0.0)

        signal_row = self.session.get(SignalRow, sig.id)
        self.assertEqual(signal_row.rationale["outcome"], "loss")

        events = self.notifier.of_kind(NotificationKind.POSITION_CLOSED)
        self.assertEqual(len(events), 1)
        self.assertAlmostEqual(events[0].payload["realized_pnl"], position.realized_pnl)
        actions = [row.action for row in self.session.scalars(select(AuditLog)).all()]
        self.assertIn("position_closed", actions)
        self.assertIn("position_exit_fill", actions)

    def test_partial_tps_then_close_win_and_confidence_sample_updates(self) -> None:
        sig, decision, result = self._fill()
        bar1 = candle(ts=T0 + timedelta(hours=3), open_=101.0, high=106.0, low=99.0, close=105.0)
        closed_mid = self.oms.on_candle(SYMBOL, "1h", bar1)
        self.assertEqual(closed_mid, [])
        position = self.session.get(Position, result.position_id)
        self.assertEqual(position.status, PositionStatus.OPEN.value)
        broker_pos = self.broker.get_positions()[0]
        self.assertAlmostEqual(broker_pos.remaining, 15.0)  # 25 * (1 - 0.4)
        fills = self.session.scalars(select(Fill)).all()
        self.assertEqual(len(fills), 2)  # entry + tp1
        self.assertEqual(self.session.scalars(select(EquitySnapshot)).all(), [])

        bar2 = candle(ts=T0 + timedelta(hours=4), open_=105.0, high=116.0, low=104.0, close=115.0)
        closed = self.oms.on_candle(SYMBOL, "1h", bar2)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].outcome, Outcome.WIN)
        position = self.session.get(Position, result.position_id)
        self.assertEqual(position.status, PositionStatus.CLOSED.value)
        broker_pos = self.broker.get_positions(open_only=False)[0]
        self.assertAlmostEqual(position.realized_pnl, broker_pos.realized_pnl)
        self.assertAlmostEqual(position.realized_pnl, 9.40809 * 25.0)
        self.assertGreater(position.realized_pnl, 0)

        snapshot = self.session.scalars(select(EquitySnapshot)).one()
        self.assertAlmostEqual(snapshot.equity, self.broker.get_balance().equity)
        self.assertAlmostEqual(snapshot.realized_pnl_day, position.realized_pnl)
        fills = self.session.scalars(select(Fill)).all()
        self.assertEqual(len(fills), 4)  # entry + tp1 + tp2 + tp3

        rationale = self.session.get(SignalRow, sig.id).rationale
        self.assertEqual(rationale["outcome"], "win")
        bucket = rationale["setup_bucket"]
        records = outcomes_from_signals(self.session)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].outcome, Outcome.WIN)
        est = estimate_confidence(records, "trend_pullback", bucket, min_sample=1)
        self.assertTrue(est.sufficient)
        self.assertEqual(est.sample_size, 1)
        self.assertAlmostEqual(est.confidence, 1.0)

        # A second, losing trade moves the sample to 2 and win rate to 0.5.
        self.broker.set_price(SYMBOL, 100.0, T0 + timedelta(hours=5))
        sig2, decision2 = make_approved_intent(self.session, now=T0 + timedelta(hours=5))
        res2 = self.oms.approve(decision2.order_id, now=T0 + timedelta(hours=5))
        self.assertEqual(res2.status, STATUS_FILLED)
        stop_bar = candle(ts=T0 + timedelta(hours=6), open_=99.0, high=100.0, low=97.0, close=98.0)
        self.oms.on_candle(SYMBOL, "1h", stop_bar)
        self.assertEqual(self.session.get(SignalRow, sig2.id).rationale["outcome"], "loss")
        records = outcomes_from_signals(self.session)
        self.assertEqual(len(records), 2)
        est2 = estimate_confidence(records, "trend_pullback", bucket, min_sample=2)
        self.assertTrue(est2.sufficient)
        self.assertEqual(est2.sample_size, 2)
        self.assertAlmostEqual(est2.confidence, 0.5)

    def test_invalidation_closes_position_at_market(self) -> None:
        sig, decision, result = self._fill(
            stop_loss=90.0, invalidation=97.0, tp1=116.0, tp2=121.0, tp3=126.0
        )
        bar = candle(ts=T0 + timedelta(hours=3), open_=100.0, high=101.0, low=96.0, close=96.5)
        closed = self.oms.on_candle(SYMBOL, "1h", bar)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].reason, "invalidated")
        self.assertEqual(closed[0].outcome, Outcome.LOSS)
        position = self.session.get(Position, result.position_id)
        self.assertEqual(position.status, PositionStatus.CLOSED.value)
        broker_pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(broker_pos.close_reason, "invalidated")
        self.assertAlmostEqual(position.exit_price, 96.5 * 0.9998)
        self.assertAlmostEqual(position.realized_pnl, broker_pos.realized_pnl)
        self.assertEqual(self.session.get(SignalRow, sig.id).rationale["outcome"], "loss")

    def test_expiry_closes_position_and_records_expired_outcome(self) -> None:
        expires_at = T0 + timedelta(hours=3)
        sig, decision, result = self._fill(expires_at=expires_at)
        bar = candle(ts=T0 + timedelta(hours=2), open_=100.0, high=101.0, low=99.5, close=100.5)
        closed = self.oms.on_candle(SYMBOL, "1h", bar)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].reason, "expired")
        self.assertEqual(closed[0].outcome, Outcome.EXPIRED)
        position = self.session.get(Position, result.position_id)
        self.assertEqual(position.status, PositionStatus.CLOSED.value)
        broker_pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(broker_pos.close_reason, "expired")
        self.assertEqual(self.session.get(SignalRow, sig.id).rationale["outcome"], "expired")
        # expired outcomes carry no win/loss information
        records = outcomes_from_signals(self.session)
        self.assertEqual(records[0].outcome, Outcome.EXPIRED)

    def test_broker_rejection_marks_order_rejected(self) -> None:
        # no price at broker for this symbol -> broker rejects
        self.broker._last_price.clear()
        sig, decision = make_approved_intent(self.session, now=NOW)
        result = self.oms.approve(decision.order_id, now=NOW)
        self.assertEqual(result.status, STATUS_REJECTED)
        self.assertEqual(result.reason, "broker_rejected")
        order = self.session.get(Order, decision.order_id)
        self.assertEqual(order.status, OrderStatus.REJECTED.value)
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.ORDER_REJECTED)), 1)


class TestDuplicatesAndConflicts(_OMSBase):
    def test_duplicate_position_blocked(self) -> None:
        set_execution_mode(self.session, "autonomous", explicit=True)
        _, decision = make_approved_intent(self.session, now=NOW)
        first = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(first.status, STATUS_FILLED)

        _, decision2 = make_approved_intent(self.session, now=NOW)
        second = self.oms.submit_intent(decision2, now=NOW)
        self.assertEqual(second.status, STATUS_REJECTED)
        self.assertEqual(second.reason, "duplicate_position")
        self.assertEqual(self.session.get(Order, decision2.order_id).status, OrderStatus.REJECTED.value)
        self.assertEqual(len(self.broker.list_orders()), 1)

    def test_conflicting_active_order_blocked(self) -> None:
        set_execution_mode(self.session, "autonomous", explicit=True)
        _, decision = make_approved_intent(self.session, now=NOW)
        order = self.session.get(Order, decision.order_id)
        order.order_type = "limit"
        order.limit_price = 99.0
        self.session.flush()
        first = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(first.status, STATUS_SUBMITTED)
        self.assertEqual(self.session.get(Order, decision.order_id).status, OrderStatus.SUBMITTED.value)

        _, decision2 = make_approved_intent(self.session, now=NOW)
        second = self.oms.submit_intent(decision2, now=NOW)
        self.assertEqual(second.status, STATUS_REJECTED)
        self.assertEqual(second.reason, "conflicting_active_order")

    def test_double_submit_is_idempotent(self) -> None:
        set_execution_mode(self.session, "autonomous", explicit=True)
        _, decision = make_approved_intent(self.session, now=NOW)
        first = self.oms.submit_intent(decision, now=NOW)
        second = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(first.status, STATUS_FILLED)
        self.assertEqual(second.status, STATUS_DUPLICATE)
        self.assertEqual(len(self.broker.list_orders()), 1)
        self.assertEqual(len(self.session.scalars(select(Position)).all()), 1)


class TestOperatingModesOMS(_OMSBase):
    def test_semi_auto_submits_automatically_and_allows_override_window(self) -> None:
        set_execution_mode(self.session, "semi_auto")
        _, decision = make_approved_intent(self.session, now=NOW)
        result = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(result.status, STATUS_FILLED)
        self.assertIsNotNone(result.override_deadline)
        self.assertEqual(result.override_deadline, NOW + timedelta(seconds=60))

        override = self.oms.override_order(decision.order_id, now=NOW + timedelta(seconds=30))
        self.assertEqual(override.status, STATUS_CLOSED)
        self.assertEqual(override.reason, "manual_override")
        position = self.session.get(Position, result.position_id)
        self.assertEqual(position.status, PositionStatus.CLOSED.value)
        broker_pos = self.broker.get_positions(open_only=False)[0]
        self.assertEqual(broker_pos.close_reason, "manual_override")
        self.assertAlmostEqual(position.realized_pnl, broker_pos.realized_pnl)
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.POSITION_CLOSED)), 1)
        actions = [row.action for row in self.session.scalars(select(AuditLog)).all()]
        self.assertIn("manual_override", actions)

    def test_semi_auto_override_window_expires(self) -> None:
        set_execution_mode(self.session, "semi_auto")
        _, decision = make_approved_intent(self.session, now=NOW)
        result = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(result.status, STATUS_FILLED)
        late = self.oms.override_order(decision.order_id, now=NOW + timedelta(seconds=61))
        self.assertEqual(late.status, STATUS_OVERRIDE_EXPIRED)
        position = self.session.get(Position, result.position_id)
        self.assertEqual(position.status, PositionStatus.OPEN.value)

    def test_autonomous_submits_without_approval(self) -> None:
        set_execution_mode(self.session, "autonomous", explicit=True)
        _, decision = make_approved_intent(self.session, now=NOW)
        result = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(result.status, STATUS_FILLED)
        self.assertIsNone(result.override_deadline)
        self.assertEqual(
            [row.action for row in self.session.scalars(select(AuditLog)).all()].count("order_approved"),
            0,
        )
        # Order mode is recorded on the row.
        self.assertEqual(self.session.get(Order, decision.order_id).mode, "autonomous")


class TestKillSwitchOMS(_OMSBase):
    def test_kill_switch_blocks_new_entries_and_approvals(self) -> None:
        sig_a, decision_a = make_approved_intent(self.session, now=NOW)
        awaiting = self.oms.submit_intent(decision_a, now=NOW)
        self.assertEqual(awaiting.status, STATUS_AWAITING_APPROVAL)

        engage_kill_switch(self.session, "manual emergency stop")
        blocked = self.oms.approve(decision_a.order_id, now=NOW + timedelta(minutes=1))
        self.assertEqual(blocked.status, STATUS_BLOCKED)
        self.assertEqual(blocked.reason, "kill_switch")
        self.assertEqual(self.session.get(Order, decision_a.order_id).status, OrderStatus.REJECTED.value)
        self.assertEqual(self.broker.list_orders(), [])
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.KILL_SWITCH)), 1)

        _, decision_b = make_approved_intent(self.session, now=NOW)
        blocked_submit = self.oms.submit_intent(decision_b, now=NOW)
        self.assertEqual(blocked_submit.status, STATUS_BLOCKED)
        self.assertEqual(blocked_submit.reason, "kill_switch")
        self.assertEqual(self.broker.list_orders(), [])

    def test_emergency_stop_cancels_outstanding_orders_and_notifies(self) -> None:
        set_execution_mode(self.session, "autonomous", explicit=True)
        # An unfilled limit order rests at the broker.
        _, decision = make_approved_intent(self.session, now=NOW)
        order = self.session.get(Order, decision.order_id)
        order.order_type = "limit"
        order.limit_price = 99.0
        self.session.flush()
        submitted = self.oms.submit_intent(decision, now=NOW)
        self.assertEqual(submitted.status, STATUS_SUBMITTED)
        self.assertEqual(self.session.get(Order, decision.order_id).status, OrderStatus.SUBMITTED.value)

        cancelled = self.oms.emergency_stop("market chaos", now=NOW + timedelta(seconds=5))
        self.assertEqual(cancelled, [decision.order_id])
        self.assertEqual(self.session.get(Order, decision.order_id).status, OrderStatus.CANCELLED.value)
        broker_orders = self.broker.list_orders()
        self.assertEqual(len(broker_orders), 1)
        self.assertEqual(broker_orders[0].status, OrderStatus.CANCELLED)

        events = self.notifier.of_kind(NotificationKind.KILL_SWITCH)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], "market chaos")
        self.assertEqual(events[0].severity, "critical")
        actions = [row.action for row in self.session.scalars(select(AuditLog)).all()]
        self.assertIn("engage", actions)
        self.assertIn("order_cancelled", actions)


class TestReconciliation(_OMSBase):
    def test_reconcile_ok_after_normal_fill(self) -> None:
        self._fill()
        report = self.oms.reconcile(now=NOW + timedelta(minutes=1))
        self.assertTrue(report.ok)
        self.assertEqual(report.mismatches, ())
        self.assertIsNone(report.alert)
        self.assertFalse(self.oms.reconciliation_halted)

    def test_reconcile_detects_missing_broker_position_and_halts(self) -> None:
        sig, decision, result = self._fill()
        broker_pos = self.broker.get_positions()[0]
        # Close at broker behind the OMS's back.
        self.broker.close_position(broker_pos.position_id, ts=NOW + timedelta(minutes=1), reason="external")

        report = self.oms.reconcile(now=NOW + timedelta(minutes=2))
        self.assertFalse(report.ok)
        self.assertTrue(report.halted)
        self.assertTrue(self.oms.reconciliation_halted)
        self.assertIsNotNone(report.alert)
        self.assertEqual(report.alert.kind, "reconciliation_mismatch")
        self.assertTrue(any("missing at broker" in m or "is closed at broker" in m for m in report.mismatches))
        events = self.notifier.of_kind(NotificationKind.RECONCILIATION_MISMATCH)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].severity, "critical")

        # New entries are halted.
        _, decision2 = make_approved_intent(self.session, now=NOW + timedelta(minutes=3))
        blocked = self.oms.submit_intent(decision2, now=NOW + timedelta(minutes=3))
        self.assertEqual(blocked.status, STATUS_BLOCKED)
        self.assertEqual(blocked.reason, "reconciliation_halt")
        self.assertEqual(self.session.get(Order, decision2.order_id).status, OrderStatus.REJECTED.value)

        self.oms.clear_reconciliation_halt(reason="reviewed")
        self.assertFalse(self.oms.reconciliation_halted)

    def test_reconcile_detects_untracked_broker_position(self) -> None:
        from olamyad_agent.execution.broker import BrokerOrderRequest

        self.broker.submit_order(
            BrokerOrderRequest(symbol=SYMBOL, side="buy", quantity=1.0, stop_loss=90.0, take_profit=120.0)
        )
        report = self.oms.reconcile(now=NOW)
        self.assertFalse(report.ok)
        self.assertTrue(self.oms.reconciliation_halted)
        self.assertTrue(any("not tracked internally" in m for m in report.mismatches))

    def test_reconcile_detects_quantity_mismatch(self) -> None:
        self._fill()
        # Manually mark part of the position closed at broker without OMS fills.
        broker_pos = self.broker.get_positions()[0]
        self.broker.close_position(broker_pos.position_id, ts=NOW, price=100.0, reason="external")
        report = self.oms.reconcile(now=NOW + timedelta(minutes=1))
        self.assertFalse(report.ok)
        self.assertTrue(any("closed at broker" in m or "quantity mismatch" in m for m in report.mismatches))


class TestNotifications(_OMSBase):
    def test_new_signal_notification(self) -> None:
        sig = persist_signal(
            self.session,
            symbol=SYMBOL,
            direction="long",
            entry_price=100.0,
            stop_loss=98.0,
            tp1=105.0,
            status="active",
            rationale={
                "strategy_id": "trend_pullback",
                "setup_bucket": "trend_pullback|long|1h|trending_up",
            },
        )
        event = self.oms.announce_new_signal(sig, ts=NOW)
        self.assertIsNotNone(event)
        self.assertEqual(event.kind, NotificationKind.NEW_SIGNAL)
        self.assertEqual(event.payload["symbol"], SYMBOL)
        self.assertEqual(event.payload["setup_bucket"], "trend_pullback|long|1h|trending_up")
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.NEW_SIGNAL)), 1)

    def test_risk_rejection_notification(self) -> None:
        sig = persist_signal(self.session, symbol=SYMBOL, status="active")
        decision = create_order_intent(
            self.session, sig, make_account_state(now=NOW), now=NOW
        )
        self.assertFalse(decision.approved)
        event = self.oms.record_risk_rejection(decision, ts=NOW)
        self.assertEqual(event.kind, NotificationKind.RISK_LIMIT_REACHED)
        self.assertEqual(event.payload["primary_code"], decision.primary_code)
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.RISK_LIMIT_REACHED)), 1)
        actions = [row.action for row in self.session.scalars(select(AuditLog)).all()]
        self.assertIn("risk_limit_reached", actions)


if __name__ == "__main__":
    unittest.main()
