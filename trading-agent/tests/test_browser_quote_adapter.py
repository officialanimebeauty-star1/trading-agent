from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from olamyad_agent.browser.driver import ElementInfo, FakeClock, FakeDriver, NetworkCapture
from olamyad_agent.browser.quote_adapter import (
    AccountSnapshot,
    Balance,
    DEFAULT_ENDPOINTS,
    Position,
    Quote,
    QuoteAdapter,
    QuoteParseError,
    QuoteReadError,
    find_matching_position,
    normalize_symbol,
    parse_balance_dom,
    parse_balance_payload,
    parse_candles_payload,
    parse_direction,
    parse_positions_dom,
    parse_positions_payload,
    parse_quotes_dom,
    parse_quotes_payload,
    parse_timestamp,
)
from olamyad_agent.browser.selectors import SELECTORS
from olamyad_agent.data.schemas import Candle, Timeframe
from olamyad_agent.risk.models import Direction
from tests.support import FIXTURES

BROWSER_FIXTURES = FIXTURES / "browser"
TS = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)


def load(name: str) -> dict:
    return json.loads((BROWSER_FIXTURES / name).read_text())


def make_driver() -> FakeDriver:
    driver = FakeDriver(clock=FakeClock())
    driver.launch("/tmp/profile")
    return driver


class TestSyntheticFixtureLabels(unittest.TestCase):
    def test_every_fixture_is_labelled_synthetic(self) -> None:
        names = [
            "quotes_rest.json",
            "quotes_ws_tick.json",
            "account.json",
            "positions.json",
            "positions_flat.json",
            "candles.json",
        ]
        for name in names:
            data = load(name)
            self.assertIs(data.get("_synthetic"), True, name)
            self.assertIn("SYNTHETIC", data.get("_note", ""), name)

    def test_fixture_readme_declares_synthetic(self) -> None:
        text = (BROWSER_FIXTURES / "README.md").read_text()
        self.assertIn("SYNTHETIC", text.upper())
        self.assertIn("not real", text.lower())


class TestTimestampsAndDirection(unittest.TestCase):
    def test_parse_timestamp_variants(self) -> None:
        expected = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
        epoch = expected.timestamp()
        self.assertEqual(parse_timestamp(epoch), expected)
        self.assertEqual(parse_timestamp(int(epoch * 1000)), expected)
        self.assertEqual(parse_timestamp(int(epoch * 1_000_000)), expected)
        self.assertEqual(parse_timestamp("2026-12-23T12:00:00Z"), expected)
        self.assertEqual(parse_timestamp("2026-12-23T13:00:00+01:00"), expected)
        self.assertEqual(parse_timestamp("2026-12-23T12:00:00"), expected)
        self.assertEqual(parse_timestamp(expected), expected)

    def test_parse_timestamp_rejects_garbage(self) -> None:
        for bad in ("not-a-date", float("nan"), True, []):
            with self.assertRaises(QuoteParseError):
                parse_timestamp(bad)
        with self.assertRaises(QuoteParseError):
            parse_timestamp(None)

    def test_parse_direction_aliases(self) -> None:
        self.assertIs(parse_direction("up"), Direction.LONG)
        self.assertIs(parse_direction("buy"), Direction.LONG)
        self.assertIs(parse_direction("down"), Direction.SHORT)
        self.assertIs(parse_direction("sell"), Direction.SHORT)
        self.assertIs(parse_direction(Direction.LONG), Direction.LONG)
        with self.assertRaises(QuoteParseError):
            parse_direction("sideways")

    def test_normalize_symbol(self) -> None:
        self.assertEqual(normalize_symbol("eur/usd"), "EURUSD")
        self.assertEqual(normalize_symbol("BTC_USD"), "BTCUSD")
        self.assertEqual(normalize_symbol("BTC-USD"), "BTCUSD")


