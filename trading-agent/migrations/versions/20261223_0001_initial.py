"""initial schema: instruments, candles, features, strategies, signals, orders, fills, positions,
audit_log, equity_snapshots, model_versions, system_state

Revision ID: 20261223_0001
Revises:
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from olamyad_agent.db.base import JSONType, Price, TimestampTZ

revision = "20261223_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "instruments",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("venue", sa.String(40), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("asset_class", sa.String(20), nullable=False),
        sa.Column("base", sa.String(20), nullable=True),
        sa.Column("quote", sa.String(20), nullable=True),
        sa.Column("tick_size", Price, nullable=True),
        sa.Column("lot_step", Price, nullable=True),
        sa.Column("min_notional", Price, nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.Column("updated_at", TimestampTZ, nullable=False),
        sa.UniqueConstraint("venue", "symbol", name="uq_instruments_venue_symbol"),
    )

    op.create_table(
        "candles",
        sa.Column("venue", sa.String(40), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("timeframe", sa.String(8), nullable=False),
        sa.Column("ts", TimestampTZ, nullable=False),
        sa.Column("open", Price, nullable=False),
        sa.Column("high", Price, nullable=False),
        sa.Column("low", Price, nullable=False),
        sa.Column("close", Price, nullable=False),
        sa.Column("volume", Price, nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.PrimaryKeyConstraint("venue", "symbol", "timeframe", "ts"),
    )
    op.create_index("ix_candles_symbol_tf_ts", "candles", ["venue", "symbol", "timeframe", "ts"])

    op.create_table(
        "features",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("venue", sa.String(40), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("timeframe", sa.String(8), nullable=False),
        sa.Column("ts", TimestampTZ, nullable=False),
        sa.Column("feature_set_version", sa.String(20), nullable=False),
        sa.Column("values", JSONType, nullable=False),
        sa.Column("inputs", JSONType, nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.UniqueConstraint(
            "venue", "symbol", "timeframe", "ts", "feature_set_version",
            name="uq_features_snapshot",
        ),
    )
    op.create_index("ix_features_symbol_tf_ts", "features", ["venue", "symbol", "timeframe", "ts"])

    op.create_table(
        "strategies",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("timeframe", sa.String(8), nullable=False),
        sa.Column("symbols", JSONType, nullable=False),
        sa.Column("params", JSONType, nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.Column("updated_at", TimestampTZ, nullable=False),
        sa.UniqueConstraint("name", "version", name="uq_strategies_name_version"),
    )

    op.create_table(
        "signals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("strategy_id", sa.Integer(), sa.ForeignKey("strategies.id"), nullable=False),
        sa.Column("strategy_version", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("timeframe", sa.String(8), nullable=False),
        sa.Column("direction", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("entry_zone_low", Price, nullable=True),
        sa.Column("entry_zone_high", Price, nullable=True),
        sa.Column("entry_price", Price, nullable=True),
        sa.Column("stop_loss", Price, nullable=False),
        sa.Column("tp1", Price, nullable=True),
        sa.Column("tp2", Price, nullable=True),
        sa.Column("tp3", Price, nullable=True),
        sa.Column("rr", Price, nullable=True),
        sa.Column("confidence", Price, nullable=True),
        sa.Column("confidence_sample_size", sa.Integer(), nullable=True),
        sa.Column("rationale", JSONType, nullable=False),
        sa.Column("invalidation", Price, nullable=True),
        sa.Column("expires_at", TimestampTZ, nullable=True),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.Column("updated_at", TimestampTZ, nullable=False),
    )
    op.create_index("ix_signals_symbol_status", "signals", ["symbol", "status"])
    op.create_index("ix_signals_created", "signals", ["created_at"])

    op.create_table(
        "orders",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("signal_id", sa.Integer(), sa.ForeignKey("signals.id"), nullable=True),
        sa.Column("idempotency_key", sa.String(80), nullable=False),
        sa.Column("venue", sa.String(40), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("order_type", sa.String(20), nullable=False),
        sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("quantity", Price, nullable=False),
        sa.Column("limit_price", Price, nullable=True),
        sa.Column("stop_loss", Price, nullable=True),
        sa.Column("take_profit", Price, nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("broker_order_id", sa.String(80), nullable=True),
        sa.Column("submitted_at", TimestampTZ, nullable=True),
        sa.Column("filled_at", TimestampTZ, nullable=True),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.Column("updated_at", TimestampTZ, nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_orders_idempotency_key"),
    )
    op.create_index("ix_orders_symbol_status", "orders", ["symbol", "status"])

    op.create_table(
        "fills",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("venue_fill_id", sa.String(80), nullable=True, unique=True),
        sa.Column("quantity", Price, nullable=False),
        sa.Column("price", Price, nullable=False),
        sa.Column("fee", Price, nullable=False),
        sa.Column("fee_currency", sa.String(16), nullable=True),
        sa.Column("filled_at", TimestampTZ, nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
    )
    op.create_index("ix_fills_order", "fills", ["order_id"])

    op.create_table(
        "positions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("venue", sa.String(40), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("direction", sa.String(10), nullable=False),
        sa.Column("quantity", Price, nullable=False),
        sa.Column("entry_price", Price, nullable=False),
        sa.Column("stop_loss", Price, nullable=True),
        sa.Column("tp1", Price, nullable=True),
        sa.Column("tp2", Price, nullable=True),
        sa.Column("tp3", Price, nullable=True),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("signal_id", sa.Integer(), sa.ForeignKey("signals.id"), nullable=True),
        sa.Column("opened_at", TimestampTZ, nullable=False),
        sa.Column("closed_at", TimestampTZ, nullable=True),
        sa.Column("exit_price", Price, nullable=True),
        sa.Column("realized_pnl", Price, nullable=True),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.Column("updated_at", TimestampTZ, nullable=False),
    )
    op.create_index("ix_positions_status_symbol", "positions", ["status", "symbol"])

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("ts", TimestampTZ, nullable=False),
        sa.Column("category", sa.String(30), nullable=False),
        sa.Column("actor", sa.String(40), nullable=False),
        sa.Column("action", sa.String(60), nullable=False),
        sa.Column("entity_type", sa.String(40), nullable=True),
        sa.Column("entity_id", sa.String(80), nullable=True),
        sa.Column("payload", JSONType, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
    )
    op.create_index("ix_audit_log_ts", "audit_log", ["ts"])
    op.create_index("ix_audit_log_entity", "audit_log", ["entity_type", "entity_id"])

    op.create_table(
        "equity_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("ts", TimestampTZ, nullable=False),
        sa.Column("equity", Price, nullable=False),
        sa.Column("balance", Price, nullable=False),
        sa.Column("unrealized_pnl", Price, nullable=False),
        sa.Column("realized_pnl_day", Price, nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.UniqueConstraint("ts", "source", name="uq_equity_ts_source"),
    )

    op.create_table(
        "model_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("version", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("features", JSONType, nullable=False),
        sa.Column("metrics", JSONType, nullable=False),
        sa.Column("artifact_path", sa.String(255), nullable=True),
        sa.Column("trained_at", TimestampTZ, nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.UniqueConstraint("name", "version", name="uq_model_versions_name_version"),
    )

    op.create_table(
        "system_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kill_switch_engaged", sa.Boolean(), nullable=False),
        sa.Column("kill_switch_reason", sa.Text(), nullable=True),
        sa.Column("kill_switch_engaged_at", TimestampTZ, nullable=True),
        sa.Column("active_mode", sa.String(20), nullable=False),
        sa.Column("execution_mode", sa.String(20), nullable=False),
        sa.Column("updated_at", TimestampTZ, nullable=False),
    )


def downgrade() -> None:
    for table in (
        "system_state",
        "model_versions",
        "equity_snapshots",
        "audit_log",
        "positions",
        "fills",
        "orders",
        "signals",
        "strategies",
        "features",
        "candles",
        "instruments",
    ):
        op.drop_table(table)
