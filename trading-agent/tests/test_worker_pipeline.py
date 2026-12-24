from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from olamyad_agent.api import controls
from olamyad_agent.api.events import (
    EVENT_FILL,
    EVENT_NEW_SIGNAL,
    EventBus,
)
from olamyad_agent.data.schemas import Candle, Timeframe
from olamyad_agent.db.models import (
    AuditLog,
    Feature,
    Fill,
    Order,
    Position,
    PositionStatus,
    Signal as SignalRow,
)
from olamyad_agent.execution.broker import PaperBroker
from olamyad_agent.execution.modes import set_execution_mode
from olamyad_agent.execution.oms import OMS
from olamyad_agent.notifications import FakeNotifier, NotificationKind
from olamyad_agent.risk.models import Direction
from olamyad_agent.worker.main import build_worker, default_strategies
from olamyad_agent.worker.pipeline import (
    BufferedCandleProvider,
    BarCycleResult,
    build_account_state,
    is_bar_processed,
    run_bar_cycle,
    run_paper_stream,
)
from tests.backtest_helpers import EntrySpec, ScriptParams, ScriptedStrategy
from tests.support import load_candle_rows, make_session, make_sqlite_engine

SYMBOL = "BTC/USDT"
TF = Timeframe.M1


def fixture_candles() -> list[Candle]:
    rows = load_candle_rows()
    return [
        Candle(
            ts=datetime.fromtimestamp(row[0] / 1000.0, tz=timezone.utc),
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
        )
        for row in rows
    ]


class ListProvider:
    venue = "paper"

    def __init__(self, candles: list[Candle]) -> None:
        self.candles = list(candles)
        self.calls: list[dict] = []

    def fetch_candles(self, symbol: str, timeframe, since=None, limit: int = 500):
        self.calls.append({"symbol": symbol, "timeframe": timeframe, "since": since, "limit": limit})
        return list(self.candles)[-limit:]


def scripted_strategy(index: int = 5) -> ScriptedStrategy:
    closes = fixture_candles()
    ref = closes[index].close
    return ScriptedStrategy(
        [
            EntrySpec(
                index=index,
                direction=Direction.LONG,
                reference_price=ref,
                stop_loss=round(ref * 0.98, 2),
                entry_low=round(ref * 0.998, 2),
                entry_high=round(ref * 1.002, 2),
            )
        ],
        params=ScriptParams(tp1_rr=2.0, tp2_rr=4.0, tp3_rr=6.0, valid_bars=10),
    )


class PipelineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)
        self.candles = fixture_candles()
        self.provider = ListProvider(self.candles)
        self.broker = PaperBroker([SYMBOL], initial_balance=10_000.0)
        self.notifier = FakeNotifier()
        self.oms = OMS(self.session, self.broker, notifier=self.notifier)
        self.bus = EventBus()
        self.strategy = scripted_strategy(5)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def run_bar(self, index: int, *, commit: bool = True) -> BarCycleResult:
        bar = self.candles[index]
        clock = lambda: bar.ts + timedelta(seconds=TF.seconds)  # noqa: E731
        result = run_bar_cycle(
            self.session,
            self.provider,
            clock,
            symbol=SYMBOL,
            timeframe=TF,
            strategies=self.strategy,
            broker=self.broker,
            oms=self.oms,
            notifier=self.notifier,
            event_bus=self.bus,
            commit=False,
        )
        if commit:
            self.session.commit()
        return result