class TestQuoteParsing(unittest.TestCase):
    def test_parse_rest_quotes_fixture(self) -> None:
        payload = load("quotes_rest.json")
        quotes = parse_quotes_payload(payload, ts=TS)
        self.assertEqual(len(quotes), 3)
        eur = quotes[0]
        self.assertIsInstance(eur, Quote)
        self.assertEqual(eur.symbol, "EUR/USD")
        self.assertEqual(eur.bid, 1.08642)
        self.assertEqual(eur.ask, 1.08658)
        self.assertEqual(eur.ts, TS)
        self.assertAlmostEqual(eur.mid, 1.0865)
        self.assertAlmostEqual(eur.spread, 0.00016)
        self.assertEqual(eur.source, "network")

    def test_parse_ws_tick_fixture(self) -> None:
        payload = load("quotes_ws_tick.json")
        quotes = parse_quotes_payload(payload, ts=TS)
        self.assertEqual(len(quotes), 1)
        self.assertEqual(quotes[0].symbol, "EUR/USD")
        self.assertEqual(quotes[0].bid, 1.08645)
        # epoch 1798027200 == 2026-12-23T12:00:00Z
        self.assertEqual(quotes[0].ts, TS)

    def test_parse_quotes_keyed_dict_shape(self) -> None:
        payload = {"quotes": {"EURUSD": {"bid": 1.1, "ask": 1.1002}, "GBPUSD": {"bid": 1.2, "ask": 1.2004}}}
        quotes = parse_quotes_payload(payload, ts=TS)
        self.assertEqual({q.symbol for q in quotes}, {"EURUSD", "GBPUSD"})
        self.assertEqual(quotes[0].ts, TS)

    def test_parse_quotes_list_shape_and_last_price_fallback(self) -> None:
        payload = [{"symbol": "XAUUSD", "last": 2050.5, "time": TS.timestamp()}]
        quotes = parse_quotes_payload(payload, ts=TS)
        self.assertEqual(quotes[0].bid, 2050.5)
        self.assertEqual(quotes[0].ask, 2050.5)
        self.assertEqual(quotes[0].spread, 0.0)

    def test_parse_quotes_camel_case_fields(self) -> None:
        payload = {"quotes": [{"asset": "EURUSD", "bidPrice": 1.1, "askPrice": 1.1005, "timestamp": 1798027200000}]}
        quote = parse_quotes_payload(payload, ts=TS)[0]
        self.assertEqual(quote.symbol, "EURUSD")
        self.assertEqual(quote.bid, 1.1)

    def test_crossed_or_invalid_quotes_rejected(self) -> None:
        with self.assertRaises(QuoteParseError):
            parse_quotes_payload({"quotes": [{"symbol": "X", "bid": 2.0, "ask": 1.0}]})
        with self.assertRaises(QuoteParseError):
            parse_quotes_payload({"quotes": [{"symbol": "X", "bid": 0.0, "ask": 1.0}]})
        with self.assertRaises(QuoteParseError):
            parse_quotes_payload({"quotes": [{"symbol": "X", "bid": "abc", "ask": 1.0}]})
        with self.assertRaises(QuoteParseError):
            parse_quotes_payload({"quotes": [{"symbol": "X", "bid": float("nan"), "ask": 1.0}]})
        with self.assertRaises(QuoteParseError):
            parse_quotes_payload({"quotes": [{"bid": 1.0, "ask": 1.1}]})

    def test_unrecognized_quote_payload_raises(self) -> None:
        with self.assertRaises(QuoteParseError):
            parse_quotes_payload({"unrelated": True}, ts=TS)
        with self.assertRaises(QuoteParseError):
            parse_quotes_payload("text", ts=TS)

    def test_quote_roundtrip_dict(self) -> None:
        quote = Quote("EUR/USD", 1.1, 1.1002, TS)
        self.assertEqual(Quote.from_dict(quote.to_dict()), quote)


