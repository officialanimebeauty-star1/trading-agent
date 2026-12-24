from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.market.filters import (
    FilterConfig,
    FilterReason,
    FilterResult,
    NewsEvent,
    OpenExposure,
    OrderIntent,
    Quote,
    arbitrage_strategy_filter,
    conflicting_exposure,
    cross_venue_arbitrage,
    evaluate_hard_filters,
    news_blackout,
    normalize_side,
    quote_freshness,
)

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
SYMBOL = "BTC/USDT"


def intent(**overrides) -> OrderIntent:
    base = dict(symbol=SYMBOL, side="buy", ts=NOW)
    base.update(overrides)
    return OrderIntent(**base)


def quote(**overrides) -> Quote:
    base = dict(venue="binance", symbol=SYMBOL, bid=100.0, ask=100.1, ts=NOW)
    base.update(overrides)
    return Quote(**base)


class TestNewsBlackout(unittest.TestCase):
    def setUp(self) -> None:
        self.events = [
            NewsEvent(
                ts=NOW + timedelta(minutes=10),
                impact="high",
                title="CPI release",
            )
        ]

    def test_blocked_before_high_impact_event(self) -> None:
        result = news_blackout(intent(ts=NOW), self.events)
        self.assertFalse(result.allowed)
        self.assertIn(FilterReason.NEWS_BLACKOUT, result.reasons)
        self.assertTrue(any("CPI release" in d for d in result.details))

    def test_window_boundaries_are_inclusive(self) -> None:
        event = NewsEvent(ts=NOW, impact="high")
        at_before_edge = intent(ts=NOW - timedelta(minutes=15))
        at_after_edge = intent(ts=NOW + timedelta(minutes=15))
        self.assertFalse(news_blackout(at_before_edge, [event]).allowed)
        self.assertFalse(news_blackout(at_after_edge, [event]).allowed)

    def test_allowed_outside_window(self) -> None:
        event = NewsEvent(ts=NOW, impact="high")
        before = intent(ts=NOW - timedelta(minutes=15, seconds=1))
        after = intent(ts=NOW + timedelta(minutes=15, seconds=1))
        self.assertTrue(news_blackout(before, [event]).allowed)
        self.assertTrue(news_blackout(after, [event]).allowed)

    def test_only_high_impact_blocks(self) -> None:
        for impact in ("medium", "low", "HIGH "):
            event = NewsEvent(ts=NOW, impact=impact)
            result = news_blackout(intent(), [event])
            if impact.strip().lower() == "high":
                self.assertFalse(result.allowed)
            else:
                self.assertTrue(result.allowed, impact)

    def test_event_for_other_symbol_ignored(self) -> None:
        event = NewsEvent(ts=NOW, impact="high", symbol="ETH/USDT")
        self.assertTrue(news_blackout(intent(), [event]).allowed)

    def test_currency_filtering(self) -> None:
        event = NewsEvent(ts=NOW, impact="high", currency="USD")
        self.assertFalse(news_blackout(intent(currencies=("USD",)), [event]).allowed)
        self.assertTrue(news_blackout(intent(currencies=("EUR",)), [event]).allowed)
        # no currency list means any high-impact event is treated as relevant
        self.assertFalse(news_blackout(intent(), [event]).allowed)

    def test_custom_window_and_naive_timestamp(self) -> None:
        event = NewsEvent(ts=NOW + timedelta(minutes=5), impact="high")
        cfg = FilterConfig(news_window_before_minutes=3, news_window_after_minutes=3)
        self.assertTrue(news_blackout(intent(), [event], cfg).allowed)
        naive = OrderIntent(symbol=SYMBOL, side="buy", ts=datetime(2026, 12, 23, 15, 0))
        with self.assertRaises(ValueError):
            news_blackout(naive, [event])