class TestBarCycleIdempotency(PipelineTestCase):
    def test_same_bar_rerun_is_skipped_with_no_duplicate_signal(self) -> None:
        first = self.run_bar(5)
        self.assertFalse(first.skipped)
        self.assertEqual(len(first.signals_created), 1)
        self.assertTrue(first.feature_stored)
        self.assertEqual(len(first.notifications), 1)
        self.assertEqual(first.notifications[0].kind, NotificationKind.NEW_SIGNAL)

        second = self.run_bar(5)
        self.assertTrue(second.skipped)
        self.assertEqual(second.reason, "already_processed")
        self.assertEqual(second.signals_created, [])

        signals = self.session.scalars(select(SignalRow)).all()
        self.assertEqual(len(signals), 1)
        features = self.session.scalars(select(Feature)).all()
        self.assertEqual(len(features), 1)
        markers = self.session.scalars(
            select(AuditLog).where(AuditLog.action == "bar_processed")
        ).all()
        self.assertEqual(len(markers), 1)
        self.assertTrue(is_bar_processed(self.session, "paper", SYMBOL, TF, self.candles[5].ts))
        self.assertFalse(is_bar_processed(self.session, "paper", SYMBOL, TF, self.candles[6].ts))

    def test_no_closed_bar_returns_skipped(self) -> None:
        forming = self.candles[0].ts  # bar still open at its own open time
        result = run_bar_cycle(
            self.session,
            self.provider,
            lambda: forming + timedelta(seconds=10),
            symbol=SYMBOL,
            timeframe=TF,
            strategies=self.strategy,
            broker=self.broker,
            oms=self.oms,
        )
        self.assertTrue(result.skipped)
        self.assertEqual(result.reason, "no_closed_bar")
        self.assertEqual(self.session.scalars(select(SignalRow)).all(), [])


class TestPipelineManualApprovalFill(PipelineTestCase):
    def test_signal_manual_approval_paper_fill_and_events(self) -> None:
        # Bar 5 (index 5) closes and the scripted setup emits an active signal.
        r5 = self.run_bar(5)
        self.assertEqual(len(r5.signals_created), 1)
        signal = self.session.get(SignalRow, r5.signals_created[0])
        self.assertEqual(signal.status, "active")
        self.assertEqual(signal.symbol, SYMBOL)

        # Bar 6 opens inside the entry zone -> triggers -> risk-gated order intent.
        r6 = self.run_bar(6)
        triggered = [c for c in r6.lifecycle_changes if c.to_status == "triggered"]
        self.assertEqual(len(triggered), 1)
        self.assertEqual(len(r6.intents), 1)
        decision = r6.intents[0]
        self.assertTrue(decision.approved, decision.rejection_codes)
        self.assertEqual(len(r6.order_ids), 1)
        order_id = r6.order_ids[0]
        self.assertEqual(len(r6.executions), 1)
        self.assertEqual(r6.executions[0].status, "awaiting_approval")

        self.session.expire_all()
        order = self.session.get(Order, order_id)
        self.assertEqual(order.status, "pending")
        self.assertEqual(self.broker.list_orders(), [])
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertEqual(self.session.scalars(select(Fill)).all(), [])
        self.assertEqual(signal.status, "triggered")

        # Human approves the pending order intent (same path the API uses).
        approval = controls.approve_order(self.session, order_id)
        self.assertTrue(approval["changed"])
        self.session.commit()

        # Next bar: the worker picks up the recorded approval and fills on paper.
        r7 = self.run_bar(7)
        self.assertEqual(r7.approvals_executed, [order_id])
        self.assertEqual(len(r7.executions), 1)
        self.assertEqual(r7.executions[0].status, "filled")
        self.assertIsNotNone(r7.executions[0].position_id)

        self.session.expire_all()
        order = self.session.get(Order, order_id)
        self.assertEqual(order.status, "filled")
        positions = self.session.scalars(select(Position)).all()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0].status, PositionStatus.OPEN.value)
        self.assertEqual(positions[0].symbol, SYMBOL)
        self.assertEqual(positions[0].direction, "long")
        fills = self.session.scalars(select(Fill)).all()
        self.assertEqual(len(fills), 1)
        signal = self.session.get(SignalRow, r5.signals_created[0])
        self.assertEqual(signal.status, "executed")

        # Re-running bar 7 must not produce a second fill or order.
        rerun = self.run_bar(7)
        self.assertTrue(rerun.skipped)
        self.assertEqual(rerun.reason, "already_processed")
        self.session.expire_all()
        orders = self.session.scalars(select(Order)).all()
        self.assertEqual(len(orders), 1)
        self.assertEqual(len(self.session.scalars(select(Fill)).all()), 1)
        self.assertEqual(len(self.session.scalars(select(Position)).all()), 1)

        # Live events: new_signal at ingest, fill when the order executed.
        published_types = [e["type"] for e in self.bus.recent]
        self.assertIn(EVENT_NEW_SIGNAL, published_types)
        self.assertIn(EVENT_FILL, published_types)
        # Notifications still reach the inner notifier.
        kinds = [e.kind for e in self.notifier.events]
        self.assertIn(NotificationKind.NEW_SIGNAL, kinds)
        self.assertIn(NotificationKind.ORDER_FILLED, kinds)

    def test_rejected_order_is_not_executed_on_later_bars(self) -> None:
        self.run_bar(5)
        r6 = self.run_bar(6)
        order_id = r6.order_ids[0]
        rejection = controls.reject_order(self.session, order_id, reason="skip this one")
        self.assertTrue(rejection["rejected"])
        self.session.commit()

        r7 = self.run_bar(7)
        self.assertEqual(r7.approvals_executed, [])
        self.assertEqual(r7.executions, [])
        self.session.expire_all()
        self.assertEqual(self.session.get(Order, order_id).status, "rejected")
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertEqual(self.session.scalars(select(Fill)).all(), [])
        signal = self.session.scalars(select(SignalRow)).one()
        self.assertEqual(signal.status, "rejected")

    def test_kill_switch_blocks_order_intent(self) -> None:
        self.run_bar(5)
        controls.set_kill_switch(self.session, engaged=True, reason="test halt")
        self.session.commit()
        r6 = self.run_bar(6)
        # signal lifecycle still triggers, but the risk gate rejects the intent.
        self.assertTrue(any(c.to_status == "triggered" for c in r6.lifecycle_changes))
        self.assertEqual(r6.order_ids, [])
        self.assertEqual(len(r6.intents), 1)
        self.assertFalse(r6.intents[0].approved)
        self.assertIn("kill_switch", r6.intents[0].rejection_codes)
        self.assertEqual(self.session.scalars(select(Order)).all(), [])
        self.assertTrue(
            any(e.kind is NotificationKind.RISK_LIMIT_REACHED for e in r6.notifications)
        )


