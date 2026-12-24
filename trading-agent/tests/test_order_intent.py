from __future__ import annotations

import inspect
import json
import unittest
from datetime import timedelta
from typing import Any

from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Timeframe
from olamyad_agent.data.storage import upsert_candles
from olamyad_agent.db.models import AuditLog, Order, Signal as SignalRow
from olamyad_agent.market.features import build_feature_snapshot, store_feature_snapshot
from olamyad_agent.market.filters import NewsEvent, OpenExposure, Quote
from olamyad_agent.risk.engine import RiskEngine
from olamyad_agent.risk.models import (
    AccountState,
    Direction,
    OpenPosition,
    RejectionCode,
    RiskDecision,
    RiskLimits,
    RiskRejection,
)
from olamyad_agent.signals import (
    OrderIntentDecision,
    SignalEngine,
    create_order_intent,
    idempotency_key_for_signal,
    process_bar,
    setup_bucket,
)
from sqlalchemy import select
from olamyad_agent.signals import order_intent as order_intent_module
from olamyad_agent.strategies import BreakoutVolumeStrategy, FilterContext
from tests.backtest_helpers import T0
from tests.signal_helpers import make_account_state, persist_signal
from tests.support import FIXTURES, make_session

VENUE = "olymptrade"
SYMBOL = "ETH/USDT"
TF = "1h"


class _SpyRiskEngine(RiskEngine):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[tuple[Any, Any]] = []

    def evaluate(self, request, state):  # type: ignore[override]
        self.calls.append((request, state))
        return super().evaluate(request, state)


class _StubRiskEngine(RiskEngine):
    def __init__(self, decision: RiskDecision) -> None:
        super().__init__()
        self.decision = decision
        self.calls = 0

    def evaluate(self, request, state):  # type: ignore[override]
        self.calls += 1
        return self.decision


class TestGateStructure(unittest.TestCase):
    def test_approved_intent_requires_gate_evidence(self) -> None:
        approved_risk = RiskDecision(approved=True, quantity=1, notional=100)
        ok_filter = order_intent_module.FilterResult.ok()
        with self.assertRaises(ValueError):
            OrderIntentDecision(approved=True, signal_id=1, idempotency_key="k")
        with self.assertRaises(ValueError):
            OrderIntentDecision(
                approved=True, signal_id=1, idempotency_key="k", risk_decision=approved_risk
            )
        with self.assertRaises(ValueError):
            OrderIntentDecision(
                approved=True, signal_id=1, idempotency_key="k", filter_result=ok_filter
            )
        # evidence on both gates is accepted
        ok = OrderIntentDecision(
            approved=True,
            signal_id=1,
            idempotency_key="k",
            risk_decision=approved_risk,
            filter_result=ok_filter,
        )
        self.assertTrue(ok.approved)

    def test_rejected_intent_needs_code_and_cannot_hide_approved_gates(self) -> None:
        with self.assertRaises(ValueError):
            OrderIntentDecision(approved=False, signal_id=1, idempotency_key="k")
        with self.assertRaises(ValueError):
            OrderIntentDecision(
                approved=False,
                signal_id=1,
                idempotency_key="k",
                rejection_codes=("x",),
                primary_code="x",
                risk_decision=RiskDecision(approved=True),
                filter_result=order_intent_module.FilterResult.ok(),
            )
        with self.assertRaises(ValueError):
            OrderIntentDecision(
                approved=True, signal_id=1, idempotency_key="k", duplicate=True
            )

    def test_only_one_public_intent_entry_exists(self) -> None:
        public = {
            name
            for name, obj in inspect.getmembers(order_intent_module, inspect.isfunction)
            if not name.startswith("_") and obj.__module__ == order_intent_module.__name__
        }
        self.assertEqual(public, {"create_order_intent", "idempotency_key_for_signal"})
        self.assertEqual(
            set(order_intent_module.__all__),
            {
                "EXISTING_ORDER_NOT_ACTIVE",
                "INVALID_DIRECTION",
                "OrderIntentDecision",
                "SIGNAL_EXPIRED",
                "SIGNAL_MISSING_LEVELS",
                "SIGNAL_NOT_TRIGGERED",
                "create_order_intent",
                "idempotency_key_for_signal",
            },
        )

    def test_risk_gate_is_always_invoked(self) -> None:
        session = make_session()
        try:
            sig = persist_signal(session, status="triggered")
            spy = _SpyRiskEngine()
            decision = create_order_intent(
                session, sig, make_account_state(), risk_engine=spy
            )
            self.assertTrue(decision.approved)
            self.assertEqual(len(spy.calls), 1)
            self.assertIsNotNone(decision.risk_decision)
            self.assertTrue(decision.risk_decision.approved)
            # filter rejection still goes through the risk gate (full audit detail)
            sig2 = persist_signal(session, status="triggered")
            spy2 = _SpyRiskEngine()
            blocked = create_order_intent(
                session,
                sig2,
                make_account_state(),
                risk_engine=spy2,
                filter_context=FilterContext(
                    events=(NewsEvent(ts=make_account_state().now, impact="high"),)
                ),
            )
            self.assertFalse(blocked.approved)
            self.assertEqual(len(spy2.calls), 1)
        finally:
            session.close()