class TestConflictingExposure(unittest.TestCase):
    def test_same_symbol_opposite_side_blocked(self) -> None:
        result = conflicting_exposure(
            intent(side="buy"), [OpenExposure(symbol=SYMBOL, side="sell")]
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.CONFLICTING_POSITION,))

    def test_same_symbol_same_side_allowed(self) -> None:
        result = conflicting_exposure(
            intent(side="buy"), [OpenExposure(symbol=SYMBOL, side="long")]
        )
        self.assertTrue(result.allowed)

    def test_side_aliases(self) -> None:
        self.assertEqual(normalize_side("LONG"), "buy")
        self.assertEqual(normalize_side("short"), "sell")
        with self.assertRaises(ValueError):
            normalize_side("hold")

    def test_correlated_symbol_opposite_side_blocked(self) -> None:
        correlations = {("BTC/USDT", "ETH/USDT"): 0.85}
        result = conflicting_exposure(
            intent(side="buy"),
            [OpenExposure(symbol="ETH/USDT", side="sell")],
            correlations=correlations,
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.CORRELATED_CONFLICT,))

    def test_negative_correlation_counts_by_absolute_value(self) -> None:
        correlations = {"BTC/USDT": {"ETH/USDT": -0.9}}
        result = conflicting_exposure(
            intent(side="buy"),
            [OpenExposure(symbol="ETH/USDT", side="sell")],
            correlations=correlations,
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.CORRELATED_CONFLICT,))

    def test_correlation_below_threshold_allowed(self) -> None:
        correlations = {("BTC/USDT", "ETH/USDT"): 0.5}
        result = conflicting_exposure(
            intent(side="buy"),
            [OpenExposure(symbol="ETH/USDT", side="sell")],
            correlations=correlations,
        )
        self.assertTrue(result.allowed)

    def test_missing_correlation_allowed(self) -> None:
        result = conflicting_exposure(
            intent(side="buy"), [OpenExposure(symbol="SOL/USDT", side="sell")]
        )
        self.assertTrue(result.allowed)

    def test_correlated_same_side_allowed(self) -> None:
        correlations = {("BTC/USDT", "ETH/USDT"): 0.95}
        result = conflicting_exposure(
            intent(side="buy"),
            [OpenExposure(symbol="ETH/USDT", side="buy")],
            correlations=correlations,
        )
        self.assertTrue(result.allowed)

    def test_reverse_key_lookup(self) -> None:
        correlations = {("ETH/USDT", "BTC/USDT"): 0.9}
        result = conflicting_exposure(
            intent(side="buy"),
            [OpenExposure(symbol="ETH/USDT", side="sell")],
            correlations=correlations,
        )
        self.assertFalse(result.allowed)


class TestQuoteFilters(unittest.TestCase):
    def test_fresh_quote_allowed(self) -> None:
        result = quote_freshness(intent(), quote(ts=NOW - timedelta(milliseconds=500)))
        self.assertTrue(result.allowed)

    def test_exact_max_age_allowed(self) -> None:
        result = quote_freshness(intent(), quote(ts=NOW - timedelta(milliseconds=2000)))
        self.assertTrue(result.allowed)

    def test_stale_quote_blocked(self) -> None:
        result = quote_freshness(intent(), quote(ts=NOW - timedelta(milliseconds=2001)))
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.STALE_QUOTE,))

    def test_future_quote_blocked(self) -> None:
        result = quote_freshness(intent(), quote(ts=NOW + timedelta(milliseconds=1)))
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.FUTURE_QUOTE,))

    def test_cross_venue_locked_profit_blocked(self) -> None:
        a = quote(venue="binance", bid=100.0, ask=100.0)
        b = quote(venue="bybit", bid=100.5, ask=100.5)
        result = cross_venue_arbitrage(a, b)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.CROSSED_QUOTES,))

    def test_cross_venue_after_fees_allowed(self) -> None:
        a = quote(venue="binance", bid=100.0, ask=100.0)
        b = quote(venue="bybit", bid=100.5, ask=100.5)
        # 50 bps gross minus 2 * 30 bps fees is negative
        result = cross_venue_arbitrage(a, b, fee_bps=30.0)
        self.assertTrue(result.allowed)

    def test_cross_venue_reverse_direction_detected(self) -> None:
        a = quote(venue="binance", bid=101.0, ask=101.0)
        b = quote(venue="bybit", bid=100.0, ask=100.0)
        result = cross_venue_arbitrage(a, b, fee_bps=1.0)
        self.assertFalse(result.allowed)
        self.assertEqual(result.reasons, (FilterReason.CROSSED_QUOTES,))

    def test_cross_venue_different_symbols_not_compared(self) -> None:
        a = quote(symbol=SYMBOL, bid=100.0, ask=100.0)
        b = quote(symbol="ETH/USDT", bid=200.0, ask=200.0)
        self.assertTrue(cross_venue_arbitrage(a, b).allowed)

    def test_cross_venue_threshold(self) -> None:
        a = quote(bid=100.0, ask=100.0)
        b = quote(bid=100.1, ask=100.1)  # 10 bps
        cfg = FilterConfig(min_cross_venue_profit_bps=15.0)
        self.assertTrue(cross_venue_arbitrage(a, b, cfg).allowed)
        cfg = FilterConfig(min_cross_venue_profit_bps=5.0)
        self.assertFalse(cross_venue_arbitrage(a, b, cfg).allowed)


