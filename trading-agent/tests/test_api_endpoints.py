from __future__ import annotations

import unittest
from datetime import timedelta

from sqlalchemy import select

from olamyad_agent.api.events import (
    EVENT_ALERT,
    EVENT_CLOSE,
    EVENT_FILL,
    EVENT_NEW_SIGNAL,
    EventBus,
    EventBusNotifier,
    event_type_for,
)
from olamyad_agent.db.models import (
    AuditLog,
    EquitySnapshot,
    Fill,
    Order,
    Position,
    Signal as SignalRow,
)
from olamyad_agent.execution.broker import PaperBroker
from olamyad_agent.execution.oms import OMS
from olamyad_agent.notifications import FakeNotifier, NotificationEvent, NotificationKind
from olamyad_agent.signals.order_intent import create_order_intent
from tests.api_helpers import (
    API_TOKEN,
    AUTH_HEADERS,
    HAVE_TESTCLIENT,
    make_api_app,
    make_client,
)
from tests.backtest_helpers import T0
from tests.signal_helpers import get_or_make_strategy, make_account_state, persist_signal

SYMBOL = "BTC/USDT"


class ApiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = EventBus()
        self.app, self.engine, self.factory = make_api_app(event_bus=self.bus)
        self.client = make_client(self.app)

    def tearDown(self) -> None:
        self.engine.dispose()

    def session(self):
        return self.factory()

    def seed_signal(self, **kwargs) -> int:
        session = self.session()
        try:
            sig = persist_signal(session, **kwargs)
            session.commit()
            return int(sig.id)
        finally:
            session.close()

    def seed_pending_order(self, *, symbol: str = SYMBOL, direction: str = "long", when=None):
        session = self.session()
        try:
            when = when or (T0 + timedelta(hours=2))
            sig = persist_signal(
                session,
                symbol=symbol,
                direction=direction,
                entry_price=100.0,
                entry_zone_low=99.0,
                entry_zone_high=101.0,
                stop_loss=98.0,
                tp1=105.0,
                status="triggered",
                expires_at=T0 + timedelta(days=3),
                created_at=when,
            )
            state = make_account_state(now=when)
            decision = create_order_intent(session, sig, state, now=when)
            self.assertTrue(decision.approved, decision.rejection_codes)
            session.commit()
            return int(sig.id), int(decision.order_id)
        finally:
            session.close()


