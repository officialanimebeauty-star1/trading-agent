from __future__ import annotations

import unittest
from datetime import timedelta

from sqlalchemy import select

from olamyad_agent.data.schemas import Candle
from olamyad_agent.db.models import (
    AuditLog,
    EquitySnapshot,
    Fill,
    Order,
    Position,
    PositionStatus,
    Signal as SignalRow,
)
from olamyad_agent.execution.broker import PaperBroker
from olamyad_agent.execution.oms import OMS
from olamyad_agent.execution.modes import ExecutionMode, get_execution_mode
from olamyad_agent.notifications import (
    FakeNotifier,
    NotificationConfigError,
    NotificationEvent,
    NotificationKind,
    TelegramNotifier,
)
from olamyad_agent.risk.models import Direction
from olamyad_agent.signals import SignalEngine, create_order_intent, process_bar
from olamyad_agent.signals.confidence import confidence_from_session, outcomes_from_signals
from olamyad_agent.signals.models import Outcome
from tests.backtest_helpers import (
    EntrySpec,
    ScriptParams,
    ScriptedStrategy,
    T0,
    make_candles,
    make_snapshot,
    make_structure,
)
from tests.signal_helpers import make_account_state
from tests.support import make_session, make_sqlite_engine

SYMBOL = "BTC/USDT"


def _build_signal(session):
    """bars -> scripted decision at bar 0 -> persisted signal -> triggered by bar 1."""
    strategy = ScriptedStrategy(
        [
            EntrySpec(
                index=0,
                direction=Direction.LONG,
                reference_price=100.0,
                stop_loss=98.0,
                entry_low=99.0,
                entry_high=101.0,
            )
        ],
        params=ScriptParams(tp1_rr=2.0, tp2_rr=4.0, tp3_rr=6.0, valid_bars=24),
    )
    candles = make_candles([(100.0, 101.0, 99.0, 100.0)])
    decision_time = T0 + timedelta(hours=1)
    snapshot = make_snapshot(0, decision_time, {}, make_structure(0), symbol=SYMBOL, timeframe="1h")
    decision = strategy.evaluate(candles, snapshot)
    engine = SignalEngine(min_sample=1)
    ingest = engine.ingest_decision(session, decision)
    assert ingest.is_new, ingest.status
    signal = ingest.signal
    assert signal.status == "active"

    trigger_bar = Candle(
        ts=T0 + timedelta(hours=1),
        open=100.0,
        high=101.5,
        low=99.0,
        close=100.5,
        volume=100.0,
    )
    changes = process_bar(session, SYMBOL, "1h", trigger_bar)
    assert any(c.to_status == "triggered" for c in changes)
    return signal, candles[0], trigger_bar


def _e2e_session():
    engine = make_sqlite_engine()
    session = make_session(engine)
    broker = PaperBroker([SYMBOL], initial_balance=10_000.0)
    notifier = FakeNotifier()
    oms = OMS(session, broker, notifier=notifier)
    broker.set_price(SYMBOL, 100.0, T0 + timedelta(hours=2))
    return engine, session, broker, notifier, oms


