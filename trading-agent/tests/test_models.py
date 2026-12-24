from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from olamyad_agent.db.models import (
    AuditLog,
    Candle,
    EquitySnapshot,
    Feature,
    Fill,
    Instrument,
    ModelVersion,
    Order,
    Position,
    Signal,
    Strategy,
    SystemState,
)
from tests.support import make_session, make_sqlite_engine

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)

EXPECTED_TABLES = {
    "instruments",
    "candles",
    "features",
    "strategies",
    "signals",
    "orders",
    "fills",
    "positions",
    "audit_log",
    "equity_snapshots",
    "model_versions",
    "system_state",
    "eval_reports",
    "strategy_review_queue",
}


class TestSchema(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_all_tables_created(self) -> None:
        names = set(inspect(self.engine).get_table_names())
        self.assertEqual(names, EXPECTED_TABLES)

    def test_candle_composite_primary_key(self) -> None:
        pk = inspect(self.engine).get_pk_constraint("candles")
        self.assertEqual(pk["constrained_columns"], ["venue", "symbol", "timeframe", "ts"])

    def test_instrument_roundtrip(self) -> None:
        self.session.add(
            Instrument(venue="olymptrade", symbol="EUR/USD", asset_class="forex", base="EUR", quote="USD")
        )
        self.session.commit()
        inst = self.session.scalars(select(Instrument)).one()
        self.assertEqual(inst.symbol, "EUR/USD")
        self.assertTrue(inst.active)
        self.assertIsNotNone(inst.created_at)

    def test_instrument_unique_venue_symbol(self) -> None:
        for _ in range(2):
            self.session.add(Instrument(venue="binance", symbol="BTC/USDT", asset_class="crypto"))
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_strategy_and_signal_with_rationale_json(self) -> None:
        strategy = Strategy(
            name="trend_pullback",
            version=1,
            description="pullback in uptrend",
            timeframe="15m",
            symbols=["BTC/USDT"],
            params={"ema_fast": 20, "ema_slow": 50},
            is_active=True,
        )
        self.session.add(strategy)
        self.session.flush()
        signal = Signal(
            strategy_id=strategy.id,
            strategy_version=1,
            symbol="BTC/USDT",
            timeframe="15m",
            direction="long",
            entry_price=60000,
            stop_loss=59500,
            tp1=61000,
            tp2=61500,
            tp3=62500,
            rr=2.0,
            confidence=None,
            confidence_sample_size=12,
            rationale={"conditions": [{"name": "ema_trend", "passed": True}], "regime": "trending"},
            invalidation=59200,
            expires_at=NOW + timedelta(hours=4),
        )
        self.session.add(signal)
        self.session.commit()
        loaded = self.session.scalars(select(Signal)).one()
        self.assertEqual(loaded.rationale["regime"], "trending")
        self.assertEqual(loaded.strategy_version, 1)
        self.assertEqual(loaded.status, "new")

    def test_order_idempotency_key_is_unique(self) -> None:
        self.session.add(Order(idempotency_key="sig-1-entry", symbol="BTC/USDT", side="buy", quantity=0.01))
        self.session.commit()
        self.session.add(Order(idempotency_key="sig-1-entry", symbol="BTC/USDT", side="buy", quantity=0.01))
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_fill_linked_to_order(self) -> None:
        order = Order(idempotency_key="k1", symbol="BTC/USDT", side="buy", quantity=0.01)
        self.session.add(order)
        self.session.flush()
        self.session.add(Fill(order_id=order.id, quantity=0.01, price=60000, fee=0.6, fee_currency="USDT"))
        self.session.commit()
        loaded = self.session.scalars(select(Order)).one()
        self.assertEqual(len(loaded.fills), 1)
        self.assertEqual(loaded.fills[0].price, 60000)

    def test_position_and_equity_snapshot(self) -> None:
        self.session.add(
            Position(venue="paper", symbol="EUR/USD", direction="short", quantity=0.1, entry_price=1.085, stop_loss=1.09)
        )
        self.session.add(EquitySnapshot(ts=NOW, equity=10000, balance=10000, source="paper"))
        self.session.commit()
        pos = self.session.scalars(select(Position)).one()
        self.assertEqual(pos.status, "open")
        snap = self.session.scalars(select(EquitySnapshot)).one()
        self.assertEqual(snap.equity, 10000)

        # same ts + source is rejected
        self.session.add(EquitySnapshot(ts=NOW, equity=10001, balance=10001, source="paper"))
        with self.assertRaises(IntegrityError):
            self.session.commit()
        self.session.rollback()

    def test_audit_log_payload(self) -> None:
        self.session.add(
            AuditLog(category="decision", actor="risk_engine", action="reject", payload={"codes": ["daily_loss_limit"]})
        )
        self.session.commit()
        row = self.session.scalars(select(AuditLog)).one()
        self.assertEqual(row.payload["codes"], ["daily_loss_limit"])

    def test_feature_and_model_version(self) -> None:
        self.session.add(
            Feature(
                venue="binance",
                symbol="BTC/USDT",
                timeframe="1h",
                ts=NOW,
                values={"rsi": 55.2},
                inputs={"close": [60000, 60100]},
            )
        )
        self.session.add(ModelVersion(name="setup_filter", version="1", metrics={"auc": 0.61}))
        self.session.commit()
        feat = self.session.scalars(select(Feature)).one()
        self.assertEqual(feat.values["rsi"], 55.2)

    def test_system_state_single_row_defaults(self) -> None:
        self.session.add(SystemState(id=1))
        self.session.commit()
        state = self.session.get(SystemState, 1)
        self.assertFalse(state.kill_switch_engaged)
        self.assertEqual(state.active_mode, "signal")

    def test_candle_storage_roundtrip(self) -> None:
        self.session.add(
            Candle(
                venue="binance",
                symbol="BTC/USDT",
                timeframe="1m",
                ts=NOW,
                open=60000,
                high=60100,
                low=59900,
                close=60050,
                volume=12.5,
            )
        )
        self.session.commit()
        row = self.session.scalars(select(Candle)).one()
        self.assertEqual(row.close, 60050)


if __name__ == "__main__":
    unittest.main()
