# Data model and migration

## Tables (14)

| Table | Key | Notes |
|---|---|---|
| instruments | unique (venue, symbol) | tick_size, lot_step, min_notional, active |
| candles | PK (venue, symbol, timeframe, ts) | OHLCV NUMERIC(18,8), index on symbol/timeframe/ts |
| features | unique (venue, symbol, timeframe, ts, feature_set_version) | JSONB `values` + `inputs` for reproducibility |
| strategies | unique (name, version) | JSONB symbols whitelist + params, timeframe, is_active |
| signals | id | strategy_id + strategy_version, direction, status, entry zone, SL, TP1-3, rr, confidence + sample size, JSONB rationale, invalidation, expires_at |
| orders | unique idempotency_key | side, type, mode, qty, SL/TP, status, broker_order_id |
| fills | unique venue_fill_id | order_id, qty, price, fee |
| positions | id | symbol, direction, qty, entry, SL/TP1-3, status, realized_pnl |
| audit_log | id, indexed ts | category, actor, action, entity_type/id, JSONB payload, reason |
| equity_snapshots | unique (ts, source) | equity, balance, unrealized_pnl, realized_pnl_day |
| model_versions | unique (name, version) | features, metrics JSONB, artifact_path, is_active |
| system_state | PK id=1 | kill_switch_engaged/reason/at, active_mode, execution_mode |
| eval_reports | id | Phase 6 persisted evaluation/weekly-review reports (metrics + payload JSONB) |
| strategy_review_queue | id | Phase 6 parameter-change review: proposal, validation report, status, audit trail |

## Postgres vs SQLite types

`db/base.py` uses `.with_variant(...)`:
- `JSONType`: JSONB on PostgreSQL, JSON on SQLite.
- `Price`: NUMERIC(18, 8) on PostgreSQL, REAL on SQLite (avoids Decimal conversion warnings in tests).
- `TimestampTZ`: `timestamptz` on PostgreSQL; SQLite stores naive UTC and the storage layer re-attaches UTC.

## Migration

`migrations/versions/20261223_0001_initial.py` creates the initial 12 tables/indexes/constraints
with a full `downgrade()`; `migrations/versions/20261223_0002_evaluation_review.py` adds
`eval_reports` and `strategy_review_queue` (Phase 6). Run with `alembic upgrade head` once Postgres and alembic are available.
`tests/test_migration.py` runs the migration against SQLite via an `alembic.op` shim and asserts
table and column parity with the ORM metadata.