class TestBalanceParsing(unittest.TestCase):
    def test_parse_account_fixture(self) -> None:
        balance = parse_balance_payload(load("account.json"), ts=TS)
        self.assertIsInstance(balance, Balance)
        self.assertEqual(balance.currency, "USD")
        self.assertEqual(balance.total, 10000.0)
        self.assertEqual(balance.available, 9750.0)
        self.assertEqual(balance.equity, 9992.5)
        self.assertEqual(balance.ts, datetime(2026, 12, 23, 12, 0, 1, tzinfo=timezone.utc))

    def test_parse_flat_and_nested_account_shapes(self) -> None:
        flat = parse_balance_payload({"currency": "EUR", "balance": 500, "free": 450}, ts=TS)
        self.assertEqual((flat.currency, flat.total, flat.available), ("EUR", 500.0, 450.0))
        nested = parse_balance_payload({"account": {"balance": 12.5}}, ts=TS)
        self.assertEqual((nested.currency, nested.total), ("USD", 12.5))
        self.assertEqual(nested.ts, TS)

    def test_balance_payload_errors(self) -> None:
        with self.assertRaises(QuoteParseError):
            parse_balance_payload({"nothing": 1}, ts=TS)
        with self.assertRaises(QuoteParseError):
            parse_balance_payload([], ts=TS)
        with self.assertRaises(QuoteParseError):
            parse_balance_payload({"balance": -5}, ts=TS)

    def test_balance_roundtrip_dict(self) -> None:
        balance = Balance("USD", 100.0, available=80.0, ts=TS)
        self.assertEqual(Balance.from_dict(balance.to_dict()), balance)

    def test_parse_balance_dom_formats(self) -> None:
        def el(text: str) -> ElementInfo:
            return ElementInfo(selector="b", text=text)

        usd = parse_balance_dom(el("$10,000.00"), ts=TS)
        self.assertEqual((usd.currency, usd.total, usd.source), ("USD", 10000.0, "dom"))
        eur = parse_balance_dom(el("10 000,50 EUR"), ts=TS)
        self.assertEqual((eur.currency, eur.total), ("EUR", 10000.5))
        gbp = parse_balance_dom(el("£950.25"), ts=TS)
        self.assertEqual((gbp.currency, gbp.total), ("GBP", 950.25))
        plain = parse_balance_dom(el("1,234,567.89"), ts=TS)
        self.assertEqual(plain.total, 1234567.89)
        with self.assertRaises(QuoteParseError):
            parse_balance_dom(el("   "), ts=TS)
        with self.assertRaises(QuoteParseError):
            parse_balance_dom(el("no digits here"), ts=TS)


class TestPositionParsing(unittest.TestCase):
    def test_parse_positions_fixture(self) -> None:
        positions = parse_positions_payload(load("positions.json"), ts=TS)
        self.assertEqual(len(positions), 2)
        first, second = positions
        self.assertIsInstance(first, Position)
        self.assertEqual(first.position_id, "demo-pos-0001")
        self.assertEqual(first.symbol, "EUR/USD")
        self.assertIs(first.direction, Direction.LONG)
        self.assertEqual(first.size, 25.0)
        self.assertEqual(first.entry_price, 1.0865)
        self.assertEqual(first.pnl, 1.25)
        self.assertEqual(first.opened_at, datetime(2026, 12, 23, 11, 59, tzinfo=timezone.utc))
        self.assertEqual(first.expiry_at, datetime(2026, 12, 23, 12, 4, tzinfo=timezone.utc))
        self.assertIs(second.direction, Direction.SHORT)
        self.assertEqual(second.stop_loss, 96000.0)
        self.assertEqual(second.take_profit, 94000.0)

    def test_parse_flat_positions_fixture(self) -> None:
        self.assertEqual(parse_positions_payload(load("positions_flat.json"), ts=TS), [])

    def test_parse_positions_alternate_shapes(self) -> None:
        payload = {"open_positions": [{"trade_id": "t1", "asset": "BTC/USD", "side": "sell", "amount": 5, "openPrice": 100}]}
        positions = parse_positions_payload(payload, ts=TS)
        self.assertEqual(positions[0].position_id, "t1")
        self.assertIs(positions[0].direction, Direction.SHORT)
        self.assertEqual(positions[0].size, 5.0)
        self.assertEqual(positions[0].entry_price, 100.0)
        # list shape with synthesized id
        synthesized = parse_positions_payload([{"symbol": "EUR/USD", "direction": "up", "size": 1, "price": 1.1}], ts=TS)
        self.assertTrue(synthesized[0].position_id.startswith("EURUSD-long"))

    def test_positions_payload_errors(self) -> None:
        with self.assertRaises(QuoteParseError):
            parse_positions_payload({"nope": []}, ts=TS)
        with self.assertRaises(QuoteParseError):
            parse_positions_payload({"positions": [{"symbol": "EURUSD", "direction": "up", "size": 1}]}, ts=TS)
        with self.assertRaises(QuoteParseError):
            parse_positions_payload({"positions": ["not-an-object"]}, ts=TS)

    def test_position_requires_positive_size_and_known_direction(self) -> None:
        with self.assertRaises(QuoteParseError):
            Position("p", "EURUSD", Direction.LONG, 0, 1.0)
        with self.assertRaises(QuoteParseError):
            parse_positions_payload(
                {"positions": [{"id": "p", "symbol": "EURUSD", "direction": "sideways", "size": 1, "entry_price": 1.0}]},
                ts=TS,
            )

    def test_position_roundtrip_dict(self) -> None:
        position = parse_positions_payload(load("positions.json"), ts=TS)[0]
        self.assertEqual(Position.from_dict(position.to_dict()), position)


