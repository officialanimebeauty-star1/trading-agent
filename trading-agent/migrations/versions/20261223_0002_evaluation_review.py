"""evaluation reports and strategy review queue (Phase 6)

Revision ID: 20261223_0002
Revises: 20261223_0001
Create Date: 2026-12-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from olamyad_agent.db.base import JSONType, TimestampTZ

revision = "20261223_0002"
down_revision = "20261223_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "eval_reports",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("report_type", sa.String(30), nullable=False),
        sa.Column("strategy_name", sa.String(80), nullable=True),
        sa.Column("symbol", sa.String(64), nullable=True),
        sa.Column("window_start", TimestampTZ, nullable=True),
        sa.Column("window_end", TimestampTZ, nullable=True),
        sa.Column("trade_count", sa.Integer(), nullable=False),
        sa.Column("sample_size", sa.Integer(), nullable=False),
        sa.Column("insufficient_data", sa.Boolean(), nullable=False),
        sa.Column("metrics", JSONType, nullable=False),
        sa.Column("payload", JSONType, nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
    )
    op.create_index("ix_eval_reports_type_created", "eval_reports", ["report_type", "created_at"])

    op.create_table(
        "strategy_review_queue",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("strategy_name", sa.String(80), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("proposed_by", sa.String(40), nullable=False),
        sa.Column("current_params", JSONType, nullable=False),
        sa.Column("requested_changes", JSONType, nullable=False),
        sa.Column("proposed_params", JSONType, nullable=False),
        sa.Column("validation", JSONType, nullable=False),
        sa.Column("backtest_report", JSONType, nullable=False),
        sa.Column("walk_forward_report", JSONType, nullable=False),
        sa.Column("oos_report", JSONType, nullable=False),
        sa.Column("created_at", TimestampTZ, nullable=False),
        sa.Column("updated_at", TimestampTZ, nullable=False),
        sa.Column("validated_at", TimestampTZ, nullable=True),
        sa.Column("decided_at", TimestampTZ, nullable=True),
        sa.Column("decided_by", sa.String(40), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("applied_strategy_version", sa.Integer(), nullable=True),
    )
    op.create_index("ix_review_queue_status", "strategy_review_queue", ["status"])


def downgrade() -> None:
    op.drop_index("ix_review_queue_status", table_name="strategy_review_queue")
    op.drop_table("strategy_review_queue")
    op.drop_index("ix_eval_reports_type_created", table_name="eval_reports")
    op.drop_table("eval_reports")
