"""SQLAlchemy declarative base and cross-dialect column types.

Models use classic declarative style so the same code runs on SQLAlchemy 1.4.52
(the sandbox version) and SQLAlchemy 2.x, while using 2.0-style queries
(select(), session.get(), insert().on_conflict_do_update()).

Postgres gets JSONB and timestamptz; SQLite (tests) gets JSON and naive-UTC
timestamps. Numeric money/price columns become REAL on SQLite to avoid Decimal
warnings there; Postgres keeps NUMERIC(18, 8).
"""

from __future__ import annotations

from sqlalchemy import BigInteger, DateTime, Float, Integer, JSON, Numeric
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import declarative_base

Base = declarative_base()

# JSONB on Postgres, plain JSON elsewhere (SQLite in tests).
JSONType = JSON().with_variant(JSONB(), "postgresql")

# Use on every JSON column so `with_variant` is applied consistently.
TimestampTZ = DateTime(timezone=True)

BigIntPK = BigInteger().with_variant(Integer, "sqlite")

# Prices / quantities: exact NUMERIC(18, 8) on Postgres, float on SQLite.
Price = Numeric(18, 8).with_variant(Float(), "sqlite")