class TestCandleParsing(unittest.TestCase):
    def test_parse_candles_fixture(self) -> None:
        candles = parse_candles_payload(load("candles.json"), timeframe="1m")
        self.assertEqual(len(candles), 4)
        self.assertIsInstance(candles[0], Candle)
        self.assertEqual(candles[0].ts, datetime(2026, 12, 23, 11, 57, tzinfo=timezone.utc))
        self.assertEqual(candles[0].open, 1.0863)
        self.assertEqual(candles[3].close, 1.0866)
        self.assertEqual(candles[3].volume, 110.75)
        self.assertTrue(all(isinstance(c, Candle) for c in candles))

    def test_parse_candles_row_shape(self) -> None:
        payload = {"candles": [[1798036620000, 1.0, 1.2, 0.9, 1.1, 10], [1798036680000, 1.1, 1.3, 1.0, 1.25]]}
        candles = parse_candles_payload(payload, timeframe=Timeframe.M1)
        self.assertEqual(len(candles), 2)
        self.assertEqual(candles[1].volume, 0.0)
        self.assertEqual(candles[1].close, 1.25)

    def test_parse_candles_errors(self) -> None:
        with self.assertRaises(QuoteParseError):
            parse_candles_payload({"nope": []}, timeframe="1m")
        with self.assertRaises(QuoteParseError):
            parse_candles_payload(
                {"candles": [{"t": 1, "o": 1, "h": 0.5, "l": 1, "c": 1}]}, timeframe="1m"
            )  # high < low
        with self.assertRaises(QuoteParseError):
            parse_candles_payload(
                {"candles": [
                    {"t": 1798036740000, "o": 1, "h": 1, "l": 1, "c": 1},
                    {"t": 1798036680000, "o": 1, "h": 1, "l": 1, "c": 1},
                ]},
                timeframe="1m",
            )  # not ascending
        with self.assertRaises(ValueError):
            parse_candles_payload({"candles": []}, timeframe="7m")


class TestDomParsers(unittest.TestCase):
    def test_parse_quotes_dom_from_attributes(self) -> None:
        rows = [
            ElementInfo("r", attributes={"data-symbol": "EUR/USD", "data-bid": "1.08640", "data-ask": "1.08660"}),
            ElementInfo("r", attributes={"data-symbol": "BTC/USD", "data-bid": "95,420.5", "data-ask": "95,480.0", "data-ts": "1798027200"}),
        ]
        quotes = parse_quotes_dom(rows, ts=TS)
        self.assertEqual([q.symbol for q in quotes], ["EUR/USD", "BTC/USD"])
        self.assertEqual(quotes[0].bid, 1.0864)
        self.assertEqual(quotes[0].source, "dom")
        self.assertEqual(quotes[1].ask, 95480.0)
        self.assertEqual(quotes[1].ts, TS)

    def test_parse_quotes_dom_from_text(self) -> None:
        row = ElementInfo("r", text="GBP/USD 1.27110 1.27132")
        quote = parse_quotes_dom([row], ts=TS)[0]
        self.assertEqual((quote.symbol, quote.bid, quote.ask), ("GBP/USD", 1.2711, 1.27132))

    def test_parse_quotes_dom_malformed_raises(self) -> None:
        with self.assertRaises(QuoteParseError):
            parse_quotes_dom([ElementInfo("r", text="EUR/USD")], ts=TS)

    def test_parse_positions_dom(self) -> None:
        rows = [
            ElementInfo(
                SELECTORS["positions.row"].selector,
                attributes={
                    "data-position-id": "pos-1",
                    "data-symbol": "EUR/USD",
                    "data-direction": "up",
                    "data-size": "25",
                    "data-entry-price": "1.0865",
                    "data-pnl": "+1.25",
                },
            )
        ]
        positions = parse_positions_dom(rows, ts=TS)
        self.assertEqual(positions[0].position_id, "pos-1")
        self.assertIs(positions[0].direction, Direction.LONG)
        self.assertEqual(positions[0].size, 25.0)
        self.assertEqual(positions[0].pnl, 1.25)
        self.assertEqual(positions[0].source, "dom")
        with self.assertRaises(QuoteParseError):
            parse_positions_dom([ElementInfo("r", attributes={"data-symbol": "EUR/USD"})], ts=TS)


class TestQuoteAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = QuoteAdapter()

    def test_default_endpoints_are_marked_unverified(self) -> None:
        self.assertTrue(DEFAULT_ENDPOINTS)
        for endpoint in DEFAULT_ENDPOINTS:
            self.assertFalse(endpoint.verified)

    def test_classify_and_parse_captures(self) -> None:
        cases = [
            ("https://platform.example.invalid/api/v1/quotes", load("quotes_rest.json"), "quotes"),
            ("https://platform.example.invalid/api/v1/account", load("account.json"), "account"),
            ("https://platform.example.invalid/api/v1/positions", load("positions.json"), "positions"),
            ("https://platform.example.invalid/api/v1/candles?symbol=EURUSD", load("candles.json"), "candles"),
        ]
        for url, payload, kind in cases:
            capture = NetworkCapture(url=url, payload=payload, ts=1.0)
            self.assertEqual(self.adapter.classify(capture), kind, url)
            parsed = self.adapter.parse_capture(capture)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed[0], kind)

    def test_websocket_tick_uses_payload_shape(self) -> None:
        capture = NetworkCapture(
            url="wss://platform.example.invalid/ws/stream",
            payload=load("quotes_ws_tick.json"),
            kind="websocket",
            status=101,
            ts=1.0,
        )
        self.assertEqual(self.adapter.classify(capture), "quotes")
        kind, quotes = self.adapter.parse_capture(capture)
        self.assertEqual(kind, "quotes")
        self.assertEqual(len(quotes), 1)

    def test_unrelated_capture_is_ignored(self) -> None:
        capture = NetworkCapture(url="https://platform.example.invalid/static/app.js", payload="x", content_type="text/plain")
        self.assertIsNone(self.adapter.classify(capture))
        self.assertIsNone(self.adapter.parse_capture(capture))

    def test_quotes_from_captures_keeps_latest_per_symbol(self) -> None:
        captures = [
            NetworkCapture(url="/api/quotes", payload=load("quotes_rest.json"), ts=1.0),
            NetworkCapture(
                url="/api/quotes",
                payload={"quotes": [{"symbol": "EUR/USD", "bid": 1.09, "ask": 1.0902}]},
                ts=2.0,
            ),
        ]
        quotes = self.adapter.quotes_from_captures(captures)
        self.assertEqual(set(quotes), {"EURUSD", "GBPUSD", "BTCUSD"})
        self.assertEqual(quotes["EURUSD"].bid, 1.09)
        self.assertEqual(quotes["GBPUSD"].bid, 1.27110)
        only_late = self.adapter.quotes_from_captures(captures, since=1.5)
        self.assertEqual(set(only_late), {"EURUSD"})

    def test_balance_and_positions_from_captures(self) -> None:
        captures = [
            NetworkCapture(url="/api/account", payload=load("account.json"), ts=1.0),
            NetworkCapture(url="/api/positions", payload=load("positions.json"), ts=1.0),
            NetworkCapture(url="/api/positions", payload=load("positions_flat.json"), ts=2.0),
        ]
        balance = self.adapter.balance_from_captures(captures)
        self.assertEqual(balance.total, 10000.0)
        self.assertEqual(self.adapter.positions_from_captures(captures, since=1.5), [])
        self.assertEqual(len(self.adapter.positions_from_captures(captures[:2])), 2)
        self.assertEqual(len(self.adapter.positions_from_captures(captures, since=0.0)), 0)
        self.assertIsNone(self.adapter.positions_from_captures([]))
        self.assertIsNone(self.adapter.balance_from_captures([]))


