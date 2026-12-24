from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.data.normalization import (
    CandleValidationError,
    ms_to_datetime,
    normalize_row,
    normalize_rows,
    normalize_symbol,
    validate_candle,
)
from olamyad_agent.data.schemas import Candle, Timeframe
from tests.support import FIXTURE_START_MS, MINUTE_MS, load_candle_rows


class TestTimeframe(unittest.TestCase):
    def test_seconds(self) -> None:
        self.assertEqual(Timeframe.M1.seconds, 60)
        self.assertEqual(Timeframe.M5.seconds, 300)
        self.assertEqual(Timeframe.M15.seconds, 900)
        self.assertEqual(Timeframe.H1.seconds, 3600)
        self.assertEqual(Timeframe.H4.seconds, 14400)
        self.assertEqual(Timeframe.D1.seconds, 86400)
        self.assertEqual(Timeframe.H1.milliseconds, 3_600_000)

    def test_parse_aliases(self) -> None:
        self.assertEqual(Timeframe.parse("1m"), Timeframe.M1)
        self.assertEqual(Timeframe.parse("1H"), Timeframe.H1)
        self.assertEqual(Timeframe.parse("60m"), Timeframe.H1)
        self.assertEqual(Timeframe.parse("1D"), Timeframe.D1)
        self.assertEqual(Timeframe.parse(" 4h "), Timeframe.H4)
        with self.assertRaises(ValueError):
            Timeframe.parse("2h")


class TestCandleNormalization(unittest.TestCase):
    def test_fixture_rows_normalize_in_order(self) -> None:
        candles = normalize_rows(load_candle_rows())
        self.assertEqual(len(candles), 12)
        self.assertEqual(candles[0].ts, datetime.fromtimestamp(FIXTURE_START_MS / 1000, tz=timezone.utc))
        self.assertEqual(candles[1].ts - candles[0].ts, timedelta(minutes=1))
        self.assertTrue(all(b.ts > a.ts for a, b in zip(candles, candles[1:])))
        self.assertEqual(candles[0].open, 60000.0)
        self.assertTrue(all(c.high >= max(c.open, c.close) for c in candles))
        self.assertTrue(all(c.low <= min(c.open, c.close) for c in candles))

    def test_normalize_row_matches_canonical_fields(self) -> None:
        row = [FIXTURE_START_MS, 1.0, 1.2, 0.9, 1.1, 250.0]
        candle = normalize_row(row)
        self.assertEqual(candle.open, 1.0)
        self.assertEqual(candle.high, 1.2)
        self.assertEqual(candle.low, 0.9)
        self.assertEqual(candle.close, 1.1)
        self.assertEqual(candle.volume, 250.0)
        self.assertEqual(candle.ts.tzinfo, timezone.utc)

    def test_extra_columns_ignored(self) -> None:
        candle = normalize_row([FIXTURE_START_MS, 1.0, 1.2, 0.9, 1.1, 250.0, 9999.0])
        self.assertEqual(candle.close, 1.1)

    def test_rows_sorted_and_deduplicated_last_wins(self) -> None:
        later = [FIXTURE_START_MS + MINUTE_MS, 2.0, 2.2, 1.8, 2.1, 5.0]
        earlier = [FIXTURE_START_MS, 1.0, 1.2, 0.9, 1.1, 5.0]
        earlier_dup = [FIXTURE_START_MS, 1.0, 1.5, 0.9, 1.4, 9.0]
        candles = normalize_rows([later, earlier, earlier_dup])
        self.assertEqual([c.ts for c in candles], sorted(c.ts for c in candles))
        self.assertEqual(len(candles), 2)
        self.assertEqual(candles[0].close, 1.4)
        self.assertEqual(candles[0].volume, 9.0)

    def test_validation_rejects_bad_candles(self) -> None:
        bad_rows = [
            [FIXTURE_START_MS, 100, 90, 95, 99, 1],     # high below close
            [FIXTURE_START_MS, 100, 110, 105, 99, 1],   # low above close
            [FIXTURE_START_MS, 100, 110, 90, 95, -1],   # negative volume
            [FIXTURE_START_MS, 0, 10, 0, 5, 1],         # zero price
            [FIXTURE_START_MS, 10, 20],                 # too few fields
            ["not-a-ts", 1, 2, 0.5, 1.5, 1],            # bad timestamp type
        ]
        for row in bad_rows:
            with self.subTest(row=row):
                with self.assertRaises(CandleValidationError):
                    normalize_row(row)

    def test_validate_candle_direct(self) -> None:
        good = Candle(ts=datetime(2026, 12, 1, tzinfo=timezone.utc), open=1, high=2, low=0.5, close=1.5, volume=1)
        self.assertIs(validate_candle(good), good)
        bad = Candle(ts=datetime(2026, 12, 1, tzinfo=timezone.utc), open=1, high=1, low=0.5, close=1.5, volume=1)
        with self.assertRaises(CandleValidationError):
            validate_candle(bad)

    def test_naive_timestamp_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Candle(ts=datetime(2026, 12, 1), open=1, high=2, low=0.5, close=1.5, volume=1)

    def test_ms_to_datetime(self) -> None:
        self.assertEqual(ms_to_datetime(FIXTURE_START_MS).year, 2026)
        with self.assertRaises(CandleValidationError):
            ms_to_datetime(-1)

    def test_normalize_symbol(self) -> None:
        self.assertEqual(normalize_symbol(" btc/usdt "), "BTC/USDT")
        self.assertEqual(normalize_symbol("eth-usdt"), "ETH/USDT")
        self.assertEqual(normalize_symbol("eur/usd"), "EUR/USD")


if __name__ == "__main__":
    unittest.main()