class TestApiAuth(ApiTestCase):
    def test_health_is_public(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertIn("version", body)

    def test_protected_endpoints_require_token(self) -> None:
        paths = [
            "/api/status",
            "/api/signals",
            "/api/positions",
            "/api/orders",
            "/api/orders/history",
            "/api/equity-curve",
            "/api/strategies/performance",
            "/api/audit",
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)
                self.assertEqual(
                    self.client.get(path, headers={"X-API-Token": "wrong"}).status_code, 401
                )

    def test_control_endpoints_require_token(self) -> None:
        for path in (
            "/api/control/mode",
            "/api/control/kill-switch",
            "/api/control/state",
            "/api/control/orders/1/approve",
            "/api/control/orders/1/reject",
        ):
            with self.subTest(path=path):
                response = self.client.post(path, json={})
                self.assertEqual(response.status_code, 401)

    def test_valid_token_and_bearer_header_accepted(self) -> None:
        response = self.client.get("/api/status", headers=AUTH_HEADERS)
        self.assertEqual(response.status_code, 200)
        response = self.client.get(
            "/api/status", headers={"Authorization": f"Bearer {API_TOKEN}"}
        )
        self.assertEqual(response.status_code, 200)

    def test_empty_configured_token_fails_closed(self) -> None:
        app, engine, _factory = make_api_app(token=None)
        try:
            session = self.factory()
            # Force settings-less app with empty token via env-less resolver:
            app.state.api_token = ""
            client = make_client(app)
            self.assertEqual(client.get("/api/status", headers={"X-API-Token": ""}).status_code, 401)
            self.assertEqual(client.get("/api/status", headers={"X-API-Token": "anything"}).status_code, 401)
            session.close()
        finally:
            engine.dispose()


class TestApiReads(ApiTestCase):
    def test_status_and_system_state(self) -> None:
        response = self.client.get("/api/status", headers=AUTH_HEADERS)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["execution_mode"], "manual_approval")
        self.assertEqual(body["active_mode"], "signal")
        self.assertEqual(body["run_state"], "running")
        self.assertEqual(body["kill_switch"]["engaged"], False)
        self.assertIn("server_time", body)

    def test_signals_list_and_detail_with_rationale_and_orders(self) -> None:
        rationale = {
            "strategy_id": "trend_pullback",
            "conditions": {"trend_up": True, "pullback": True},
            "setup_bucket": "trend_pullback|long|1h|trending_up",
            "rr": 2.5,
        }
        sig_id = self.seed_signal(status="active", rationale=rationale)
        _, order_id = self.seed_pending_order()

        response = self.client.get("/api/signals", headers=AUTH_HEADERS)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 2)
        self.assertTrue(all("rationale" not in item for item in body["signals"]))

        detail = self.client.get(f"/api/signals/{sig_id}", headers=AUTH_HEADERS)
        self.assertEqual(detail.status_code, 200)
        data = detail.json()
        self.assertEqual(data["id"], sig_id)
        self.assertEqual(data["rationale"]["conditions"]["pullback"], True)
        self.assertEqual(data["symbol"], SYMBOL)

        order_signal_id = self.session().get(Order, order_id).signal_id
        order_detail = self.client.get(f"/api/signals/{order_signal_id}", headers=AUTH_HEADERS)
        self.assertEqual(order_detail.status_code, 200)
        self.assertEqual(len(order_detail.json()["orders"]), 1)

        missing = self.client.get("/api/signals/999999", headers=AUTH_HEADERS)
        self.assertEqual(missing.status_code, 404)

    def test_positions_and_orders_and_history(self) -> None:
        sig_id = self.seed_signal(status="triggered")
        session = self.session()
        try:
            session.add(
                Position(
                    venue="paper",
                    symbol=SYMBOL,
                    direction="long",
                    quantity=0.5,
                    entry_price=100.0,
                    stop_loss=98.0,
                    tp1=105.0,
                    status="open",
                    signal_id=sig_id,
                    opened_at=T0,
                )
            )
            session.add(
                Position(
                    venue="paper",
                    symbol=SYMBOL,
                    direction="long",
                    quantity=0.5,
                    entry_price=100.0,
                    status="closed",
                    signal_id=sig_id,
                    opened_at=T0,
                    closed_at=T0 + timedelta(hours=1),
                    exit_price=104.0,
                    realized_pnl=2.0,
                )
            )
            session.commit()
        finally:
            session.close()
        _, order_id = self.seed_pending_order(direction="long", when=T0 + timedelta(hours=3))

        positions = self.client.get("/api/positions?status=open", headers=AUTH_HEADERS).json()
        self.assertEqual(positions["count"], 1)
        self.assertEqual(positions["positions"][0]["status"], "open")

        all_positions = self.client.get("/api/positions", headers=AUTH_HEADERS).json()
        self.assertEqual(all_positions["count"], 2)

        orders = self.client.get("/api/orders", headers=AUTH_HEADERS).json()
        self.assertEqual(orders["count"], 1)
        self.assertEqual(orders["orders"][0]["id"], order_id)
        self.assertEqual(orders["orders"][0]["status"], "pending")

        # seed a fill for the order then read history
        session = self.session()
        try:
            session.add(
                Fill(
                    order_id=order_id,
                    venue_fill_id="fill-1",
                    quantity=0.5,
                    price=100.1,
                    fee=0.05,
                    fee_currency="USDT",
                    filled_at=T0 + timedelta(hours=3),
                )
            )
            session.commit()
        finally:
            session.close()
        history = self.client.get("/api/orders/history", headers=AUTH_HEADERS).json()
        self.assertEqual(history["count"], 1)
        self.assertEqual(history["orders"][0]["fills"][0]["venue_fill_id"], "fill-1")

    def test_equity_curve_ascending_and_limited(self) -> None:
        session = self.session()
        try:
            for i, equity in enumerate((10_000.0, 10_100.0, 9_950.0)):
                session.add(
                    EquitySnapshot(
                        ts=T0 + timedelta(hours=i),
                        equity=equity,
                        balance=equity,
                        unrealized_pnl=0.0,
                        realized_pnl_day=0.0,
                        source="paper",
                    )
                )
            session.commit()
        finally:
            session.close()
        response = self.client.get("/api/equity-curve", headers=AUTH_HEADERS)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 3)
        equities = [p["equity"] for p in body["points"]]
        self.assertEqual(equities, [10_000.0, 10_100.0, 9_950.0])

        limited = self.client.get("/api/equity-curve?limit=2", headers=AUTH_HEADERS).json()
        self.assertEqual([p["equity"] for p in limited["points"]], [10_100.0, 9_950.0])

    def test_strategy_performance_from_recorded_trades(self) -> None:
        strategy = None
        session = self.session()
        try:
            strategy = get_or_make_strategy(session, name="trend_pullback", version=1000000)
            sig1 = persist_signal(session, status="executed", created_at=T0)
            sig2 = persist_signal(session, status="executed", created_at=T0 + timedelta(hours=1))
            sig3 = persist_signal(session, status="triggered", created_at=T0 + timedelta(hours=2))
            session.add_all(
                [
                    Position(
                        venue="paper",
                        symbol=SYMBOL,
                        direction="long",
                        quantity=0.5,
                        entry_price=100.0,
                        status="closed",
                        signal_id=sig1.id,
                        opened_at=T0,
                        closed_at=T0 + timedelta(hours=1),
                        exit_price=104.0,
                        realized_pnl=20.0,
                    ),
                    Position(
                        venue="paper",
                        symbol=SYMBOL,
                        direction="long",
                        quantity=0.5,
                        entry_price=100.0,
                        status="closed",
                        signal_id=sig2.id,
                        opened_at=T0 + timedelta(hours=1),
                        closed_at=T0 + timedelta(hours=2),
                        exit_price=98.0,
                        realized_pnl=-10.0,
                    ),
                    Position(
                        venue="paper",
                        symbol=SYMBOL,
                        direction="long",
                        quantity=0.5,
                        entry_price=100.0,
                        status="open",
                        signal_id=sig3.id,
                        opened_at=T0 + timedelta(hours=2),
                    ),
                ]
            )
            session.commit()
            strategy_id = int(strategy.id)
        finally:
            session.close()
        response = self.client.get("/api/strategies/performance", headers=AUTH_HEADERS)
        self.assertEqual(response.status_code, 200)
        items = response.json()["strategies"]
        item = next(i for i in items if i["strategy_id"] == strategy_id)
        self.assertEqual(item["signals_total"], 3)
        self.assertEqual(item["trades_closed"], 2)
        self.assertEqual(item["positions_open"], 1)
        self.assertEqual(item["wins"], 1)
        self.assertEqual(item["losses"], 1)
        self.assertAlmostEqual(item["win_rate"], 0.5)
        self.assertAlmostEqual(item["total_realized_pnl"], 10.0)
        self.assertAlmostEqual(item["average_pnl"], 5.0)
        self.assertAlmostEqual(item["profit_factor"], 2.0)

    def test_audit_tail_newest_first_and_filtered(self) -> None:
        session = self.session()
        try:
            session.add_all(
                [
                    AuditLog(
                        ts=T0,
                        category="config",
                        actor="user",
                        action="set_mode",
                        entity_type="system_state",
                        entity_id="1",
                        payload={"from": "signal", "to": "paused"},
                    ),
                    AuditLog(
                        ts=T0 + timedelta(minutes=5),
                        category="decision",
                        actor="risk_engine",
                        action="order_intent_rejected",
                        entity_type="signal",
                        entity_id="1",
                        payload={"reason": "max_open_positions"},
                    ),
                ]
            )
            session.commit()
        finally:
            session.close()
        body = self.client.get("/api/audit", headers=AUTH_HEADERS).json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["entries"][0]["action"], "order_intent_rejected")
        filtered = self.client.get("/api/audit?category=config", headers=AUTH_HEADERS).json()
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["entries"][0]["action"], "set_mode")
        limited = self.client.get("/api/audit?limit=1", headers=AUTH_HEADERS).json()
        self.assertEqual(limited["count"], 1)


