"""Phase 8 failure-injection drills.

Each drill simulates one failure mode from the hardening checklist and asserts
the same safety outcome:

* the cycle/order/browser flow halts cleanly (kill switch, reconciliation
  halt, guard block or explicit error);
* no ghost order is left at the broker, in the database, or on the platform
  (no submitted/filled order, no duplicate position, no intent journal entry
  when the flow never reached the click);
* an audit record exists: ``audit_log`` rows for the trading pipeline/OMS, and
  the alert sink + intent journal for the browser worker layer (which has no
  database access by design).

No network, no real browser and no real broker is used.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from olamyad_agent.browser.actions import (
    ActionBlockedError,
    ActionRunner,
    ExecutionVerificationError,
    FlowStepError,
    InMemoryIntentJournal,
    INTENT_UNVERIFIED,
)
from olamyad_agent.browser.driver import BrowserDriverError, FakeDriver
from olamyad_agent.browser.selectors import SELECTORS, SelectorHealthError
from olamyad_agent.browser.status import AlertKind, CollectingAlertSink, ConnectionState, ConnectionWatchdog
from olamyad_agent.db.models import (
    AuditLog,
    Candle as CandleRow,
    Feature,
    Fill,
    Order,
    OrderStatus,
    Position,
    Signal as SignalRow,
)
from olamyad_agent.execution.broker import (
    BrokerError,
    InvalidOrderError,
    PaperBroker,
)
from olamyad_agent.execution.oms import OMS, STATUS_BLOCKED, STATUS_REJECTED
from olamyad_agent.execution.modes import set_execution_mode
from olamyad_agent.notifications import FakeNotifier, NotificationKind
from olamyad_agent.risk.kill_switch import engage_kill_switch, is_kill_switch_engaged
from olamyad_agent.signals.engine import SignalEngine
from olamyad_agent.worker.pipeline import (
    HALT_CLOCK_SKEW,
    HALT_DB_ERROR,
    HALT_STALE_DATA,
    run_bar_cycle,
)
from olamyad_agent.data.schemas import Candle, Timeframe
from tests.backtest_helpers import EntrySpec, ScriptParams, ScriptedStrategy, T0
from tests.execution_helpers import (
    SYMBOL,
    candle,
    make_approved_intent,
    make_oms,
)
from tests.support import make_session, make_sqlite_engine
from tests.test_browser_actions import Harness
from tests.test_worker_pipeline import ListProvider, fixture_candles, scripted_strategy

TF = Timeframe.M1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def audit_rows(session) -> list[AuditLog]:
    session.expire_all()
    return list(session.scalars(select(AuditLog).order_by(AuditLog.id.asc())).all())


def audit_actions(session) -> list[str]:
    return [row.action for row in audit_rows(session)]


def find_audit(session, action: str) -> list[AuditLog]:
    return [row for row in audit_rows(session) if row.action == action]


class BrokerOutage(PaperBroker):
    """Paper broker whose configured methods raise a connection error."""

    def __init__(self, *args, fail_on: set[str] | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_on = set(fail_on or {"submit_order"})
        self.calls: list[str] = []

    def _maybe_fail(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail_on:
            raise ConnectionError(f"venue unavailable during {name}")

    def submit_order(self, request):
        self._maybe_fail("submit_order")
        return super().submit_order(request)

    def get_positions(self, open_only: bool = True):
        self._maybe_fail("get_positions")
        return super().get_positions(open_only=open_only)

    def on_candle(self, symbol, candle):
        self._maybe_fail("on_candle")
        return super().on_candle(symbol, candle)

    def cancel_order(self, broker_order_id: str):
        self._maybe_fail("cancel_order")
        return super().cancel_order(broker_order_id)


class VenueRejectingBroker(PaperBroker):
    """Paper broker that rejects every order with a BrokerError subclass."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.submit_attempts = 0

    def submit_order(self, request):
        self.submit_attempts += 1
        raise InvalidOrderError("venue rejected order: market closed")


class KillOnBarEngine(SignalEngine):
    """Signal engine that engages the kill switch mid-cycle after evaluation."""

    def __init__(self, *, session, reason: str = "mid-cycle manual halt", **kwargs):
        super().__init__(**kwargs)
        self._session = session
        self._reason = reason
        self.engaged = False

    def on_bar_close(self, session, venue, symbol, timeframe, strategy, **kwargs):
        result = super().on_bar_close(session, venue, symbol, timeframe, strategy, **kwargs)
        if not self.engaged:
            engage_kill_switch(session, self._reason, actor="user")
            self.engaged = True
        return result