class TestPaperStreamRunner(PipelineTestCase):
    def test_stream_runs_every_fixture_bar_and_pends_for_manual_approval(self) -> None:
        results = run_paper_stream(
            self.session,
            self.candles,
            symbol=SYMBOL,
            timeframe=TF,
            strategies=self.strategy,
            broker=self.broker,
            oms=self.oms,
            notifier=self.notifier,
            event_bus=self.bus,
            commit=True,
        )
        self.assertEqual(len(results), len(self.candles))
        self.assertTrue(all(not r.skipped for r in results))
        self.assertEqual(sum(len(r.signals_created) for r in results), 1)
        self.assertEqual(sum(len(r.order_ids) for r in results), 1)
        markers = self.session.scalars(
            select(AuditLog).where(AuditLog.action == "bar_processed")
        ).all()
        self.assertEqual(len(markers), len(self.candles))
        order = self.session.scalars(select(Order)).one()
        self.assertEqual(order.status, "pending")  # manual approval still required
        self.assertEqual(self.session.scalars(select(Position)).all(), [])
        self.assertIn(EVENT_NEW_SIGNAL, [e["type"] for e in self.bus.recent])

    def test_stream_semi_auto_fills_without_approval(self) -> None:
        set_execution_mode(self.session, "semi_auto", actor="user")
        self.session.commit()
        results = run_paper_stream(
            self.session,
            self.candles,
            symbol=SYMBOL,
            timeframe=TF,
            strategies=self.strategy,
            broker=self.broker,
            oms=self.oms,
            notifier=self.notifier,
            event_bus=self.bus,
            commit=True,
        )
        order = self.session.scalars(select(Order)).one()
        self.assertEqual(order.status, "filled")
        self.assertEqual(len(self.session.scalars(select(Position)).all()), 1)
        self.assertIn(EVENT_FILL, [e["type"] for e in self.bus.recent])
        self.assertEqual(sum(len(r.order_ids) for r in results), 1)

    def test_stream_accepts_provider_interface(self) -> None:
        class StreamProvider:
            venue = "paper"

            def __init__(self, candles):
                self._candles = candles

            def stream(self, symbol, timeframe):
                return iter(self._candles)

        results = run_paper_stream(
            self.session,
            StreamProvider(self.candles[:4]),
            symbol=SYMBOL,
            timeframe=TF,
            strategies=self.strategy,
            broker=self.broker,
            oms=self.oms,
            commit=True,
        )
        self.assertEqual(len(results), 4)
        self.assertTrue(all(not r.skipped for r in results))
        self.assertEqual(sum(len(r.signals_created) for r in results), 0)

    def test_buffered_provider_push_and_fetch(self) -> None:
        provider = BufferedCandleProvider(symbol=SYMBOL, timeframe=TF, venue="paper")
        for candle in self.candles[:3]:
            provider.push(candle)
        fetched = provider.fetch_candles(SYMBOL, TF, limit=500)
        self.assertEqual(len(fetched), 3)
        # same timestamp replaces the bar instead of duplicating
        replacement = Candle(
            ts=self.candles[2].ts,
            open=self.candles[2].open,
            high=self.candles[2].high,
            low=self.candles[2].low,
            close=self.candles[2].close + 1.0,
            volume=self.candles[2].volume,
        )
        provider.push(replacement)
        self.assertEqual(len(provider.fetch_candles(SYMBOL, TF)), 3)
        self.assertEqual(provider.fetch_candles(SYMBOL, TF)[-1].close, replacement.close)
        self.assertEqual(provider.fetch_candles("ETH/USDT", TF), [])