class TestApiControls(ApiTestCase):
    def _audit_actions(self, session) -> list[tuple[str, str, str]]:
        rows = session.scalars(select(AuditLog).order_by(AuditLog.id.asc())).all()
        return [(r.category, r.actor, r.action) for r in rows]

    def test_set_mode_requires_explicit_autonomous_and_audits(self) -> None:
        response = self.client.post(
            "/api/control/mode", json={"mode": "semi_auto"}, headers=AUTH_HEADERS
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["execution_mode"], "semi_auto")

        refused = self.client.post(
            "/api/control/mode", json={"mode": "autonomous"}, headers=AUTH_HEADERS
        )
        self.assertEqual(refused.status_code, 400)
        self.assertIn("explicit", refused.json()["detail"])

        allowed = self.client.post(
            "/api/control/mode",
            json={"mode": "autonomous", "explicit": True, "reason": "manual test"},
            headers=AUTH_HEADERS,
        )
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["execution_mode"], "autonomous")

        bad = self.client.post(
            "/api/control/mode", json={"mode": "yolo"}, headers=AUTH_HEADERS
        )
        self.assertEqual(bad.status_code, 400)

        session = self.session()
        try:
            rows = session.scalars(
                select(AuditLog).where(AuditLog.action == "set_execution_mode").order_by(AuditLog.id)
            ).all()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0].actor, "user")
            self.assertEqual(rows[0].payload["from"], "manual_approval")
            self.assertEqual(rows[0].payload["to"], "semi_auto")
            self.assertEqual(rows[1].payload["to"], "autonomous")
            self.assertTrue(rows[1].payload["explicit"])
            self.assertEqual(rows[1].reason, "manual test")
        finally:
            session.close()

    def test_run_state_actions_start_pause_stop_enable_signals(self) -> None:
        for action, expected in (
            ("pause", "paused"),
            ("stop", "stopped"),
            ("start", "signal"),
            ("enable_signals", "signal"),
        ):
            with self.subTest(action=action):
                response = self.client.post(
                    "/api/control/state", json={"action": action}, headers=AUTH_HEADERS
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["active_mode"], expected)
        bad = self.client.post(
            "/api/control/state", json={"action": "explode"}, headers=AUTH_HEADERS
        )
        self.assertEqual(bad.status_code, 400)
        session = self.session()
        try:
            set_modes = session.scalars(
                select(AuditLog).where(AuditLog.action == "set_mode")
            ).all()
            # pause, stop, start: enable_signals -> signal is a no-op (already signal)
            self.assertEqual(len(set_modes), 3)
            self.assertTrue(all(row.actor == "user" for row in set_modes))
        finally:
            session.close()

    def test_kill_switch_on_off_audits_and_blocks_approval(self) -> None:
        on = self.client.post(
            "/api/control/kill-switch",
            json={"engaged": True, "reason": "emergency stop"},
            headers=AUTH_HEADERS,
        )
        self.assertEqual(on.status_code, 200)
        self.assertTrue(on.json()["engaged"])
        self.assertEqual(on.json()["status"]["kill_switch"]["engaged"], True)
        self.assertEqual(on.json()["status"]["kill_switch"]["reason"], "emergency stop")

        # idempotent re-engage does not write a second audit row
        again = self.client.post(
            "/api/control/kill-switch", json={"engaged": True}, headers=AUTH_HEADERS
        )
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["changed"])

        _sig_id, order_id = self.seed_pending_order()
        blocked = self.client.post(
            f"/api/control/orders/{order_id}/approve", headers=AUTH_HEADERS
        )
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("kill switch", blocked.json()["detail"])

        off = self.client.post(
            "/api/control/kill-switch", json={"engaged": False}, headers=AUTH_HEADERS
        )
        self.assertEqual(off.status_code, 200)
        self.assertFalse(off.json()["engaged"])

        session = self.session()
        try:
            rows = session.scalars(
                select(AuditLog).where(AuditLog.category == "kill_switch").order_by(AuditLog.id)
            ).all()
            self.assertEqual([r.action for r in rows], ["engage", "disengage"])
            self.assertEqual(rows[0].actor, "user")
            self.assertEqual(rows[0].payload["reason"], "emergency stop")
        finally:
            session.close()

    def test_approve_order_records_audit_and_is_idempotent(self) -> None:
        _sig_id, order_id = self.seed_pending_order()
        first = self.client.post(
            f"/api/control/orders/{order_id}/approve", headers=AUTH_HEADERS
        )
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertTrue(body["approved"])
        self.assertTrue(body["changed"])
        self.assertIsNone(body["execution"])

        second = self.client.post(
            f"/api/control/orders/{order_id}/approve", headers=AUTH_HEADERS
        )
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second.json()["changed"])

        session = self.session()
        try:
            approvals = session.scalars(
                select(AuditLog).where(AuditLog.action == "order_approved")
            ).all()
            self.assertEqual(len(approvals), 1)
            self.assertEqual(approvals[0].actor, "user")
            self.assertEqual(approvals[0].entity_type, "order")
            self.assertEqual(approvals[0].entity_id, str(order_id))
            self.assertEqual(approvals[0].payload["order_id"], order_id)
        finally:
            session.close()

        missing = self.client.post("/api/control/orders/9999/approve", headers=AUTH_HEADERS)
        self.assertEqual(missing.status_code, 404)

    def test_reject_order_updates_order_signal_and_audit(self) -> None:
        sig_id, order_id = self.seed_pending_order()
        response = self.client.post(
            f"/api/control/orders/{order_id}/reject",
            json={"reason": "not today"},
            headers=AUTH_HEADERS,
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["rejected"])
        self.assertEqual(body["order_status"], "rejected")

        # idempotent second reject
        again = self.client.post(
            f"/api/control/orders/{order_id}/reject", headers=AUTH_HEADERS
        )
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["changed"])

        session = self.session()
        try:
            order = session.get(Order, order_id)
            self.assertEqual(order.status, "rejected")
            sig = session.get(SignalRow, sig_id)
            self.assertEqual(sig.status, "rejected")
            rows = session.scalars(
                select(AuditLog).where(AuditLog.action == "order_rejected")
            ).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].actor, "user")
            self.assertEqual(rows[0].reason, "not today")
        finally:
            session.close()

    def test_approve_with_oms_factory_executes_paper_fill(self) -> None:
        broker = PaperBroker([SYMBOL], initial_balance=10_000.0)
        broker.set_price(SYMBOL, 100.0, T0 + timedelta(hours=2))
        bus = EventBus()
        app, engine, factory = make_api_app(
            event_bus=bus,
            oms_factory=lambda session: OMS(session, broker, notifier=FakeNotifier()),
        )
        try:
            client = make_client(app)
            session = factory()
            try:
                sig = persist_signal(
                    session,
                    symbol=SYMBOL,
                    entry_price=100.0,
                    entry_zone_low=99.0,
                    entry_zone_high=101.0,
                    stop_loss=98.0,
                    tp1=105.0,
                    status="triggered",
                    expires_at=T0 + timedelta(days=3),
                    created_at=T0 + timedelta(hours=2),
                )
                state = make_account_state(now=T0 + timedelta(hours=2))
                decision = create_order_intent(session, sig, state, now=T0 + timedelta(hours=2))
                self.assertTrue(decision.approved)
                session.commit()
                order_id = int(decision.order_id)
            finally:
                session.close()

            response = client.post(
                f"/api/control/orders/{order_id}/approve", headers=AUTH_HEADERS
            )
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertEqual(body["execution"]["status"], "filled")
            self.assertEqual(body["order_status"], "filled")
            self.assertIsNotNone(body["execution"]["position_id"])
            check = factory()
            try:
                order = check.get(Order, order_id)
                self.assertEqual(order.status, "filled")
                positions = check.scalars(select(Position)).all()
                self.assertEqual(len(positions), 1)
                self.assertEqual(positions[0].status, "open")
            finally:
                check.close()
            event_types = [e["type"] for e in bus.recent]
            self.assertIn(EVENT_ALERT, event_types)  # control event published
        finally:
            engine.dispose()