class PipelineDrillCase(unittest.TestCase):
    """Base harness for bar-close pipeline drills."""

    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)
        self.candles = fixture_candles()
        self.notifier = FakeNotifier()
        self.broker = PaperBroker([SYMBOL], initial_balance=10_000.0)
        self.broker.set_price(SYMBOL, 100.0, T0 + timedelta(hours=2))
        self.oms = OMS(self.session, self.broker, notifier=self.notifier)
        self.strategy = scripted_strategy(5)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def run_cycle(
        self,
        *,
        candles=None,
        index: int = 5,
        now: datetime | None = None,
        signal_engine=None,
        commit: bool = False,
        broker=None,
        oms=None,
        max_data_age_bars: float = 2.0,
        max_clock_skew_seconds: float = 0.0,
    ):
        bars = self.candles if candles is None else candles
        provider = ListProvider(bars)
        bar = bars[index]
        if now is None:
            now = bar.ts + timedelta(seconds=TF.seconds)
        return run_bar_cycle(
            self.session,
            provider,
            lambda: now,
            symbol=SYMBOL,
            timeframe=TF,
            strategies=self.strategy,
            broker=broker if broker is not None else self.broker,
            oms=oms if oms is not None else self.oms,
            notifier=self.notifier,
            signal_engine=signal_engine,
            commit=commit,
            max_data_age_bars=max_data_age_bars,
            max_clock_skew_seconds=max_clock_skew_seconds,
        )

    def assert_no_trading_rows(self) -> None:
        self.session.expire_all()
        self.assertEqual(self.session.scalars(select(Order)).all(), [])
        self.assertEqual(self.session.scalars(select(Fill)).all(), [])
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertEqual(self.broker.list_orders(), [])
        self.assertEqual(self.broker.get_positions(open_only=False), [])


# ---------------------------------------------------------------------------
# Drill 1: broker unavailable / raising
# ---------------------------------------------------------------------------