class TestAccountStateAndWorkerWiring(PipelineTestCase):
    def test_build_account_state_from_records_and_broker(self) -> None:
        now = self.candles[-1].ts + timedelta(minutes=5)
        state = build_account_state(self.session, now=now, broker=self.broker)
        self.assertAlmostEqual(state.equity, 10_000.0)
        self.assertAlmostEqual(state.day_start_equity, 10_000.0)
        self.assertAlmostEqual(state.peak_equity, 10_000.0)
        self.assertEqual(state.open_positions, [])
        self.assertEqual(state.trades_today, 0)
        self.assertEqual(state.consecutive_losses, 0)
        self.assertFalse(state.kill_switch_engaged)
        self.assertEqual(state.now, now)

    def test_default_strategies_and_build_worker(self) -> None:
        strategies = default_strategies()
        ids = sorted(s.strategy_id for s in strategies)
        self.assertEqual(ids, ["breakout_volume", "range_fade", "trend_pullback"])
        wired = build_worker(
            symbol=SYMBOL,
            timeframe="1m",
            strategies=strategies,
            provider=self.provider,
            broker=self.broker,
            notifier=self.notifier,
            session=self.session,
        )
        self.assertIsNotNone(wired["oms"])
        self.assertEqual(wired["symbol"], SYMBOL)
        self.assertEqual(len(wired["strategies"]), 3)

    def test_apply_bar_exclusion_keeps_new_signal_untriggered(self) -> None:
        # Sanity: process_bar exclusion hook used by the pipeline.
        from olamyad_agent.signals.lifecycle import process_bar

        self.run_bar(5)
        signal = self.session.scalars(select(SignalRow)).one()
        changes = process_bar(
            self.session,
            SYMBOL,
            TF,
            self.candles[6],
            exclude_signal_ids=[int(signal.id)],
        )
        self.assertEqual(changes, [])
        self.assertEqual(signal.status, "active")


if __name__ == "__main__":
    unittest.main()
