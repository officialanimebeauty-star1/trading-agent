"""Shared test helpers: fixture loading and throwaway SQLite engines."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from olamyad_agent.db.base import Base

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# 2026-12-01T00:00:00Z in epoch milliseconds
FIXTURE_START = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
FIXTURE_START_MS = 1796083200000
MINUTE_MS = 60_000


def load_candle_rows() -> list[list[float]]:
    data = json.loads((FIXTURES / "candles_btc_usdt_1m.json").read_text())
    return data["rows"]


def make_sqlite_engine():
    engine = create_engine("sqlite://", future=True)
    Base.metadata.create_all(engine)
    return engine


def make_session(engine=None) -> Session:
    engine = engine or make_sqlite_engine()
    return Session(engine, expire_on_commit=False, future=True)