class TestBrokerUnavailable(PipelineDrillCase):
    def _oms_with_outage(self, *, fail_on: set[str]):
        bad = BrokerOutage([SYMBOL], initial_balance=10_000.0, fail_on=fail_on)
        bad.set_price(SYMBOL, 100.0, T0 + timedelta(hours=2))
        oms = OMS(self.session, bad, notifier=self.notifier)
        return bad, oms

    def test_submit_raise_rejects_order_engages_kill_switch_and_audits(self) -> None:
        bad, oms = self._oms_with_outage(fail_on={"submit_order"})
        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=2))
        result = oms.approve(decision.order_id, now=T0 + timedelta(hours=2))

        self.assertEqual(result.status, STATUS_REJECTED)
        self.assertEqual(result.reason, "broker_unavailable")
        order = self.session.get(Order, decision.order_id)
        self.assertEqual(order.status, OrderStatus.REJECTED.value)
        self.assertIsNone(order.broker_order_id)
        # No ghost order / position at the venue or in the DB.
        self.assertEqual(bad.list_orders(), [])
        self.assertEqual(bad.get_positions(open_only=False), [])
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertEqual(self.session.scalars(select(Fill)).all(), [])
        # Kill switch engaged, explicit broker_error audit + order_rejected audit.
        self.assertTrue(is_kill_switch_engaged(self.session))
        actions = audit_actions(self.session)
        self.assertIn("broker_error", actions)
        self.assertIn("order_rejected", actions)
        self.assertIn("engage", actions)
        rejected = [r for r in find_audit(self.session, "order_rejected") if r.reason == "broker_unavailable"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("venue unavailable", rejected[0].payload["detail"])
        kill_events = self.notifier.of_kind(NotificationKind.KILL_SWITCH)
        self.assertEqual(len(kill_events), 1)
        self.assertEqual(kill_events[0].severity, "critical")

        # A follow-up intent cannot sneak through while the switch is engaged.
        _, decision2 = make_approved_intent(self.session, now=T0 + timedelta(hours=3))
        blocked = oms.submit_intent(decision2, now=T0 + timedelta(hours=3))
        self.assertEqual(blocked.status, STATUS_BLOCKED)
        self.assertEqual(blocked.reason, "kill_switch")
        self.assertEqual(bad.list_orders(), [])

        # Retrying the failed approval is terminal, never a second submission.
        retry = oms.approve(decision.order_id, now=T0 + timedelta(hours=3))
        self.assertEqual(retry.status, "already_terminal")
        self.assertEqual(bad.list_orders(), [])

    def test_broker_raise_during_get_positions_halts_before_any_submit(self) -> None:
        set_execution_mode(self.session, "autonomous", explicit=True)
        bad, oms = self._oms_with_outage(fail_on={"get_positions"})
        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=2))
        result = oms.submit_intent(decision, now=T0 + timedelta(hours=2))
        self.assertEqual(result.status, STATUS_REJECTED)
        self.assertEqual(result.reason, "broker_unavailable")
        self.assertEqual(bad.list_orders(), [])
        self.assertEqual(self.session.get(Order, decision.order_id).status, OrderStatus.REJECTED.value)
        self.assertTrue(is_kill_switch_engaged(self.session))
        self.assertIn("broker_error", audit_actions(self.session))

    def test_broker_raise_on_candle_halts_cleanly_and_audits(self) -> None:
        # Open a position first on a healthy broker.
        set_execution_mode(self.session, "autonomous", explicit=True)
        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=2))
        filled = self.oms.submit_intent(decision, now=T0 + timedelta(hours=2))
        self.assertEqual(filled.status, "filled")
        self.assertEqual(len(self.broker.get_positions()), 1)

        # Swap in the outage broker for the next bar.
        bad = BrokerOutage([SYMBOL], initial_balance=10_000.0, fail_on={"on_candle"})
        bad.set_price(SYMBOL, 100.0)
        oms = OMS(self.session, bad, notifier=self.notifier)
        closed = oms.on_candle(SYMBOL, TF, candle(ts=T0 + timedelta(hours=3)))
        self.assertEqual(closed, [])
        self.assertTrue(is_kill_switch_engaged(self.session))
        self.assertIn("broker_error", audit_actions(self.session))
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.KILL_SWITCH)), 1)
        # No ghost order was created by the failed bar processing.
        self.assertEqual(self.session.scalars(select(Order)).all()[0].status, "filled")
        self.assertEqual(len(self.session.scalars(select(Order)).all()), 1)

    def test_broker_unavailable_during_reconciliation_halts_entries(self) -> None:
        bad, oms = self._oms_with_outage(fail_on={"get_positions"})
        report = oms.reconcile(now=T0 + timedelta(hours=2))
        self.assertFalse(report.ok)
        self.assertTrue(report.halted)
        self.assertTrue(oms.reconciliation_halted)
        self.assertIsNotNone(report.alert)
        self.assertIn("broker unavailable during reconciliation", report.mismatches[0])
        rows = find_audit(self.session, "reconciliation_mismatch")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].reason, "broker_unavailable")
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.RECONCILIATION_MISMATCH)), 1)

        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=3))
        blocked = oms.submit_intent(decision, now=T0 + timedelta(hours=3))
        self.assertEqual(blocked.status, STATUS_BLOCKED)
        self.assertEqual(blocked.reason, "reconciliation_halt")
        self.assertEqual(bad.list_orders(), [])


# ---------------------------------------------------------------------------
# Drill 2: broker rejecting order
# ---------------------------------------------------------------------------