class TestEndToEndPaperLifecycle(unittest.TestCase):
    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_bars_signal_intent_manual_approve_fill_tp_close_equity_outcome(self) -> None:
        self.engine, self.session, self.broker, self.notifier, self.oms = _e2e_session()
        signal, _, _ = _build_signal(self.session)
        # default mode is manual approval (no mode row was created yet)
        self.assertEqual(get_execution_mode(self.session), ExecutionMode.MANUAL_APPROVAL)

        now = T0 + timedelta(hours=2)
        account_state = make_account_state(equity=10_000.0, day_start_equity=10_000.0, peak_equity=10_000.0, now=now)
        decision = create_order_intent(self.session, signal, account_state, now=now)
        self.assertTrue(decision.approved, decision.rejection_codes)
        self.assertAlmostEqual(decision.entry_price, 100.0)  # trigger bar opened inside zone [99, 101]
        order_id = decision.order_id

        # flip back: broker price feed is at 100.0 mid for the fill
        pending = self.oms.submit_intent(decision, now=now)
        self.assertEqual(pending.status, "awaiting_approval")
        self.assertEqual(self.session.get(Order, order_id).status, "pending")
        self.assertEqual(self.broker.list_orders(), [])

        approved = self.oms.approve(order_id, now=now)
        self.assertEqual(approved.status, "filled")
        position = self.session.get(Position, approved.position_id)
        self.assertEqual(position.status, PositionStatus.OPEN.value)
        self.assertAlmostEqual(position.entry_price, 100.02)

        # bar 1 hits TP1 (104) only: partial fill, position stays open
        bar1 = Candle(
            ts=T0 + timedelta(hours=2),
            open=100.0,
            high=104.5,
            low=99.5,
            close=104.0,
            volume=100.0,
        )
        self.assertEqual(self.oms.on_candle(SYMBOL, "1h", bar1), [])
        self.assertEqual(self.session.get(Position, approved.position_id).status, PositionStatus.OPEN.value)
        self.assertAlmostEqual(self.broker.get_positions()[0].remaining, 15.0)

        # bar 2 hits TP2 (108) and TP3 (112): position closed
        bar2 = Candle(
            ts=T0 + timedelta(hours=3),
            open=104.0,
            high=113.0,
            low=103.0,
            close=112.0,
            volume=100.0,
        )
        closed = self.oms.on_candle(SYMBOL, "1h", bar2)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].outcome, Outcome.WIN)
        self.assertEqual(closed[0].reason, "tp3")

        # final records
        self.session.refresh(signal)
        self.assertEqual(signal.status, "executed")
        self.assertEqual(signal.rationale["outcome"], "win")
        order = self.session.get(Order, order_id)
        self.assertEqual(order.status, "filled")
        position = self.session.get(Position, approved.position_id)
        self.assertEqual(position.status, PositionStatus.CLOSED.value)
        broker_position = self.broker.get_positions(open_only=False)[0]
        self.assertAlmostEqual(position.realized_pnl, broker_position.realized_pnl)
        self.assertGreater(position.realized_pnl, 0)

        fills = self.session.scalars(select(Fill).order_by(Fill.id)).all()
        self.assertEqual(len(fills), 4)
        self.assertEqual(fills[0].venue_fill_id, "paper-fill-000001")

        snapshot = self.session.scalars(select(EquitySnapshot)).one()
        self.assertAlmostEqual(snapshot.equity, self.broker.get_balance().equity)
        self.assertAlmostEqual(snapshot.equity, 10_000.0 + position.realized_pnl)
        self.assertAlmostEqual(snapshot.realized_pnl_day, position.realized_pnl)

        records = outcomes_from_signals(self.session)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].outcome, Outcome.WIN)
        confidence = confidence_from_session(
            self.session, "scripted", records[0].setup_bucket, min_sample=1
        )
        self.assertTrue(confidence.sufficient)
        self.assertEqual(confidence.sample_size, 1)
        self.assertAlmostEqual(confidence.confidence, 1.0)

        kinds = [event.kind for event in self.notifier.events]
        self.assertIn(NotificationKind.ORDER_FILLED, kinds)
        self.assertIn(NotificationKind.POSITION_CLOSED, kinds)
        actions = {row.action for row in self.session.scalars(select(AuditLog)).all()}
        for expected in (
            "order_intent_approved",
            "signal_active",
            "signal_triggered",
            "signal_executed",
            "order_awaiting_approval",
            "order_approved",
            "order_submitted",
            "order_filled",
            "position_opened",
            "position_exit_fill",
            "position_closed",
            "signal_outcome_recorded",
        ):
            self.assertIn(expected, actions)

        report = self.oms.reconcile(now=T0 + timedelta(hours=5))
        self.assertTrue(report.ok, report.mismatches)

    def test_e2e_stop_loss_loss_path(self) -> None:
        self.engine, self.session, self.broker, self.notifier, self.oms = _e2e_session()
        signal, _, _ = _build_signal(self.session)
        now = T0 + timedelta(hours=2)
        account_state = make_account_state(equity=10_000.0, day_start_equity=10_000.0, peak_equity=10_000.0, now=now)
        decision = create_order_intent(self.session, signal, account_state, now=now)
        self.assertTrue(decision.approved)
        self.oms.submit_intent(decision, now=now)
        approved = self.oms.approve(decision.order_id, now=now)
        self.assertEqual(approved.status, "filled")

        stop_bar = Candle(
            ts=T0 + timedelta(hours=2),
            open=99.0,
            high=100.0,
            low=97.0,
            close=98.0,
            volume=100.0,
        )
        closed = self.oms.on_candle(SYMBOL, "1h", stop_bar)
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0].reason, "stop")
        self.assertEqual(closed[0].outcome, Outcome.LOSS)
        position = self.session.get(Position, approved.position_id)
        self.assertLess(position.realized_pnl, 0)
        snapshot = self.session.scalars(select(EquitySnapshot)).one()
        self.assertLess(snapshot.equity, 10_000.0)
        self.assertAlmostEqual(snapshot.equity, 10_000.0 + position.realized_pnl)
        self.assertEqual(self.session.get(SignalRow, signal.id).rationale["outcome"], "loss")


class TestTelegramStub(unittest.TestCase):
    def test_stub_reads_env_and_formats_without_network(self) -> None:
        notifier = TelegramNotifier.from_env(
            {"TELEGRAM_BOT_TOKEN": "token123", "TELEGRAM_CHAT_ID": "4242"}
        )
        self.assertEqual(notifier._url(), "https://api.telegram.org/bottoken123/sendMessage")
        event = NotificationEvent(kind=NotificationKind.NEW_SIGNAL, message="BTC/USDT long")
        payload = notifier.build_payload(event)
        self.assertEqual(payload["chat_id"], "4242")
        self.assertIn("new_signal", payload["text"])
        self.assertIn("BTC/USDT long", payload["text"])

    def test_stub_without_env_raises_config_error_before_any_call(self) -> None:
        notifier = TelegramNotifier.from_env({})
        with self.assertRaises(NotificationConfigError):
            notifier.build_payload(NotificationEvent(kind=NotificationKind.KILL_SWITCH, message="x"))
        with self.assertRaises(NotificationConfigError):
            notifier._url()


if __name__ == "__main__":
    unittest.main()
