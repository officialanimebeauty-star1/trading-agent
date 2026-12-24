"""ORM models for the trading agent (Phase 0-1).

Table map:
- instruments        tradable symbols per venue
- candles            OHLCV keyed by (venue, symbol, timeframe, ts)
- features           feature snapshot per (venue, symbol, timeframe, ts, feature_set_version)
- strategies         versioned strategy configs
- signals            emitted signals with full rationale
- orders             order intents / live orders (idempotent)
- fills              executions linked to orders
- positions          open/closed positions
- audit_log          decisions, order events, config changes (audit trail)
- equity_snapshots   equity curve samples
- model_versions     trained model registry (ML filter etc.)
- system_state       singleton: kill switch + active mode (survives restarts)
- eval_reports       persisted live / weekly-review evaluation reports (Phase 6)
- strategy_review_queue  proposed strategy parameter changes gated by human approval (Phase 6)
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import (
    Boolean,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from .base import JSONType, Price, TimestampTZ, Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SignalDirection(str, Enum):
    LONG = "long"
    SHORT = "short"


class SignalStatus(str, Enum):
    NEW = "new"
    ACTIVE = "active"
    TRIGGERED = "triggered"
    EXECUTED = "executed"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"
    REJECTED = "rejected"


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderStatus(str, Enum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class PositionStatus(str, Enum):
    OPEN = "open"
    CLOSED = "closed"


class Instrument(Base):
    __tablename__ = "instruments"
    __table_args__ = (UniqueConstraint("venue", "symbol", name="uq_instruments_venue_symbol"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    venue = Column(String(40), nullable=False)
    symbol = Column(String(64), nullable=False)
    asset_class = Column(String(20), nullable=False, default="crypto")
    base = Column(String(20), nullable=True)
    quote = Column(String(20), nullable=True)
    tick_size = Column(Price, nullable=True)
    lot_step = Column(Price, nullable=True)
    min_notional = Column(Price, nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)
    updated_at = Column(TimestampTZ, nullable=False, default=utcnow, onupdate=utcnow)


class Candle(Base):
    __tablename__ = "candles"
    __table_args__ = (
        Index("ix_candles_symbol_tf_ts", "venue", "symbol", "timeframe", "ts"),
    )

    venue = Column(String(40), primary_key=True)
    symbol = Column(String(64), primary_key=True)
    timeframe = Column(String(8), primary_key=True)
    ts = Column(TimestampTZ, primary_key=True)
    open = Column(Price, nullable=False)
    high = Column(Price, nullable=False)
    low = Column(Price, nullable=False)
    close = Column(Price, nullable=False)
    volume = Column(Price, nullable=False)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)


class Feature(Base):
    __tablename__ = "features"
    __table_args__ = (
        UniqueConstraint(
            "venue", "symbol", "timeframe", "ts", "feature_set_version",
            name="uq_features_snapshot",
        ),
        Index("ix_features_symbol_tf_ts", "venue", "symbol", "timeframe", "ts"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    venue = Column(String(40), nullable=False)
    symbol = Column(String(64), nullable=False)
    timeframe = Column(String(8), nullable=False)
    ts = Column(TimestampTZ, nullable=False)
    feature_set_version = Column(String(20), nullable=False, default="v0")
    values = Column(JSONType, nullable=False, default=dict)  # the feature vector
    inputs = Column(JSONType, nullable=False, default=dict)  # raw inputs for reproducibility
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)


class Strategy(Base):
    __tablename__ = "strategies"
    __table_args__ = (UniqueConstraint("name", "version", name="uq_strategies_name_version"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(80), nullable=False)
    version = Column(Integer, nullable=False)
    description = Column(Text, nullable=False, default="")
    timeframe = Column(String(8), nullable=False)
    symbols = Column(JSONType, nullable=False, default=list)  # symbol whitelist
    params = Column(JSONType, nullable=False, default=dict)
    is_active = Column(Boolean, nullable=False, default=False)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)
    updated_at = Column(TimestampTZ, nullable=False, default=utcnow, onupdate=utcnow)

    signals = relationship("Signal", back_populates="strategy")


class Signal(Base):
    __tablename__ = "signals"
    __table_args__ = (
        Index("ix_signals_symbol_status", "symbol", "status"),
        Index("ix_signals_created", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_id = Column(Integer, ForeignKey("strategies.id"), nullable=False)
    strategy_version = Column(Integer, nullable=False)
    symbol = Column(String(64), nullable=False)
    timeframe = Column(String(8), nullable=False)
    direction = Column(String(10), nullable=False)
    status = Column(String(20), nullable=False, default=SignalStatus.NEW.value)
    entry_zone_low = Column(Price, nullable=True)
    entry_zone_high = Column(Price, nullable=True)
    entry_price = Column(Price, nullable=True)
    stop_loss = Column(Price, nullable=False)
    tp1 = Column(Price, nullable=True)
    tp2 = Column(Price, nullable=True)
    tp3 = Column(Price, nullable=True)
    rr = Column(Price, nullable=True)
    confidence = Column(Price, nullable=True)  # only shown when sample size is sufficient
    confidence_sample_size = Column(Integer, nullable=True)
    rationale = Column(JSONType, nullable=False, default=dict)  # structured: which conditions fired
    invalidation = Column(Price, nullable=True)
    expires_at = Column(TimestampTZ, nullable=True)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)
    updated_at = Column(TimestampTZ, nullable=False, default=utcnow, onupdate=utcnow)

    strategy = relationship("Strategy", back_populates="signals")


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_orders_idempotency_key"),
        Index("ix_orders_symbol_status", "symbol", "status"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(Integer, ForeignKey("signals.id"), nullable=True)
    idempotency_key = Column(String(80), nullable=False)
    venue = Column(String(40), nullable=False, default="paper")
    symbol = Column(String(64), nullable=False)
    side = Column(String(8), nullable=False)
    order_type = Column(String(20), nullable=False, default="market")
    mode = Column(String(20), nullable=False, default="manual_approval")
    quantity = Column(Price, nullable=False)
    limit_price = Column(Price, nullable=True)
    stop_loss = Column(Price, nullable=True)
    take_profit = Column(Price, nullable=True)
    status = Column(String(20), nullable=False, default=OrderStatus.PENDING.value)
    broker_order_id = Column(String(80), nullable=True)
    submitted_at = Column(TimestampTZ, nullable=True)
    filled_at = Column(TimestampTZ, nullable=True)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)
    updated_at = Column(TimestampTZ, nullable=False, default=utcnow, onupdate=utcnow)

    fills = relationship("Fill", back_populates="order")


class Fill(Base):
    __tablename__ = "fills"
    __table_args__ = (Index("ix_fills_order", "order_id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    venue_fill_id = Column(String(80), nullable=True, unique=True)
    quantity = Column(Price, nullable=False)
    price = Column(Price, nullable=False)
    fee = Column(Price, nullable=False, default=0)
    fee_currency = Column(String(16), nullable=True)
    filled_at = Column(TimestampTZ, nullable=False, default=utcnow)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)

    order = relationship("Order", back_populates="fills")


class Position(Base):
    __tablename__ = "positions"
    __table_args__ = (Index("ix_positions_status_symbol", "status", "symbol"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    venue = Column(String(40), nullable=False, default="paper")
    symbol = Column(String(64), nullable=False)
    direction = Column(String(10), nullable=False)
    quantity = Column(Price, nullable=False)
    entry_price = Column(Price, nullable=False)
    stop_loss = Column(Price, nullable=True)
    tp1 = Column(Price, nullable=True)
    tp2 = Column(Price, nullable=True)
    tp3 = Column(Price, nullable=True)
    status = Column(String(10), nullable=False, default=PositionStatus.OPEN.value)
    signal_id = Column(Integer, ForeignKey("signals.id"), nullable=True)
    opened_at = Column(TimestampTZ, nullable=False, default=utcnow)
    closed_at = Column(TimestampTZ, nullable=True)
    exit_price = Column(Price, nullable=True)
    realized_pnl = Column(Price, nullable=True)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)
    updated_at = Column(TimestampTZ, nullable=False, default=utcnow, onupdate=utcnow)


class AuditLog(Base):
    """Decision and audit trail: every risk decision, order event, config change, kill switch."""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_ts", "ts"),
        Index("ix_audit_log_entity", "entity_type", "entity_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(TimestampTZ, nullable=False, default=utcnow)
    category = Column(String(30), nullable=False)  # decision | order | order_event | config | kill_switch
    actor = Column(String(40), nullable=False, default="system")  # system | user | risk_engine | ...
    action = Column(String(60), nullable=False)
    entity_type = Column(String(40), nullable=True)
    entity_id = Column(String(80), nullable=True)
    payload = Column(JSONType, nullable=False, default=dict)
    reason = Column(Text, nullable=True)


class EquitySnapshot(Base):
    __tablename__ = "equity_snapshots"
    __table_args__ = (UniqueConstraint("ts", "source", name="uq_equity_ts_source"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(TimestampTZ, nullable=False, default=utcnow)
    equity = Column(Price, nullable=False)
    balance = Column(Price, nullable=False)
    unrealized_pnl = Column(Price, nullable=False, default=0)
    realized_pnl_day = Column(Price, nullable=False, default=0)
    source = Column(String(20), nullable=False, default="paper")  # paper | live | backtest
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)


class ModelVersion(Base):
    __tablename__ = "model_versions"
    __table_args__ = (UniqueConstraint("name", "version", name="uq_model_versions_name_version"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(80), nullable=False)
    version = Column(String(20), nullable=False)
    kind = Column(String(30), nullable=False, default="ml_filter")
    features = Column(JSONType, nullable=False, default=list)
    metrics = Column(JSONType, nullable=False, default=dict)
    artifact_path = Column(String(255), nullable=True)
    trained_at = Column(TimestampTZ, nullable=True)
    is_active = Column(Boolean, nullable=False, default=False)
    notes = Column(Text, nullable=True)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)


class SystemState(Base):
    """Single-row table (id=1): kill switch and active mode survive restarts."""

    __tablename__ = "system_state"

    id = Column(Integer, primary_key=True, default=1)
    kill_switch_engaged = Column(Boolean, nullable=False, default=False)
    kill_switch_reason = Column(Text, nullable=True)
    kill_switch_engaged_at = Column(TimestampTZ, nullable=True)
    active_mode = Column(String(20), nullable=False, default="signal")
    execution_mode = Column(String(20), nullable=False, default="manual_approval")
    updated_at = Column(TimestampTZ, nullable=False, default=utcnow, onupdate=utcnow)


class EvalReport(Base):
    """Persisted evaluation report (Phase 6).

    ``report_type`` is ``live`` (evaluator run over recorded positions and
    equity), ``weekly_review`` (weekly review job summary), ``backtest`` or
    ``oos`` (stored reference metrics used as a drift baseline).
    """

    __tablename__ = "eval_reports"
    __table_args__ = (Index("ix_eval_reports_type_created", "report_type", "created_at"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    report_type = Column(String(30), nullable=False, default="live")
    strategy_name = Column(String(80), nullable=True)
    symbol = Column(String(64), nullable=True)
    window_start = Column(TimestampTZ, nullable=True)
    window_end = Column(TimestampTZ, nullable=True)
    trade_count = Column(Integer, nullable=False, default=0)
    sample_size = Column(Integer, nullable=False, default=0)
    insufficient_data = Column(Boolean, nullable=False, default=False)
    metrics = Column(JSONType, nullable=False, default=dict)
    payload = Column(JSONType, nullable=False, default=dict)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)


class StrategyReviewItem(Base):
    """One proposed strategy parameter change moving through the review gate.

    Lifecycle: ``proposed`` -> ``awaiting_approval`` (after backtest,
    walk-forward and out-of-sample validation) -> ``approved`` or ``rejected``.
    Only ``approved`` items ever change the live strategy parameters, and every
    transition is written to ``audit_log``.
    """

    __tablename__ = "strategy_review_queue"
    __table_args__ = (Index("ix_review_queue_status", "status"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    strategy_name = Column(String(80), nullable=False)
    status = Column(String(24), nullable=False, default="proposed")
    source = Column(String(40), nullable=False, default="manual")
    rationale = Column(Text, nullable=False, default="")
    proposed_by = Column(String(40), nullable=False, default="system")
    current_params = Column(JSONType, nullable=False, default=dict)
    requested_changes = Column(JSONType, nullable=False, default=dict)
    proposed_params = Column(JSONType, nullable=False, default=dict)
    validation = Column(JSONType, nullable=False, default=dict)
    backtest_report = Column(JSONType, nullable=False, default=dict)
    walk_forward_report = Column(JSONType, nullable=False, default=dict)
    oos_report = Column(JSONType, nullable=False, default=dict)
    created_at = Column(TimestampTZ, nullable=False, default=utcnow)
    updated_at = Column(TimestampTZ, nullable=False, default=utcnow, onupdate=utcnow)
    validated_at = Column(TimestampTZ, nullable=True)
    decided_at = Column(TimestampTZ, nullable=True)
    decided_by = Column(String(40), nullable=True)
    decision_note = Column(Text, nullable=True)
    applied_strategy_version = Column(Integer, nullable=True)