class TestBrokerRejectsOrder(PipelineDrillCase):
    def test_broker_rejection_is_terminal_no_ghost_and_audited(self) -> None:
        rejecting = VenueRejectingBroker([SYMBOL], initial_balance=10_000.0)
        rejecting.set_price(SYMBOL, 100.0, T0 + timedelta(hours=2))
        oms = OMS(self.session, rejecting, notifier=self.notifier)
        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=2))
        result = oms.approve(decision.order_id, now=T0 + timedelta(hours=2))

        self.assertEqual(result.status, STATUS_REJECTED)
        self.assertEqual(result.reason, "broker_rejected")
        self.assertEqual(rejecting.submit_attempts, 1)
        self.assertEqual(rejecting.list_orders(), [])
        self.assertEqual(rejecting.get_positions(open_only=False), [])
        order = self.session.get(Order, decision.order_id)
        self.assertEqual(order.status, OrderStatus.REJECTED.value)
        self.assertIsNone(order.broker_order_id)
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertEqual(self.session.scalars(select(Fill)).all(), [])

        rows = [r for r in find_audit(self.session, "order_rejected") if r.reason == "broker_rejected"]
        self.assertEqual(len(rows), 1)
        self.assertIn("market closed", rows[0].payload["detail"])
        events = self.notifier.of_kind(NotificationKind.ORDER_REJECTED)
        self.assertEqual(len(events), 1)
        # Re-approving the rejected order does not retry the venue.
        again = oms.approve(decision.order_id, now=T0 + timedelta(hours=3))
        self.assertEqual(again.status, "already_terminal")
        self.assertEqual(rejecting.submit_attempts, 1)

    def test_broker_rejection_does_not_leave_pending_order_in_pipeline(self) -> None:
        rejecting = VenueRejectingBroker([SYMBOL], initial_balance=10_000.0)
        rejecting.set_price(SYMBOL, 100.0, T0 + timedelta(hours=2))
        oms = OMS(self.session, rejecting, notifier=self.notifier)
        set_execution_mode(self.session, "semi_auto", actor="user")
        self.session.commit()

        # Bar 5 creates the signal; bar 6 triggers it and semi-auto submits.
        self.run_cycle(index=5, broker=rejecting, oms=oms, commit=True)
        result = self.run_cycle(index=6, broker=rejecting, oms=oms, commit=True)

        self.assertEqual(rejecting.submit_attempts, 1)
        self.assertEqual(rejecting.list_orders(), [])
        self.assertEqual(len(result.order_ids), 1)
        order = self.session.get(Order, result.order_ids[0])
        self.assertEqual(order.status, OrderStatus.REJECTED.value)
        self.assertEqual(result.executions[0].reason, "broker_rejected")
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertIn("order_rejected", audit_actions(self.session))

        # Running bar 7 does not resurrect the rejected order.
        self.run_cycle(index=7, broker=rejecting, oms=oms, commit=True)
        self.assertEqual(rejecting.submit_attempts, 1)
        self.assertEqual(rejecting.list_orders(), [])


# ---------------------------------------------------------------------------
# Drill 3: reconciliation mismatch
# ---------------------------------------------------------------------------

class TestReconciliationMismatch(PipelineDrillCase):
    def _filled_position(self, oms: OMS):
        set_execution_mode(self.session, "autonomous", explicit=True)
        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=2))
        result = oms.submit_intent(decision, now=T0 + timedelta(hours=2))
        self.assertEqual(result.status, "filled")
        return result

    def test_missing_broker_position_halts_and_blocks_new_entries(self) -> None:
        self._filled_position(self.oms)
        broker_pos = self.broker.get_positions()[0]
        self.broker.close_position(
            broker_pos.position_id, ts=T0 + timedelta(minutes=90), reason="external_close"
        )

        report = self.oms.reconcile(now=T0 + timedelta(hours=3))
        self.assertFalse(report.ok)
        self.assertTrue(self.oms.reconciliation_halted)
        self.assertTrue(any("missing at broker" in m or "is closed at broker" in m for m in report.mismatches))
        rows = find_audit(self.session, "reconciliation_mismatch")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].payload["halted"])
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.RECONCILIATION_MISMATCH)), 1)

        before_orders = len(self.broker.list_orders())
        _, decision2 = make_approved_intent(self.session, now=T0 + timedelta(hours=4))
        blocked = self.oms.submit_intent(decision2, now=T0 + timedelta(hours=4))
        self.assertEqual(blocked.status, STATUS_BLOCKED)
        self.assertEqual(blocked.reason, "reconciliation_halt")
        self.assertEqual(self.session.get(Order, decision2.order_id).status, OrderStatus.REJECTED.value)
        self.assertEqual(len(self.broker.list_orders()), before_orders)
        self.assertEqual(len(self.broker.get_positions(open_only=True)), 0)
        self.assertIn("order_rejected", audit_actions(self.session))

    def test_untracked_broker_position_halts_without_new_orders(self) -> None:
        from olamyad_agent.execution.broker import BrokerOrderRequest

        self.broker.submit_order(
            BrokerOrderRequest(symbol=SYMBOL, side="buy", quantity=1.0, stop_loss=90.0, take_profit=120.0)
        )
        report = self.oms.reconcile(now=T0 + timedelta(hours=2))
        self.assertFalse(report.ok)
        self.assertTrue(self.oms.reconciliation_halted)
        self.assertTrue(any("not tracked internally" in m for m in report.mismatches))
        self.assertEqual(len(find_audit(self.session, "reconciliation_mismatch")), 1)

        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=3))
        blocked = self.oms.submit_intent(decision, now=T0 + timedelta(hours=3))
        self.assertEqual(blocked.reason, "reconciliation_halt")
        self.assertEqual(len(self.broker.list_orders()), 1)  # only the pre-existing untracked order

    def test_clear_reconciliation_halt_is_audited(self) -> None:
        self._filled_position(self.oms)
        broker_pos = self.broker.get_positions()[0]
        self.broker.close_position(broker_pos.position_id, ts=T0 + timedelta(minutes=90), reason="external")
        self.oms.reconcile(now=T0 + timedelta(hours=3))
        self.oms.clear_reconciliation_halt(reason="reviewed")
        self.assertFalse(self.oms.reconciliation_halted)
        rows = find_audit(self.session, "reconciliation_halt_cleared")
        self.assertEqual(len(rows), 1)