class TestArbitrageStrategyAndCombined(unittest.TestCase):
    def test_non_directional_strategy_blocked(self) -> None:
        for kind in ("arbitrage", "latency_arbitrage", "quote-latency"):
            result = arbitrage_strategy_filter(intent(strategy_kind=kind))
            self.assertFalse(result.allowed, kind)
            self.assertEqual(result.reasons, (FilterReason.ARBITRAGE_LOGIC,))
        self.assertTrue(arbitrage_strategy_filter(intent()).allowed)

    def test_clean_intent_allowed(self) -> None:
        result = evaluate_hard_filters(
            intent(),
            events=[NewsEvent(ts=NOW + timedelta(hours=1), impact="high")],
            open_positions=[OpenExposure(symbol="ETH/USDT", side="sell")],
            correlations={("BTC/USDT", "ETH/USDT"): 0.2},
            quotes=[quote()],
        )
        self.assertTrue(result.allowed)
        self.assertEqual(result.reasons, ())

    def test_all_failures_are_collected(self) -> None:
        result = evaluate_hard_filters(
            intent(side="buy", strategy_kind="arbitrage"),
            events=[NewsEvent(ts=NOW, impact="high", title="FOMC")],
            open_positions=[
                OpenExposure(symbol=SYMBOL, side="sell"),
                OpenExposure(symbol="ETH/USDT", side="sell"),
            ],
            correlations={("BTC/USDT", "ETH/USDT"): 0.9},
            quotes=[quote(ts=NOW - timedelta(seconds=3))],
        )
        self.assertFalse(result.allowed)
        self.assertEqual(
            set(result.reasons),
            {
                FilterReason.ARBITRAGE_LOGIC,
                FilterReason.NEWS_BLACKOUT,
                FilterReason.CONFLICTING_POSITION,
                FilterReason.CORRELATED_CONFLICT,
                FilterReason.STALE_QUOTE,
            },
        )
        self.assertGreaterEqual(len(result.details), 5)

    def test_crossed_quotes_detected_with_combined_filter(self) -> None:
        result = evaluate_hard_filters(
            intent(),
            quotes=[
                quote(venue="binance", bid=100.0, ask=100.0),
                quote(venue="bybit", bid=100.5, ask=100.5),
            ],
        )
        self.assertFalse(result.allowed)
        self.assertIn(FilterReason.CROSSED_QUOTES, result.reasons)

    def test_result_helpers(self) -> None:
        self.assertTrue(FilterResult.ok().allowed)
        blocked = FilterResult.blocked(FilterReason.NEWS_BLACKOUT)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.details, ())

    def test_filter_config_validation(self) -> None:
        with self.assertRaises(ValueError):
            FilterConfig(news_window_before_minutes=-1)
        with self.assertRaises(ValueError):
            FilterConfig(max_correlation=1.5)
        with self.assertRaises(ValueError):
            FilterConfig(max_quote_age_ms=-1)


if __name__ == "__main__":
    unittest.main()
