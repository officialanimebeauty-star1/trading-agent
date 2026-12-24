from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.data.ccxt_provider import CcxtProvider, ccxt_available
from olamyad_agent.data.provider import MarketDataProvider, ProviderUnavailable
from olamyad_agent.data.schemas import Timeframe
from tests.support import FIXTURE_START, FIXTURE_START_MS, load_candle_rows


class FakeExchange:
    """Minimal ccxt-like exchange: records calls, returns fixture rows, no network."""

    id = "fakex"

    def __init__(self, rows=None):
        self.rows = rows if rows is not None else load_candle_rows()
        self.calls: list[dict] = []

    def fetch_ohlcv(self, symbol, timeframe=None, since=None, limit=None):
        self.calls.append({"symbol": symbol, "timeframe": timeframe, "since": since, "limit": limit})
        return self.rows


class TestCcxtProvider(unittest.TestCase):
    def test_provider_satisfies_protocol(self) -> None:
        provider = CcxtProvider(exchange=FakeExchange())
        self.assertIsInstance(provider, MarketDataProvider)
        self.assertEqual(provider.venue, "fakex")

    def test_fetch_candles_normalizes_fixture(self) -> None:
        exchange = FakeExchange()
        provider = CcxtProvider(exchange=exchange)
        candles = provider.fetch_candles(" btc/usdt ", Timeframe.M1, since=FIXTURE_START, limit=12)
        self.assertEqual(len(candles), 12)
        self.assertEqual(candles[0].ts, FIXTURE_START)
        self.assertEqual(exchange.calls[0]["symbol"], "BTC/USDT")
        self.assertEqual(exchange.calls[0]["timeframe"], "1m")
        self.assertEqual(exchange.calls[0]["since"], FIXTURE_START_MS)
        self.assertEqual(exchange.calls[0]["limit"], 12)

    def test_fetch_without_since_passes_none(self) -> None:
        exchange = FakeExchange(rows=[])
        provider = CcxtProvider(exchange=exchange)
        self.assertEqual(provider.fetch_candles("BTC/USDT", Timeframe.H1), [])
        self.assertIsNone(exchange.calls[0]["since"])
        self.assertEqual(exchange.calls[0]["timeframe"], "1h")

    def test_fetch_none_response_returns_empty(self) -> None:
        exchange = FakeExchange()
        exchange.fetch_ohlcv = lambda *a, **kw: None  # type: ignore[method-assign]
        provider = CcxtProvider(exchange=exchange)
        self.assertEqual(provider.fetch_candles("BTC/USDT", Timeframe.M1), [])

    def test_naive_since_rejected(self) -> None:
        provider = CcxtProvider(exchange=FakeExchange())
        with self.assertRaises(ValueError):
            provider.fetch_candles("BTC/USDT", Timeframe.M1, since=datetime(2026, 12, 1))

    def test_since_converted_to_ms_utc(self) -> None:
        exchange = FakeExchange()
        provider = CcxtProvider(exchange=exchange)
        local = datetime(2026, 12, 1, 1, 0, tzinfo=timezone(timedelta(hours=1)))
        provider.fetch_candles("BTC/USDT", Timeframe.M1, since=local)
        self.assertEqual(exchange.calls[0]["since"], FIXTURE_START_MS)

    def test_without_ccxt_and_without_exchange_raises_provider_unavailable(self) -> None:
        if ccxt_available():
            self.skipTest("ccxt is installed in this environment")
        with self.assertRaises(ProviderUnavailable):
            CcxtProvider(exchange_id="binance")

    def test_ccxt_availability_flag_is_bool(self) -> None:
        self.assertIsInstance(ccxt_available(), bool)


if __name__ == "__main__":
    unittest.main()