# ---------------------------------------------------------------------------
# Drill 4: kill switch engagement mid-cycle
# ---------------------------------------------------------------------------

class TestKillSwitchMidCycle(PipelineDrillCase):
    def test_kill_switch_engaged_after_evaluation_blocks_order_and_audits(self) -> None:
        # Bar 5 creates the active signal.
        self.run_cycle(index=5, commit=True)
        self.assertEqual(len(self.session.scalars(select(SignalRow)).all()), 1)

        # Bar 6: the signal triggers, but the kill switch is engaged mid-cycle
        # (inside strategy evaluation, before the order-intent step).
        engine = KillOnBarEngine(session=self.session, reason="mid-cycle halt")
        result = self.run_cycle(index=6, signal_engine=engine, commit=True)

        self.assertTrue(engine.engaged)
        self.assertTrue(is_kill_switch_engaged(self.session))
        # Lifecycle transition still recorded, but the risk gate rejected the intent.
        self.assertTrue(any(c.to_status == "triggered" for c in result.lifecycle_changes))
        self.assertEqual(len(result.intents), 1)
        self.assertFalse(result.intents[0].approved)
        self.assertIn("kill_switch", result.intents[0].rejection_codes)
        self.assertEqual(result.order_ids, [])
        self.assertEqual(result.executions, [])
        self.assert_no_trading_rows()
        # No pending order row either: the intent never passed the gate.
        self.assertEqual(self.session.scalars(select(Order)).all(), [])
        actions = audit_actions(self.session)
        self.assertIn("engage", actions)
        self.assertIn("order_intent_rejected", actions)
        rejected = find_audit(self.session, "order_intent_rejected")
        self.assertEqual(len(rejected), 1)
        self.assertIn("kill_switch", rejected[0].reason)
        self.assertTrue(any(e.kind is NotificationKind.RISK_LIMIT_REACHED for e in result.notifications))

        # The kill switch persists: bar 7 also cannot enter.
        result2 = self.run_cycle(index=7, commit=True)
        self.assertEqual(result2.order_ids, [])
        self.assert_no_trading_rows()

    def test_emergency_stop_mid_cycle_cancels_outstanding_and_audits(self) -> None:
        set_execution_mode(self.session, "autonomous", explicit=True)
        # An unfilled limit order rests at the broker.
        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=2))
        order = self.session.get(Order, decision.order_id)
        order.order_type = "limit"
        order.limit_price = 99.0
        self.session.flush()
        submitted = self.oms.submit_intent(decision, now=T0 + timedelta(hours=2))
        self.assertEqual(submitted.status, "submitted")

        cancelled = self.oms.emergency_stop("mid-cycle emergency", now=T0 + timedelta(hours=2, seconds=5))
        self.assertEqual(cancelled, [decision.order_id])
        self.assertEqual(self.session.get(Order, decision.order_id).status, OrderStatus.CANCELLED.value)
        broker_orders = self.broker.list_orders()
        self.assertEqual(len(broker_orders), 1)
        self.assertEqual(broker_orders[0].status.value, "cancelled")
        self.assertEqual(self.broker.get_positions(open_only=False), [])
        actions = audit_actions(self.session)
        self.assertIn("engage", actions)
        self.assertIn("order_cancelled", actions)

    def test_kill_switch_engaged_before_approval_blocks_without_ghost_order(self) -> None:
        _, decision = make_approved_intent(self.session, now=T0 + timedelta(hours=2))
        awaiting = self.oms.submit_intent(decision, now=T0 + timedelta(hours=2))
        self.assertEqual(awaiting.status, "awaiting_approval")
        engage_kill_switch(self.session, "mid-cycle emergency", actor="user")

        blocked = self.oms.approve(decision.order_id, now=T0 + timedelta(hours=2, minutes=1))
        self.assertEqual(blocked.status, STATUS_BLOCKED)
        self.assertEqual(blocked.reason, "kill_switch")
        self.assertEqual(self.session.get(Order, decision.order_id).status, OrderStatus.REJECTED.value)
        self.assertEqual(self.broker.list_orders(), [])
        self.assertEqual(self.broker.get_positions(open_only=False), [])
        self.assertIn("engage", audit_actions(self.session))
        self.assertIn("order_rejected", audit_actions(self.session))