class TestApprovedPath(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def test_triggered_signal_produces_approved_intent_and_pending_order(self) -> None:
        sig = persist_signal(self.session, status="triggered", entry_price=100.0)
        self.session.commit()
        state = make_account_state()
        decision = create_order_intent(self.session, sig, state)
        self.assertTrue(decision.approved)
        self.assertFalse(decision.duplicate)
        self.assertEqual(decision.signal_id, sig.id)
        self.assertEqual(decision.idempotency_key, f"signal-{sig.id}-entry")
        self.assertAlmostEqual(decision.quantity, 25.0)  # 50 risk / 2 stop distance
        self.assertAlmostEqual(decision.notional, 2500.0)
        self.assertAlmostEqual(decision.rr, 2.5)
        self.assertAlmostEqual(decision.risk_amount, 50.0)
        self.assertAlmostEqual(decision.risk_pct_actual, 0.5)
        self.assertEqual(decision.side, "buy")
        self.assertEqual(decision.direction, "long")
        self.assertEqual(decision.entry_price, 100.0)
        self.assertEqual(decision.rejection_codes, ())

        orders = self.session.scalars(select(Order)).all()
        self.assertEqual(len(orders), 1)
        order = orders[0]
        self.assertEqual(order.id, decision.order_id)
        self.assertEqual(order.status, "pending")
        self.assertEqual(order.signal_id, sig.id)
        self.assertEqual(order.idempotency_key, decision.idempotency_key)
        self.assertEqual(order.symbol, "BTC/USDT")
        self.assertEqual(order.side, "buy")
        self.assertEqual(order.venue, "paper")
        self.assertEqual(order.mode, "manual_approval")
        self.assertAlmostEqual(order.quantity, 25.0)
        self.assertAlmostEqual(order.stop_loss, 98.0)
        self.assertAlmostEqual(order.take_profit, 105.0)
        self.assertIsNone(order.submitted_at)
        self.assertIsNone(order.broker_order_id)

        audit = self.session.scalars(
            select(AuditLog).where(AuditLog.action == "order_intent_approved")
        ).all()
        self.assertEqual(len(audit), 1)
        payload = audit[0].payload
        self.assertTrue(payload["approved"])
        self.assertAlmostEqual(payload["quantity"], 25.0)
        self.assertEqual(payload["idempotency_key"], decision.idempotency_key)
        self.assertTrue(payload["risk"]["approved"])
        self.assertTrue(payload["filters"]["allowed"])
        json.dumps(payload)

    def test_entry_price_falls_back_to_entry_zone_mid(self) -> None:
        sig = persist_signal(
            self.session,
            status="triggered",
            entry_price=None,
            entry_zone_low=99.0,
            entry_zone_high=101.0,
        )
        self.session.commit()
        decision = create_order_intent(self.session, sig, make_account_state())
        self.assertTrue(decision.approved)
        self.assertAlmostEqual(decision.entry_price, 100.0)

    def test_short_signal_produces_sell_order(self) -> None:
        sig = persist_signal(
            self.session,
            direction="short",
            status="triggered",
            entry_price=100.0,
            stop_loss=102.0,
            tp1=95.0,
            tp2=90.0,
            tp3=85.0,
            invalidation=102.0,
        )
        self.session.commit()
        decision = create_order_intent(self.session, sig, make_account_state())
        self.assertTrue(decision.approved)
        self.assertEqual(decision.side, "sell")
        self.assertEqual(decision.order_id is not None, True)
        order = self.session.scalars(select(Order)).one()
        self.assertEqual(order.side, "sell")


class TestIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def test_key_is_stable_and_validates(self) -> None:
        self.assertEqual(idempotency_key_for_signal(7), "signal-7-entry")
        self.assertEqual(idempotency_key_for_signal(7), idempotency_key_for_signal(7))
        self.assertNotEqual(idempotency_key_for_signal(7), idempotency_key_for_signal(8))
        self.assertLessEqual(len(idempotency_key_for_signal(2**31 - 1)), 80)
        with self.assertRaises(ValueError):
            idempotency_key_for_signal(0)
        sig = persist_signal(self.session, status="triggered")
        sig.id = None
        with self.assertRaises(ValueError):
            create_order_intent(self.session, sig, make_account_state())

    def test_retry_returns_existing_order_and_cannot_duplicate(self) -> None:
        sig = persist_signal(self.session, status="triggered", entry_price=100.0)
        self.session.commit()
        first = create_order_intent(self.session, sig, make_account_state())
        self.assertTrue(first.approved)
        second = create_order_intent(
            self.session,
            sig,
            make_account_state(kill_switch_engaged=True),
        )
        self.assertTrue(second.duplicate)
        self.assertTrue(second.approved)
        self.assertEqual(second.order_id, first.order_id)
        self.assertEqual(second.idempotency_key, first.idempotency_key)
        self.assertAlmostEqual(second.quantity, first.quantity)
        self.assertEqual(len(self.session.scalars(select(Order)).all()), 1)
        approved_audit = self.session.scalars(
            select(AuditLog).where(AuditLog.action == "order_intent_approved")
        ).all()
        self.assertEqual(len(approved_audit), 1)

    def test_retry_of_cancelled_order_returns_rejected_duplicate(self) -> None:
        sig = persist_signal(self.session, status="triggered")
        self.session.commit()
        key = idempotency_key_for_signal(sig.id)
        order = Order(
            signal_id=sig.id,
            idempotency_key=key,
            symbol="BTC/USDT",
            side="buy",
            quantity=25.0,
            stop_loss=98.0,
            take_profit=105.0,
            status="cancelled",
        )
        self.session.add(order)
        self.session.commit()
        decision = create_order_intent(self.session, sig, make_account_state())
        self.assertTrue(decision.duplicate)
        self.assertFalse(decision.approved)
        self.assertEqual(decision.primary_code, "existing_order_not_active")
        self.assertEqual(decision.order_id, order.id)
        self.assertEqual(len(self.session.scalars(select(Order)).all()), 1)

    def test_different_signals_get_different_keys_and_orders(self) -> None:
        sig1 = persist_signal(self.session, status="triggered")
        sig2 = persist_signal(self.session, status="triggered")
        self.session.commit()
        d1 = create_order_intent(self.session, sig1, make_account_state())
        d2 = create_order_intent(self.session, sig2, make_account_state())
        self.assertTrue(d1.approved and d2.approved)
        self.assertNotEqual(d1.idempotency_key, d2.idempotency_key)
        self.assertNotEqual(d1.order_id, d2.order_id)
        self.assertEqual(len(self.session.scalars(select(Order)).all()), 2)


class TestRiskRejections(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def _assert_rejected(self, sig, state, code, *, limits=None, ctx=None, risk_engine=None):
        decision = create_order_intent(
            self.session,
            sig,
            state,
            risk_engine=risk_engine or RiskEngine(limits or RiskLimits()),
            filter_context=ctx,
        )
        self.assertFalse(decision.approved, code)
        self.assertIn(code, decision.rejection_codes)
        self.assertEqual(decision.primary_code, decision.rejection_codes[0])
        self.assertEqual(decision.quantity, 0.0)
        self.assertEqual(
            self.session.scalars(
                Order.__table__.select().where(Order.signal_id == sig.id)
            ).all(),
            [],
        )
        audit = self.session.scalars(
            select(AuditLog).where(
                AuditLog.entity_id == str(sig.id),
                AuditLog.action == "order_intent_rejected",
            )
        ).all()
        self.assertEqual(len(audit), 1)
        self.assertIn(code, audit[0].payload["rejection_codes"])
        return decision

    def test_every_reachable_risk_rejection_code(self) -> None:
        now = T0 + timedelta(hours=2)
        cases: list[dict[str, Any]] = [
            {
                "code": RejectionCode.KILL_SWITCH.value,
                "state": make_account_state(now=now, kill_switch_engaged=True),
            },
            {
                "code": RejectionCode.INVALID_STOP.value,
                "signal": {"stop_loss": 101.0},
                "state": make_account_state(now=now),
            },
            {
                "code": RejectionCode.INVALID_TAKE_PROFIT.value,
                "signal": {"tp1": 95.5},
                "state": make_account_state(now=now),
            },
            {
                "code": RejectionCode.NON_POSITIVE_EQUITY.value,
                "state": make_account_state(now=now, equity=0.0),
            },
            {
                "code": RejectionCode.BELOW_MIN_NOTIONAL.value,
                "limits": RiskLimits(min_notional=100_000.0),
                "state": make_account_state(now=now),
            },
            {
                "code": RejectionCode.ZERO_QUANTITY.value,
                "limits": RiskLimits(lot_step=1.0, min_notional=0.0),
                "state": make_account_state(now=now, equity=100.0),
            },
            {
                "code": RejectionCode.RR_BELOW_MIN.value,
                "signal": {"tp1": 101.0},
                "state": make_account_state(now=now),
            },
            {
                "code": RejectionCode.DAILY_LOSS_LIMIT.value,
                "state": make_account_state(now=now, equity=9700.0),
            },
            {
                "code": RejectionCode.MAX_DRAWDOWN.value,
                "state": make_account_state(
                    now=now, equity=9000.0, day_start_equity=9000.0, peak_equity=10000.0
                ),
            },
            {
                "code": RejectionCode.MAX_OPEN_POSITIONS.value,
                "limits": RiskLimits(max_open_positions=2),
                "state": make_account_state(
                    now=now,
                    open_positions=[
                        OpenPosition(symbol="ETH/USDT", direction=Direction.LONG, quantity=1),
                        OpenPosition(symbol="SOL/USDT", direction=Direction.LONG, quantity=1),
                    ],
                ),
            },
            {
                "code": RejectionCode.MAX_POSITIONS_PER_SYMBOL.value,
                "state": make_account_state(
                    now=now,
                    open_positions=[
                        OpenPosition(symbol="BTC/USDT", direction=Direction.LONG, quantity=1)
                    ],
                ),
            },
            {
                "code": RejectionCode.MAX_TRADES_PER_DAY.value,
                "state": make_account_state(now=now, trades_today=5),
            },
            {
                "code": RejectionCode.CONSECUTIVE_LOSS_COOLDOWN.value,
                "state": make_account_state(
                    now=now,
                    consecutive_losses=3,
                    last_loss_at=now - timedelta(minutes=10),
                ),
            },
        ]
        for case in cases:
            with self.subTest(code=case["code"]):
                sig = persist_signal(
                    self.session,
                    status="triggered",
                    entry_price=100.0,
                    **case.get("signal", {}),
                )
                self.session.commit()
                self._assert_rejected(
                    sig,
                    case["state"],
                    case["code"],
                    limits=case.get("limits"),
                )

    def test_zero_stop_distance_risk_decision_propagates(self) -> None:
        # ZERO_STOP_DISTANCE is a defensive code in RiskEngine (equal prices hit
        # INVALID_STOP first); the intent path must still surface it verbatim.
        sig = persist_signal(self.session, status="triggered", entry_price=100.0)
        self.session.commit()
        stub = _StubRiskEngine(
            RiskDecision(
                approved=False,
                rejections=[
                    RiskRejection(
                        code=RejectionCode.ZERO_STOP_DISTANCE,
                        message="stop distance is zero",
                    )
                ],
            )
        )
        decision = self._assert_rejected(
            sig,
            make_account_state(),
            RejectionCode.ZERO_STOP_DISTANCE.value,
            risk_engine=stub,
        )
        self.assertEqual(stub.calls, 1)
        self.assertIn(
            RejectionCode.ZERO_STOP_DISTANCE.value, decision.rejection_codes
        )

    def test_equal_stop_price_rejects_as_invalid_stop(self) -> None:
        sig = persist_signal(
            self.session, status="triggered", entry_price=100.0, stop_loss=100.0
        )
        self.session.commit()
        decision = self._assert_rejected(
            sig, make_account_state(), RejectionCode.INVALID_STOP.value
        )
        self.assertIn(RejectionCode.INVALID_STOP.value, decision.rejection_codes)


class TestFilterRejections(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()
        self.now = T0 + timedelta(hours=2)

    def tearDown(self) -> None:
        self.session.close()

    def _run(self, ctx: FilterContext, *, state=None):
        sig = persist_signal(self.session, status="triggered", entry_price=100.0)
        self.session.commit()
        decision = create_order_intent(
            self.session,
            sig,
            state or make_account_state(now=self.now),
            filter_context=ctx,
        )
        return sig, decision

    def _assert_filter_block(self, reason: str, ctx: FilterContext, *, state=None):
        sig, decision = self._run(ctx, state=state)
        self.assertFalse(decision.approved)
        self.assertIn(reason, decision.rejection_codes)
        self.assertIsNotNone(decision.filter_result)
        self.assertFalse(decision.filter_result.allowed)
        self.assertIsNotNone(decision.risk_decision)
        self.assertEqual(
            self.session.scalars(select(Order).where(Order.signal_id == sig.id)).all(),
            [],
        )
        audit = self.session.scalars(
            select(AuditLog).where(
                AuditLog.entity_id == str(sig.id),
                AuditLog.action == "order_intent_rejected",
            )
        ).all()
        self.assertEqual(len(audit), 1)
        self.assertIn(reason, audit[0].payload["filters"]["reasons"])
        self.assertIsNotNone(audit[0].payload["risk"])

    def test_news_blackout_blocks(self) -> None:
        ctx = FilterContext(events=(NewsEvent(ts=self.now, impact="high", title="CPI"),))
        self._assert_filter_block("news_blackout", ctx)

    def test_conflicting_position_from_filter_context_blocks(self) -> None:
        ctx = FilterContext(
            open_positions=(OpenExposure(symbol="BTC/USDT", side="sell"),)
        )
        self._assert_filter_block("conflicting_position", ctx)

    def test_conflicting_position_from_account_state_blocks(self) -> None:
        state = make_account_state(
            now=self.now,
            open_positions=[
                OpenPosition(symbol="BTC/USDT", direction=Direction.SHORT, quantity=1)
            ],
        )
        ctx = FilterContext()
        self._assert_filter_block("conflicting_position", ctx, state=state)

    def test_correlated_conflict_blocks(self) -> None:
        ctx = FilterContext(
            open_positions=(OpenExposure(symbol="ETH/USDT", side="sell"),),
            correlations={("BTC/USDT", "ETH/USDT"): 0.9},
        )
        self._assert_filter_block("correlated_conflict", ctx)

    def test_stale_quote_blocks(self) -> None:
        stale = Quote(
            venue="binance",
            symbol="BTC/USDT",
            bid=99.0,
            ask=101.0,
            ts=self.now - timedelta(seconds=3),
        )
        self._assert_filter_block("stale_quote", FilterContext(quotes=(stale,)))

    def test_future_quote_blocks(self) -> None:
        future = Quote(
            venue="binance",
            symbol="BTC/USDT",
            bid=99.0,
            ask=101.0,
            ts=self.now + timedelta(seconds=1),
        )
        self._assert_filter_block("future_quote", FilterContext(quotes=(future,)))

    def test_crossed_quotes_block(self) -> None:
        qa = Quote(venue="a", symbol="BTC/USDT", bid=100.0, ask=101.0, ts=self.now)
        qb = Quote(venue="b", symbol="BTC/USDT", bid=103.0, ask=104.0, ts=self.now)
        self._assert_filter_block("crossed_quotes", FilterContext(quotes=(qa, qb)))


class TestSignalStateRejections(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def _reject(self, sig, code, **kwargs):
        decision = create_order_intent(
            self.session, sig, make_account_state(), **kwargs
        )
        self.assertFalse(decision.approved)
        self.assertEqual(decision.primary_code, code)
        self.assertEqual(self.session.scalars(select(Order)).all(), [])
        audit = self.session.scalars(
            select(AuditLog).where(
                AuditLog.entity_id == str(sig.id),
                AuditLog.action == "order_intent_rejected",
            )
        ).all()
        self.assertEqual(len(audit), 1)
        return decision

    def test_active_and_new_signals_are_not_triggered(self) -> None:
        for status in ("active", "new"):
            with self.subTest(status=status):
                sig = persist_signal(self.session, status=status)
                self.session.commit()
                self._reject(sig, "signal_not_triggered")

    def test_expired_signal_has_its_own_code(self) -> None:
        sig = persist_signal(self.session, status="expired")
        self.session.commit()
        self._reject(sig, "signal_expired")

    def test_missing_levels_rejected(self) -> None:
        sig = persist_signal(self.session, status="triggered", tp1=None)
        self.session.commit()
        self._reject(sig, "signal_missing_levels")

    def test_missing_entry_and_zone_rejected(self) -> None:
        sig = persist_signal(
            self.session,
            status="triggered",
            entry_price=None,
            entry_zone_low=None,
            entry_zone_high=None,
        )
        self.session.commit()
        self._reject(sig, "signal_missing_levels")

    def test_invalid_direction_rejected(self) -> None:
        sig = persist_signal(self.session, status="triggered")
        sig.direction = "sideways"
        self.session.commit()
        self._reject(sig, "invalid_direction")


class TestEndToEnd(unittest.TestCase):
    def test_fixture_bars_to_signal_to_order_intent_dry_run(self) -> None:
        session = make_session()
        try:
            data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
            candles = normalize_rows(data["rows"])
            upsert_candles(session, VENUE, SYMBOL, Timeframe.H1, candles[:26])
            for i in range(25):
                snap = build_feature_snapshot(
                    VENUE, SYMBOL, Timeframe.H1, candles[:25], index=i
                )
                store_feature_snapshot(session, snap)
            session.commit()

            engine = SignalEngine()
            bar_result = engine.on_bar_close(
                session, VENUE, SYMBOL, TF, BreakoutVolumeStrategy(), bar_index=24
            )
            self.assertEqual(bar_result.ingest.status, "created")
            sig = bar_result.ingest.signal
            self.assertEqual(sig.status, "active")

            # next bar trades into the entry zone -> triggered
            changes = process_bar(session, SYMBOL, TF, candles[25])
            self.assertEqual(len(changes), 1)
            self.assertEqual(changes[0].to_status, "triggered")
            self.assertEqual(sig.status, "triggered")
            self.assertAlmostEqual(sig.entry_price, candles[25].open)

            bar_close = candles[25].ts + timedelta(hours=1)
            state = make_account_state(now=bar_close)
            decision = create_order_intent(session, sig, state)
            self.assertTrue(decision.approved, decision.rejection_codes)
            self.assertEqual(decision.side, "buy")
            self.assertGreater(decision.quantity, 0)
            self.assertGreater(decision.notional, 0)
            self.assertAlmostEqual(decision.rr, sig.rr)
            orders = session.scalars(select(Order)).all()
            self.assertEqual(len(orders), 1)
            order = orders[0]
            self.assertEqual(order.status, "pending")
            self.assertEqual(order.signal_id, sig.id)
            self.assertEqual(order.idempotency_key, decision.idempotency_key)
            self.assertIsNone(order.broker_order_id)
            self.assertIsNone(order.submitted_at)
            session.commit()
        finally:
            session.close()


if __name__ == "__main__":
    unittest.main()