class TestWebSocketEvents(ApiTestCase):
    @unittest.skipUnless(HAVE_TESTCLIENT, "websocket tests need fastapi TestClient")
    def test_websocket_receives_published_events_and_rejects_bad_token(self) -> None:
        from starlette.websockets import WebSocketDisconnect

        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws?token=wrong") as ws:
                ws.receive_json()
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws") as ws:
                ws.receive_json()

        with self.client.websocket_connect(f"/ws?token={API_TOKEN}") as ws:
            self.bus.publish(EVENT_NEW_SIGNAL, {"symbol": SYMBOL, "signal_id": 5})
            message = ws.receive_json()
            self.assertEqual(message["type"], EVENT_NEW_SIGNAL)
            self.assertEqual(message["data"]["symbol"], SYMBOL)
            self.assertIn("ts", message)

            self.bus.publish(EVENT_FILL, {"order_id": 7})
            fill_msg = ws.receive_json()
            self.assertEqual(fill_msg["type"], EVENT_FILL)
            self.assertEqual(fill_msg["data"]["order_id"], 7)

            self.bus.publish(EVENT_CLOSE, {"position_id": 3, "pnl": 12.5})
            close_msg = ws.receive_json()
            self.assertEqual(close_msg["type"], EVENT_CLOSE)

        # subscriber cleaned up after disconnect
        self.assertEqual(self.bus.subscriber_count, 0)

    def test_event_bus_notifier_maps_every_kind(self) -> None:
        self.assertEqual(event_type_for(NotificationKind.NEW_SIGNAL), EVENT_NEW_SIGNAL)
        self.assertEqual(event_type_for(NotificationKind.ORDER_FILLED), EVENT_FILL)
        self.assertEqual(event_type_for(NotificationKind.POSITION_CLOSED), EVENT_CLOSE)
        for kind in (
            NotificationKind.RISK_LIMIT_REACHED,
            NotificationKind.KILL_SWITCH,
            NotificationKind.ORDER_REJECTED,
            NotificationKind.RECONCILIATION_MISMATCH,
        ):
            self.assertEqual(event_type_for(kind), EVENT_ALERT)

        inner = FakeNotifier()
        bus = EventBus()
        notifier = EventBusNotifier(bus, inner=inner)
        for kind in NotificationKind:
            notifier.notify(NotificationEvent(kind=kind, message=kind.value, payload={"k": 1}))
        self.assertEqual(len(inner.events), len(list(NotificationKind)))
        published = [e["type"] for e in bus.recent]
        self.assertEqual(published.count(EVENT_NEW_SIGNAL), 1)
        self.assertEqual(published.count(EVENT_FILL), 1)
        self.assertEqual(published.count(EVENT_CLOSE), 1)
        self.assertEqual(published.count(EVENT_ALERT), 4)
        self.assertEqual(bus.recent[0]["data"]["kind"], "new_signal")

    def test_event_bus_fanout_and_recent_limit(self) -> None:
        bus = EventBus(max_recent=2)
        import asyncio

        async def scenario():
            q1 = bus.subscribe()
            q2 = bus.subscribe()
            self.assertEqual(bus.subscriber_count, 2)
            bus.publish(EVENT_ALERT, {"n": 1})
            bus.publish(EVENT_ALERT, {"n": 2})
            bus.publish(EVENT_ALERT, {"n": 3})
            first = await asyncio.wait_for(q1.get(), timeout=1)
            second = await asyncio.wait_for(q1.get(), timeout=1)
            third = await asyncio.wait_for(q2.get(), timeout=1)
            bus.unsubscribe(q1)
            self.assertEqual(bus.subscriber_count, 1)
            bus.unsubscribe(q2)
            self.assertEqual(bus.subscriber_count, 0)
            return [first["data"]["n"], second["data"]["n"], third["data"]["n"]]

        values = asyncio.run(scenario())
        self.assertEqual(values, [1, 2, 1])
        self.assertEqual(len(bus.recent), 2)
        self.assertEqual([e["data"]["n"] for e in bus.recent], [2, 3])

    def test_approve_api_publishes_bus_event(self) -> None:
        _sig_id, order_id = self.seed_pending_order()
        response = self.client.post(
            f"/api/control/orders/{order_id}/approve", headers=AUTH_HEADERS
        )
        self.assertEqual(response.status_code, 200)
        alerts = [e for e in self.bus.recent if e["type"] == EVENT_ALERT]
        self.assertTrue(any(e["data"].get("kind") == "order_approved" for e in alerts))


if __name__ == "__main__":
    unittest.main()