class TestDriverFacingReads(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = QuoteAdapter()
        self.driver = make_driver()

    def test_read_quotes_from_network(self) -> None:
        self.driver.push_capture("https://platform.example.invalid/api/v1/quotes", load("quotes_rest.json"))
        quotes = self.adapter.read_quotes(self.driver)
        self.assertEqual(set(quotes), {"EURUSD", "GBPUSD", "BTCUSD"})
        filtered = self.adapter.read_quotes(self.driver, symbols=["eurusd"])
        self.assertEqual(set(filtered), {"EURUSD"})

    def test_read_quotes_falls_back_to_dom(self) -> None:
        self.driver.set_element(
            SELECTORS["quotes.row"].selector,
            attributes={"data-symbol": "EUR/USD", "data-bid": "1.0864", "data-ask": "1.0866"},
            append=True,
        )
        quotes = self.adapter.read_quotes(self.driver)
        self.assertEqual(quotes["EURUSD"].source, "dom")
        self.assertEqual(quotes["EURUSD"].bid, 1.0864)

    def test_read_quotes_returns_empty_when_nothing(self) -> None:
        self.assertEqual(self.adapter.read_quotes(self.driver), {})

    def test_read_balance_network_then_dom_then_error(self) -> None:
        with self.assertRaises(QuoteReadError):
            self.adapter.read_balance(self.driver)
        self.driver.set_element(SELECTORS["account.balance"].selector, text="$9,750.00")
        dom = self.adapter.read_balance(self.driver)
        self.assertEqual((dom.total, dom.source), (9750.0, "dom"))
        self.driver.push_capture("https://platform.example.invalid/api/v1/account", load("account.json"))
        net = self.adapter.read_balance(self.driver)
        self.assertEqual((net.total, net.source), (10000.0, "network"))

    def test_read_positions_network_dom_and_errors(self) -> None:
        with self.assertRaises(QuoteReadError):
            self.adapter.read_positions(self.driver)
        # the panel alone is not proof of an empty book; the explicit empty state is
        self.driver.set_element(SELECTORS["positions.panel"].selector)
        with self.assertRaises(QuoteReadError):
            self.adapter.read_positions(self.driver)
        self.driver.set_element(SELECTORS["positions.empty_state"].selector)
        self.assertEqual(self.adapter.read_positions(self.driver), [])
        self.driver.set_element(
            SELECTORS["positions.row"].selector,
            attributes={
                "data-position-id": "dom-1",
                "data-symbol": "EUR/USD",
                "data-direction": "up",
                "data-size": "25",
                "data-entry-price": "1.0865",
            },
            append=True,
        )
        dom = self.adapter.read_positions(self.driver)
        self.assertEqual(dom[0].position_id, "dom-1")
        # a network snapshot takes precedence over DOM
        self.driver.push_capture("https://platform.example.invalid/api/v1/positions", load("positions.json"))
        net = self.adapter.read_positions(self.driver)
        self.assertEqual(len(net), 2)
        self.assertEqual(net[0].source, "network")

    def test_read_account_combines_sources(self) -> None:
        self.driver.push_capture("https://platform.example.invalid/api/v1/account", load("account.json"))
        self.driver.push_capture("https://platform.example.invalid/api/v1/positions", load("positions.json"))
        snapshot = self.adapter.read_account(self.driver)
        self.assertIsInstance(snapshot, AccountSnapshot)
        self.assertEqual(snapshot.balance.total, 10000.0)
        self.assertEqual(len(snapshot.positions), 2)
        self.assertEqual(snapshot.source, "network")
        as_dict = snapshot.to_dict()
        self.assertEqual(as_dict["balance"]["currency"], "USD")
        self.assertEqual(len(as_dict["positions"]), 2)

    def test_read_account_mixed_sources(self) -> None:
        self.driver.push_capture("https://platform.example.invalid/api/v1/account", load("account.json"))
        self.driver.set_element(
            SELECTORS["positions.row"].selector,
            attributes={
                "data-position-id": "dom-1",
                "data-symbol": "EUR/USD",
                "data-direction": "up",
                "data-size": "25",
                "data-entry-price": "1.0865",
            },
        )
        snapshot = self.adapter.read_account(self.driver)
        self.assertEqual(len(snapshot.positions), 1)
        self.assertEqual(snapshot.balance.source, "network")
        self.assertEqual(snapshot.positions[0].source, "dom")
        self.assertEqual(snapshot.source, "mixed")


class TestMatchPosition(unittest.TestCase):
    def setUp(self) -> None:
        self.positions = parse_positions_payload(load("positions.json"), ts=TS)

    def test_match_by_symbol_direction_size(self) -> None:
        found = find_matching_position(self.positions, symbol="eur/usd", direction=Direction.LONG, size=25.0)
        self.assertIsNotNone(found)
        self.assertEqual(found.position_id, "demo-pos-0001")
        self.assertIsNone(
            find_matching_position(self.positions, symbol="EUR/USD", direction=Direction.SHORT, size=25.0)
        )
        self.assertIsNone(
            find_matching_position(self.positions, symbol="EUR/USD", direction=Direction.LONG, size=26.0)
        )

    def test_exclude_ids_and_tolerance(self) -> None:
        self.assertIsNone(
            find_matching_position(
                self.positions,
                symbol="EUR/USD",
                direction=Direction.LONG,
                size=25.0,
                exclude_ids={"demo-pos-0001"},
            )
        )
        tiny = Position("p2", "EUR/USD", Direction.LONG, 25.0000001, 1.0865)
        self.assertIsNotNone(
            find_matching_position([tiny], symbol="EURUSD", direction=Direction.LONG, size=25.0)
        )


if __name__ == "__main__":
    unittest.main()
