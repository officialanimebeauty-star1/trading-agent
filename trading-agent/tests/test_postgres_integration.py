"""Optional Postgres integration test. Skips cleanly when Postgres/psycopg is unavailable."""

from __future__ import annotations

import os
import unittest

try:
    import psycopg  # noqa: F401
    _HAVE_PSYCOPG = True
except Exception:  # pragma: no cover
    _HAVE_PSYCOPG = False

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://olamyad:olamyad@localhost:5432/olamyad"
)


@unittest.skipUnless(_HAVE_PSYCOPG, "psycopg not installed; Postgres integration test skipped")
class TestPostgresIntegration(unittest.TestCase):
    def setUp(self) -> None:
        from sqlalchemy import create_engine

        try:
            self.engine = create_engine(TEST_DB_URL, connect_args={"connect_timeout": 1}, future=True)
            with self.engine.connect():
                pass
        except Exception as exc:  # unreachable server, bad creds, etc.
            self.skipTest(f"Postgres unreachable at {TEST_DB_URL}: {exc}")

    def tearDown(self) -> None:
        if getattr(self, "engine", None) is not None:
            self.engine.dispose()

    def test_candles_upsert_on_conflict(self) -> None:
        from sqlalchemy.orm import Session

        from olamyad_agent.data.normalization import normalize_rows
        from olamyad_agent.data.schemas import Timeframe
        from olamyad_agent.data.storage import get_candles, upsert_candles
        from olamyad_agent.db.base import Base
        from tests.support import load_candle_rows

        Base.metadata.create_all(self.engine)
        candles = normalize_rows(load_candle_rows())
        with Session(self.engine, future=True) as session:
            upsert_candles(session, "pgtest", "BTC/USDT", Timeframe.M1, candles[:3])
            upsert_candles(session, "pgtest", "BTC/USDT", Timeframe.M1, candles[:3])
            session.commit()
            rows = get_candles(session, "pgtest", "BTC/USDT", Timeframe.M1)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0].ts, candles[0].ts)


if __name__ == "__main__":
    unittest.main()