# ---------------------------------------------------------------------------
# Drill 5: DB failure rollback
# ---------------------------------------------------------------------------

class TestDatabaseFailure(PipelineDrillCase):
    def test_db_error_mid_cycle_rolls_back_records_halts_and_audits(self) -> None:
        fired = {"count": 0}

        def fail_when_signal_flushed(session, flush_context, instances):
            if fired["count"] == 0 and any(isinstance(obj, SignalRow) for obj in session.new):
                fired["count"] += 1
                raise OperationalError("flush", {}, Exception("simulated database failure"))

        event.listen(self.session, "before_flush", fail_when_signal_flushed)
        try:
            result = self.run_cycle(index=5, commit=True)
        finally:
            event.remove(self.session, "before_flush", fail_when_signal_flushed)

        self.assertTrue(result.halted)
        self.assertTrue(result.skipped)
        self.assertEqual(result.reason, HALT_DB_ERROR)
        self.assertIn("simulated database failure", result.halt_detail or "")

        # Everything written earlier in the cycle was rolled back: no candles,
        # features, signals, orders, fills or positions survive.
        self.session.expire_all()
        self.assertEqual(self.session.scalars(select(CandleRow)).all(), [])
        self.assertEqual(self.session.scalars(select(Feature)).all(), [])
        self.assertEqual(self.session.scalars(select(SignalRow)).all(), [])
        self.assertEqual(self.session.scalars(select(Order)).all(), [])
        self.assertEqual(self.session.scalars(select(Fill)).all(), [])
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertEqual(self.broker.list_orders(), [])

        # The halt itself is persisted after the rollback: kill switch + audit.
        self.assertTrue(is_kill_switch_engaged(self.session))
        rows = find_audit(self.session, "db_error_halt")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].reason, HALT_DB_ERROR)
        self.assertIn("simulated database failure", rows[0].payload["detail"])
        self.assertIn("engage", audit_actions(self.session))
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.KILL_SWITCH)), 1)

        # Session is usable afterwards and new entries remain halted.
        result2 = self.run_cycle(index=5, commit=True, candles=self.candles[:6])
        self.assertFalse(result2.halted)
        self.assertEqual(result2.order_ids, [])
        self.assertEqual(self.session.scalars(select(Order)).all(), [])


# ---------------------------------------------------------------------------
# Drill 6: stale data feed
# ---------------------------------------------------------------------------

class TestStaleDataFeed(PipelineDrillCase):
    def test_stale_feed_halts_blocks_entries_and_audits(self) -> None:
        bars = self.candles[:6]  # up to bar 5 only
        bar = bars[5]
        stale_now = bar.ts + timedelta(seconds=TF.seconds * 6)  # 6 bars late (> 2-bar limit)
        result = self.run_cycle(candles=bars, index=5, now=stale_now, commit=True)

        self.assertTrue(result.halted)
        self.assertTrue(result.skipped)
        self.assertEqual(result.reason, HALT_STALE_DATA)
        self.assertIn("old", result.halt_detail or "")
        self.assertEqual(result.signals_created, [])
        self.assertEqual(result.order_ids, [])
        self.assert_no_trading_rows()
        self.assertEqual(self.session.scalars(select(SignalRow)).all(), [])
        self.assertTrue(is_kill_switch_engaged(self.session))
        rows = find_audit(self.session, "data_quality_halt")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].reason, HALT_STALE_DATA)
        self.assertEqual(rows[0].category, "data_quality")
        self.assertIn("engage", audit_actions(self.session))
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.KILL_SWITCH)), 1)

    def test_fresh_feed_within_limit_is_processed_normally(self) -> None:
        bars = self.candles[:6]
        bar = bars[5]
        # 1 bar after close: age = 2 bar durations, exactly at the default limit.
        now = bar.ts + timedelta(seconds=TF.seconds * 2)
        result = self.run_cycle(candles=bars, index=5, now=now, commit=True)
        self.assertFalse(result.halted)
        self.assertEqual(len(result.signals_created), 1)
        self.assertFalse(is_kill_switch_engaged(self.session))

    def test_stale_cycle_after_signal_never_orders(self) -> None:
        bars = self.candles[:6]
        stale_now = bars[5].ts + timedelta(seconds=TF.seconds * 6)
        # First attempt halts before any signal/order.
        first = self.run_cycle(candles=bars, index=5, now=stale_now, commit=True)
        self.assertTrue(first.halted)
        # A later attempt while the kill switch is engaged also stays clean.
        second = self.run_cycle(candles=bars, index=5, now=stale_now, commit=True)
        self.assertEqual(second.order_ids, [])
        self.assert_no_trading_rows()


