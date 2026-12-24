from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.data.gaps import find_gaps
from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Candle, Timeframe
from olamyad_agent.data.storage import (
    find_stored_gaps,
    get_candles,
    latest_candle_ts,
    stored_data_is_stale,
    upsert_candles,
)
from tests.support import FIXTURE_START, load_candle_rows, make_session, make_sqlite_engine

VENUE = "binance"
SYMBOL = "BTC/USDT"


class TestCandleStorage(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)
        self.candles = normalize_rows(load_candle_rows())

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_upsert_and_read_back(self) -> None:
        n = upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, self.candles)
        self.session.commit()
        self.assertEqual(n, 12)
        rows = get_candles(self.session, VENUE, SYMBOL, Timeframe.M1)
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0].ts, FIXTURE_START)
        self.assertEqual(rows[0].ts.tzinfo, timezone.utc)
        self.assertEqual(rows[0].open, self.candles[0].open)
        self.assertEqual(rows[-1].close, self.candles[-1].close)

    def test_upsert_is_idempotent_and_updates_on_conflict(self) -> None:
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, self.candles)
        self.session.commit()

        updated_first = Candle(
            ts=self.candles[0].ts,
            open=self.candles[0].open,
            high=self.candles[0].high + 50,
            low=self.candles[0].low,
            close=self.candles[0].close,
            volume=99.0,
        )
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, [updated_first, updated_first])
        self.session.commit()

        rows = get_candles(self.session, VENUE, SYMBOL, Timeframe.M1)
        self.assertEqual(len(rows), 12)  # no duplicates
        self.assertEqual(rows[0].high, updated_first.high)
        self.assertEqual(rows[0].volume, 99.0)

    def test_key_isolation_by_venue_symbol_timeframe(self) -> None:
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, self.candles[:2])
        upsert_candles(self.session, "bybit", SYMBOL, Timeframe.M1, self.candles[:1])
        upsert_candles(self.session, VENUE, "ETH/USDT", Timeframe.M1, self.candles[:1])
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M5, self.candles[:1])
        self.session.commit()

        self.assertEqual(len(get_candles(self.session, VENUE, SYMBOL, Timeframe.M1)), 2)
        self.assertEqual(len(get_candles(self.session, "bybit", SYMBOL, Timeframe.M1)), 1)
        self.assertEqual(len(get_candles(self.session, VENUE, "ETH/USDT", Timeframe.M1)), 1)
        self.assertEqual(len(get_candles(self.session, VENUE, SYMBOL, Timeframe.M5)), 1)

    def test_range_filter_and_limit(self) -> None:
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, self.candles)
        self.session.commit()
        start = FIXTURE_START + timedelta(minutes=2)
        end = FIXTURE_START + timedelta(minutes=5)
        rows = get_candles(self.session, VENUE, SYMBOL, Timeframe.M1, start=start, end=end)
        self.assertEqual([r.ts for r in rows], [start + timedelta(minutes=i) for i in range(4)])
        limited = get_candles(self.session, VENUE, SYMBOL, Timeframe.M1, limit=3)
        self.assertEqual(len(limited), 3)
        self.assertEqual(limited[0].ts, FIXTURE_START)

    def test_latest_ts(self) -> None:
        self.assertIsNone(latest_candle_ts(self.session, VENUE, SYMBOL, Timeframe.M1))
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, self.candles)
        self.session.commit()
        latest = latest_candle_ts(self.session, VENUE, SYMBOL, Timeframe.M1)
        self.assertEqual(latest, self.candles[-1].ts)
        self.assertEqual(latest.tzinfo, timezone.utc)

    def test_find_stored_gaps(self) -> None:
        # drop bars 4 and 5 from the 12-bar fixture
        subset = self.candles[:4] + self.candles[6:]
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, subset)
        self.session.commit()
        gaps = find_stored_gaps(
            self.session, VENUE, SYMBOL, Timeframe.M1,
            start=self.candles[0].ts, end=self.candles[-1].ts,
        )
        expected = find_gaps([c.ts for c in subset], Timeframe.M1, self.candles[0].ts, self.candles[-1].ts)
        self.assertEqual(gaps, expected)
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0].start, self.candles[4].ts)
        self.assertEqual(gaps[0].end, self.candles[5].ts)
        self.assertEqual(gaps[0].missing_bars, 2)

    def test_staleness_from_storage(self) -> None:
        self.assertTrue(stored_data_is_stale(self.session, VENUE, SYMBOL, Timeframe.M1, now=FIXTURE_START))
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, self.candles)
        self.session.commit()
        last = self.candles[-1].ts
        self.assertFalse(stored_data_is_stale(self.session, VENUE, SYMBOL, Timeframe.M1, now=last + timedelta(minutes=1)))
        self.assertTrue(stored_data_is_stale(self.session, VENUE, SYMBOL, Timeframe.M1, now=last + timedelta(minutes=5)))

    def test_upsert_large_batch_chunks(self) -> None:
        big = [
            Candle(
                ts=FIXTURE_START + timedelta(minutes=i),
                open=100.0, high=101.0, low=99.0, close=100.5, volume=1.0,
            )
            for i in range(1200)
        ]
        n = upsert_candles(self.session, VENUE, "ETH/USDT", Timeframe.M1, big)
        self.session.commit()
        self.assertEqual(n, 1200)
        rows = get_candles(self.session, VENUE, "ETH/USDT", Timeframe.M1)
        self.assertEqual(len(rows), 1200)
        self.assertEqual(rows[0].ts, FIXTURE_START)
        self.assertEqual(rows[-1].ts, FIXTURE_START + timedelta(minutes=1199))

    def test_upsert_empty_list(self) -> None:
        self.assertEqual(upsert_candles(self.session, VENUE, SYMBOL, Timeframe.M1, []), 0)


if __name__ == "__main__":
    unittest.main()
