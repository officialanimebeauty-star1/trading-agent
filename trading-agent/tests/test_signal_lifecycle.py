from __future__ import annotations

import unittest
from datetime import timedelta

from sqlalchemy import select

from olamyad_agent.data.schemas import Candle
from olamyad_agent.db.models import AuditLog, Signal
from olamyad_agent.risk.models import Direction
from olamyad_agent.signals import (
    InvalidSignalTransition,
    SignalEngine,
    activate_signal,
    apply_price,
    can_transition,
    find_conflicting_active,
    find_duplicate_active,
    live_signals,
    process_bar,
    sweep_expired,
    transition_signal,
)
from tests.backtest_helpers import T0
from tests.signal_helpers import (
    AltScriptedStrategy,
    make_scripted_decision,
    persist_signal,
)
from tests.support import make_session


class TestTransitions(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def test_full_lifecycle_new_active_triggered_executed(self) -> None:
        sig = persist_signal(self.session, status="new", direction="long")
        self.session.commit()
        activate_signal(self.session, sig, ts=T0 + timedelta(hours=1))
        self.assertEqual(sig.status, "active")
        transition_signal(
            self.session,
            sig,
            "triggered",
            ts=T0 + timedelta(hours=1, minutes=5),
            reason="price in zone",
            extra={"entry_price": 100.0},
        )
        self.assertEqual(sig.status, "triggered")
        transition_signal(
            self.session, sig, "executed", ts=T0 + timedelta(hours=1, minutes=6)
        )
        self.assertEqual(sig.status, "executed")
        actions = [
            row.action
            for row in self.session.scalars(
                select(AuditLog).where(AuditLog.entity_id == str(sig.id)).order_by(AuditLog.id)
            ).all()
        ]
        self.assertEqual(actions, ["signal_active", "signal_triggered", "signal_executed"])
        last = self.session.scalars(
            select(AuditLog).where(AuditLog.action == "signal_triggered")
        ).one()
        self.assertEqual(last.payload["from_status"], "active")
        self.assertEqual(last.payload["to_status"], "triggered")
        self.assertEqual(last.payload["entry_price"], 100.0)
        self.assertEqual(last.reason, "price in zone")

    def test_terminal_and_disallowed_transitions_raise(self) -> None:
        self.assertTrue(can_transition("new", "active"))
        self.assertTrue(can_transition("active", "triggered"))
        self.assertTrue(can_transition("triggered", "executed"))
        self.assertFalse(can_transition("expired", "active"))
        self.assertFalse(can_transition("invalidated", "triggered"))
        self.assertFalse(can_transition("executed", "triggered"))
        self.assertFalse(can_transition("active", "active"))

        for from_status, to_status in (
            ("expired", "active"),
            ("invalidated", "triggered"),
            ("executed", "triggered"),
            ("active", "active"),
        ):
            sig = persist_signal(self.session, status=from_status)
            with self.assertRaises(InvalidSignalTransition):
                transition_signal(self.session, sig, to_status, ts=T0 + timedelta(hours=1))

    def test_rejected_transition_leaves_status_and_writes_no_audit(self) -> None:
        sig = persist_signal(self.session, status="triggered")
        self.session.commit()
        before = sig.status
        with self.assertRaises(InvalidSignalTransition):
            transition_signal(self.session, sig, "active", ts=T0 + timedelta(hours=1))
        self.assertEqual(sig.status, before)
        audit = self.session.scalars(select(AuditLog)).all()
        self.assertEqual(audit, [])


class TestDedupeAndConflict(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()
        self.engine = SignalEngine()

    def tearDown(self) -> None:
        self.session.close()

    def test_duplicate_active_signal_is_not_created(self) -> None:
        first = self.engine.ingest_decision(
            self.session, make_scripted_decision(index=0, direction=Direction.LONG)
        )
        second = self.engine.ingest_decision(
            self.session, make_scripted_decision(index=1, direction=Direction.LONG)
        )
        self.assertEqual(first.status, "created")
        self.assertEqual(second.status, "duplicate")
        self.assertEqual(second.reason, "duplicate_active_signal")
        self.assertEqual(second.existing_signal_id, first.signal_id)
        self.assertEqual(len(self.session.scalars(select(Signal)).all()), 1)
        self.assertIsNotNone(
            find_duplicate_active(
                self.session,
                "BTC/USDT",
                int(first.signal.strategy_id),
                "long",
            )
        )

    def test_opposite_direction_on_same_symbol_is_conflict(self) -> None:
        first = self.engine.ingest_decision(
            self.session, make_scripted_decision(index=0, direction=Direction.LONG)
        )
        opposite = self.engine.ingest_decision(
            self.session,
            make_scripted_decision(
                index=0,
                direction=Direction.SHORT,
                stop_loss=102.0,
                strategy_cls=AltScriptedStrategy,
            ),
        )
        self.assertEqual(first.status, "created")
        self.assertEqual(opposite.status, "conflict")
        self.assertEqual(opposite.reason, "opposite_active_signal")
        self.assertEqual(opposite.existing_signal_id, first.signal_id)
        self.assertEqual(len(self.session.scalars(select(Signal)).all()), 1)
        self.assertIsNotNone(find_conflicting_active(self.session, "BTC/USDT", "short"))

    def test_same_direction_different_strategy_allowed(self) -> None:
        first = self.engine.ingest_decision(
            self.session, make_scripted_decision(index=0, direction=Direction.LONG)
        )
        second = self.engine.ingest_decision(
            self.session,
            make_scripted_decision(
                index=0,
                direction=Direction.LONG,
                strategy_cls=AltScriptedStrategy,
            ),
        )
        self.assertEqual(first.status, "created")
        self.assertEqual(second.status, "created")
        self.assertEqual(len(live_signals(self.session, symbol="BTC/USDT")), 2)

    def test_opposite_signal_allowed_after_first_expires(self) -> None:
        first = self.engine.ingest_decision(
            self.session, make_scripted_decision(index=0, direction=Direction.LONG)
        )
        sweep_expired(self.session, T0 + timedelta(hours=2))
        self.assertEqual(first.signal.status, "expired")
        second = self.engine.ingest_decision(
            self.session,
            make_scripted_decision(
                index=0,
                direction=Direction.SHORT,
                stop_loss=102.0,
                strategy_cls=AltScriptedStrategy,
            ),
        )
        self.assertEqual(second.status, "created")


class TestExpiryInvalidationTrigger(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def test_sweep_expired_expires_only_live_signals_at_deadline(self) -> None:
        created = T0
        expires = created + timedelta(hours=1)
        active = persist_signal(
            self.session, status="active", created_at=created, expires_at=expires
        )
        new = persist_signal(self.session, status="new", created_at=created, expires_at=expires)
        triggered = persist_signal(
            self.session, status="triggered", created_at=created, expires_at=expires
        )
        self.session.commit()

        self.assertEqual(sweep_expired(self.session, expires - timedelta(seconds=1)), [])
        self.assertEqual(active.status, "active")

        changes = sweep_expired(self.session, expires)
        self.assertEqual({c.signal_id for c in changes}, {int(active.id), int(new.id)})
        self.assertEqual(active.status, "expired")
        self.assertEqual(new.status, "expired")
        self.assertEqual(triggered.status, "triggered")
        # second sweep is a no-op
        self.assertEqual(sweep_expired(self.session, expires + timedelta(hours=1)), [])

    def test_apply_price_triggers_inside_entry_zone(self) -> None:
        sig = persist_signal(
            self.session,
            status="active",
            entry_zone_low=99.0,
            entry_zone_high=101.0,
            entry_price=None,
            created_at=T0,
            expires_at=T0 + timedelta(hours=1),
        )
        self.session.commit()
        # outside zone: no change
        self.assertEqual(apply_price(self.session, "BTC/USDT", 102.0, T0 + timedelta(minutes=1)), [])
        self.assertEqual(sig.status, "active")
        changes = apply_price(self.session, "BTC/USDT", 100.5, T0 + timedelta(minutes=2))
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].to_status, "triggered")
        self.assertEqual(sig.status, "triggered")
        self.assertAlmostEqual(sig.entry_price, 100.5)

    def test_apply_price_invalidates_long_and_short(self) -> None:
        long_sig = persist_signal(
            self.session,
            direction="long",
            status="active",
            invalidation=98.0,
            created_at=T0,
            expires_at=T0 + timedelta(hours=1),
        )
        short_sig = persist_signal(
            self.session,
            direction="short",
            symbol="ETH/USDT",
            entry_price=100.0,
            stop_loss=102.0,
            tp1=95.0,
            tp2=90.0,
            tp3=85.0,
            invalidation=102.0,
            status="active",
            created_at=T0,
            expires_at=T0 + timedelta(hours=1),
        )
        self.session.commit()
        changes = apply_price(self.session, "BTC/USDT", 98.0, T0 + timedelta(minutes=1))
        self.assertEqual(changes[0].to_status, "invalidated")
        self.assertEqual(long_sig.status, "invalidated")
        changes2 = apply_price(self.session, "ETH/USDT", 102.0, T0 + timedelta(minutes=1))
        self.assertEqual(changes2[0].to_status, "invalidated")
        self.assertEqual(short_sig.status, "invalidated")

    def test_apply_price_expires_before_triggering_after_deadline(self) -> None:
        expires = T0 + timedelta(hours=1)
        sig = persist_signal(
            self.session,
            status="active",
            entry_price=None,
            created_at=T0,
            expires_at=expires,
        )
        self.session.commit()
        changes = apply_price(self.session, "BTC/USDT", 100.0, expires)
        self.assertEqual(changes[0].to_status, "expired")
        self.assertEqual(sig.status, "expired")

    def test_process_bar_invalidation_uses_bar_extreme(self) -> None:
        sig = persist_signal(
            self.session,
            status="active",
            invalidation=98.0,
            created_at=T0,
            expires_at=T0 + timedelta(hours=2),
        )
        self.session.commit()
        bar = Candle(
            ts=T0 + timedelta(hours=1),
            open=100.0,
            high=100.5,
            low=97.9,
            close=100.0,
            volume=10.0,
        )
        changes = process_bar(self.session, "BTC/USDT", "1h", bar)
        self.assertEqual(changes[0].to_status, "invalidated")
        self.assertEqual(sig.status, "invalidated")

    def test_process_bar_triggers_on_zone_overlap_with_boundary_price(self) -> None:
        sig = persist_signal(
            self.session,
            status="active",
            entry_price=None,
            entry_zone_low=99.0,
            entry_zone_high=101.0,
            created_at=T0,
            expires_at=T0 + timedelta(hours=2),
        )
        self.session.commit()
        # open above the zone, trades down through entry_high 101 -> fill at 101
        bar = Candle(
            ts=T0 + timedelta(hours=1),
            open=103.0,
            high=104.0,
            low=100.5,
            close=101.5,
            volume=10.0,
        )
        changes = process_bar(self.session, "BTC/USDT", "1h", bar)
        self.assertEqual(changes[0].to_status, "triggered")
        self.assertAlmostEqual(sig.entry_price, 101.0)

    def test_process_bar_expires_when_bar_closes_after_deadline(self) -> None:
        sig = persist_signal(
            self.session,
            status="active",
            entry_price=None,
            created_at=T0,
            expires_at=T0 + timedelta(hours=1),
        )
        self.session.commit()
        # bar does not touch the 99-101 zone
        bar = Candle(
            ts=T0 + timedelta(hours=1),
            open=110.0,
            high=112.0,
            low=108.0,
            close=111.0,
            volume=10.0,
        )
        changes = process_bar(self.session, "BTC/USDT", "1h", bar)
        self.assertEqual(changes[0].to_status, "expired")
        self.assertEqual(sig.status, "expired")


if __name__ == "__main__":
    unittest.main()