# ---------------------------------------------------------------------------
# Drill 7: clock skew / future timestamp
# ---------------------------------------------------------------------------

class TestClockSkew(PipelineDrillCase):
    def _future_bars(self) -> tuple[list[Candle], datetime]:
        bars = self.candles[:6]
        now = bars[5].ts + timedelta(seconds=TF.seconds)  # bar 5 close
        future = Candle(
            ts=now + timedelta(seconds=30),  # inside the next bar window, ahead of our clock
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=100.0,
        )
        return bars + [future], now

    def test_future_candle_halts_clock_skew_and_audits(self) -> None:
        bars, now = self._future_bars()
        result = self.run_cycle(candles=bars, index=5, now=now, commit=True)

        self.assertTrue(result.halted)
        self.assertTrue(result.skipped)
        self.assertEqual(result.reason, HALT_CLOCK_SKEW)
        self.assertIn("future candle timestamp", result.halt_detail or "")
        self.assertEqual(result.signals_created, [])
        self.assertEqual(result.order_ids, [])
        self.assert_no_trading_rows()
        self.assertEqual(self.session.scalars(select(SignalRow)).all(), [])
        self.assertTrue(is_kill_switch_engaged(self.session))
        rows = find_audit(self.session, "data_quality_halt")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].reason, HALT_CLOCK_SKEW)
        self.assertEqual(len(self.notifier.of_kind(NotificationKind.KILL_SWITCH)), 1)

    def test_large_future_gap_does_not_trip_historical_replay(self) -> None:
        # The normal replay suite feeds future bars at whole-bar offsets; the
        # guard's sub-bar window must leave that behavior untouched.
        result = self.run_cycle(index=5, commit=True)
        self.assertFalse(result.halted)
        self.assertEqual(len(result.signals_created), 1)

    def test_clock_skew_tolerance_allows_small_early_timestamp(self) -> None:
        bars, now = self._future_bars()
        result = self.run_cycle(
            candles=bars, index=5, now=now, commit=True, max_clock_skew_seconds=120.0
        )
        self.assertFalse(result.halted)
        self.assertEqual(len(result.signals_created), 1)
        self.assertFalse(is_kill_switch_engaged(self.session))

    def test_local_clock_ahead_is_caught_as_stale_data(self) -> None:
        # Local clock running ahead makes the feed look old: stale guard halts.
        bars = self.candles[:6]
        now = bars[5].ts + timedelta(minutes=30)
        result = self.run_cycle(candles=bars, index=5, now=now, commit=True)
        self.assertTrue(result.halted)
        self.assertEqual(result.reason, HALT_STALE_DATA)
        self.assertIn("data_quality_halt", audit_actions(self.session))


# ---------------------------------------------------------------------------
# Drill 8: browser driver errors (with alerts)
# ---------------------------------------------------------------------------

class TestBrowserDriverErrors(unittest.TestCase):
    def test_driver_raising_on_query_fails_healthcheck_with_alert(self) -> None:
        h = Harness()
        original_query = h.driver.query

        def broken_query(selector):
            raise BrowserDriverError(f"driver query crashed for {selector}")

        h.driver.query = broken_query
        runner = h.make_runner()
        with self.assertRaises(SelectorHealthError):
            runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-query-crash-01"
            )
        self.assertEqual(h.driver.click_calls, [])
        self.assertEqual(h.fill_calls if hasattr(h, "fill_calls") else h.driver.fill_calls, [])
        self.assertEqual(h.order_clicks, 0)
        self.assertEqual(h.positions, [])
        self.assertEqual(len(h.journal.all_records()), 0)
        alerts = h.sink.of_kind(AlertKind.SELECTOR_HEALTH_FAILED)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].severity, "critical")
        self.assertEqual(alerts[0].payload["flow"], "place_order")
        h.driver.query = original_query

    def test_driver_raising_before_order_click_alerts_and_leaves_no_intent(self) -> None:
        h = Harness()

        def crashing_click(selector, *, timeout_ms=5_000):
            raise BrowserDriverError("driver process crashed during click")

        h.driver.click = crashing_click
        runner = h.make_runner()
        with self.assertRaises(FlowStepError) as ctx:
            runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-driver-crash-1"
            )
        self.assertIn("driver process crashed", str(ctx.exception))
        self.assertEqual(h.order_clicks, 0)
        self.assertEqual(h.positions, [])
        self.assertEqual(len(h.journal.all_records()), 0)
        alerts = h.sink.of_kind(AlertKind.BROWSER_UNRESPONSIVE)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].severity, "critical")
        self.assertEqual(alerts[0].payload["flow"], "place_order")
        self.assertFalse(alerts[0].payload["order_clicked"])

    def test_driver_raising_on_order_click_is_unverified_with_alert(self) -> None:
        h = Harness()
        original_click = h.driver.click

        def failing_order_click(selector, *, timeout_ms=5_000):
            if selector == h.up_selector:
                raise BrowserDriverError("driver crashed on order click")
            return original_click(selector, timeout_ms=timeout_ms)

        h.driver.click = failing_order_click
        runner = h.make_runner()
        with self.assertRaises(ExecutionVerificationError) as ctx:
            runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-order-crash-1"
            )
        self.assertEqual(ctx.exception.intent_id, "intent-order-crash-1")
        self.assertEqual(h.order_clicks, 0)
        self.assertEqual(h.positions, [])
        record = h.journal.get("intent-order-crash-1")
        self.assertEqual(record.status, INTENT_UNVERIFIED)
        self.assertIn("driver crashed on order click", record.detail)
        alerts = h.sink.of_kind(AlertKind.EXECUTION_VERIFICATION_FAILED)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].severity, "critical")
        self.assertEqual(alerts[0].payload["intent_id"], "intent-order-crash-1")

        # A retry re-checks the platform, finds no position, and clicks at most
        # once more; the platform still shows zero positions (no ghost order).
        with self.assertRaises(ExecutionVerificationError):
            runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-order-crash-1"
            )
        self.assertEqual(h.positions, [])
        self.assertEqual(h.order_clicks, 0)

    def test_driver_raising_on_close_query_alerts_and_clicks_nothing(self) -> None:
        h = Harness()
        h.add_position("pos-1")
        original_query = h.driver.query

        def broken_query(selector):
            if "close-position" in selector:
                raise BrowserDriverError("driver crashed on close query")
            return original_query(selector)

        h.driver.query = broken_query
        runner = h.make_runner()
        with self.assertRaises(FlowStepError):
            runner.close_position(position_id="pos-1", intent_id="intent-close-crash1")
        self.assertEqual(h.close_clicks, 0)
        self.assertEqual(len([p for p in h.positions if p["id"] == "pos-1"]), 1)
        self.assertEqual(len(h.journal.all_records()), 0)
        alerts = h.sink.of_kind(AlertKind.BROWSER_UNRESPONSIVE)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].payload["flow"], "close_position")

    def test_watchdog_halt_blocks_place_order_with_alert_and_no_ghost_order(self) -> None:
        h = Harness()
        watchdog = ConnectionWatchdog(
            heartbeat_interval_s=1.0, missed_heartbeats=2, clock=h.clock.now, alert_sink=h.sink
        )
        watchdog.connect(at=h.clock.now())
        h.driver.crash()
        transition = watchdog.evaluate(
            alive=h.driver.health_check().alive,
            now=h.clock.now() + 0.1,
            open_positions=("pos-open-1",),
        )
        self.assertIsNotNone(transition)
        self.assertEqual(watchdog.state, ConnectionState.HALTED)

        runner = h.make_runner(entry_guard=watchdog.require_entries_allowed)
        with self.assertRaises(ActionBlockedError):
            runner.place_order(
                symbol="EUR/USD", direction="up", amount=25, intent_id="intent-after-crash1"
            )
        self.assertEqual(h.order_clicks, 0)
        self.assertEqual(h.positions, [])
        self.assertEqual(len(h.journal.all_records()), 0)
        disconnect = h.sink.of_kind(AlertKind.BROWSER_DISCONNECTED)
        self.assertEqual(len(disconnect), 1)
        self.assertEqual(disconnect[0].severity, "critical")
        self.assertTrue(disconnect[0].payload["new_entries_halted"])
        self.assertEqual(disconnect[0].payload["open_positions"], ["pos-open-1"])
        self.assertEqual(len(h.sink.of_kind(AlertKind.ENTRY_BLOCKED)), 1)


if __name__ == "__main__":
    unittest.main()
