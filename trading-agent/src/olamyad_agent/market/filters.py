"""Hard strategy filters from the Olymptrade audit (Phase 2).

Three rules are exposed as pure functions and combined by
:func:`evaluate_hard_filters`; each returns a :class:`FilterResult` with every
reason it fired so the audit log can record the full set:

1. **No news-sniping** — block entries within N minutes of high-impact news
   events (window configurable before and after the event).
2. **No simultaneous opposing exposure** — never buy and sell the same symbol at
   the same time, nor opposite sides of symbols whose correlation reaches the
   configured threshold.
3. **No arbitrage / quote-latency logic** — reject non-directional (arbitrage or
   latency) strategies, stale or future-dated quotes, and any pair of quotes that
   locks in a profit after fees before a latency-free fill.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Mapping, Sequence

_SIDE_ALIASES = {
    "buy": "buy",
    "long": "buy",
    "sell": "sell",
    "short": "sell",
}


class FilterReason(str, Enum):
    NEWS_BLACKOUT = "news_blackout"
    CONFLICTING_POSITION = "conflicting_position"
    CORRELATED_CONFLICT = "correlated_conflict"
    STALE_QUOTE = "stale_quote"
    FUTURE_QUOTE = "future_quote"
    ARBITRAGE_LOGIC = "arbitrage_logic"
    CROSSED_QUOTES = "crossed_quotes"


@dataclass(frozen=True)
class FilterConfig:
    """Thresholds for the hard strategy filters."""

    news_window_before_minutes: int = 15
    news_window_after_minutes: int = 15
    max_correlation: float = 0.8
    max_quote_age_ms: int = 2000
    min_cross_venue_profit_bps: float = 0.0

    def __post_init__(self) -> None:
        if self.news_window_before_minutes < 0 or self.news_window_after_minutes < 0:
            raise ValueError("news windows must be non-negative")
        if not -1.0 <= self.max_correlation <= 1.0:
            raise ValueError("max_correlation must be within [-1, 1]")
        if self.max_quote_age_ms < 0:
            raise ValueError("max_quote_age_ms must be non-negative")


@dataclass(frozen=True)
class NewsEvent:
    """Economic-calendar event; only ``impact == "high"`` triggers the blackout."""

    ts: datetime
    impact: str = "high"
    currency: str | None = None
    symbol: str | None = None
    title: str = ""


@dataclass(frozen=True)
class OrderIntent:
    """A proposed entry checked against the filters."""

    symbol: str
    side: str  # buy/long or sell/short
    ts: datetime
    strategy_kind: str = "directional"  # anything other than directional is rejected
    currencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpenExposure:
    """An open position's direction, for the simultaneous-exposure check."""

    symbol: str
    side: str


@dataclass(frozen=True)
class Quote:
    """One venue's top of book."""

    venue: str
    symbol: str
    bid: float
    ask: float
    ts: datetime


@dataclass(frozen=True)
class FilterResult:
    """Outcome of one or more filter checks."""

    allowed: bool
    reasons: tuple[FilterReason, ...] = ()
    details: tuple[str, ...] = ()

    @staticmethod
    def ok() -> "FilterResult":
        return FilterResult(allowed=True)

    @staticmethod
    def blocked(reason: FilterReason, detail: str = "") -> "FilterResult":
        details = (detail,) if detail else ()
        return FilterResult(allowed=False, reasons=(reason,), details=details)


def _aware(dt: datetime, name: str) -> datetime:
    if dt.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware")
    return dt


def normalize_side(side: str) -> str:
    """Map buy/long -> 'buy' and sell/short -> 'sell'."""
    key = side.strip().lower()
    if key not in _SIDE_ALIASES:
        raise ValueError(f"unknown order side: {side!r}")
    return _SIDE_ALIASES[key]


def _combine(results: Sequence[FilterResult]) -> FilterResult:
    reasons: list[FilterReason] = []
    details: list[str] = []
    for result in results:
        if result.allowed:
            continue
        for reason in result.reasons:
            if reason not in reasons:
                reasons.append(reason)
        details.extend(result.details)
    return FilterResult(allowed=not reasons, reasons=tuple(reasons), details=tuple(details))


def _event_relevant(event: NewsEvent, intent: OrderIntent) -> bool:
    if event.symbol is not None and event.symbol != intent.symbol:
        return False
    if event.currency is not None and intent.currencies:
        return event.currency in intent.currencies
    return True


def news_blackout(
    intent: OrderIntent,
    events: Sequence[NewsEvent],
    config: FilterConfig | None = None,
) -> FilterResult:
    """Block entries within the configured window around high-impact events."""
    cfg = config or FilterConfig()
    order_ts = _aware(intent.ts, "intent.ts")
    before = timedelta(minutes=cfg.news_window_before_minutes)
    after = timedelta(minutes=cfg.news_window_after_minutes)
    hits: list[str] = []
    for event in events:
        if event.impact.strip().lower() != "high":
            continue
        if not _event_relevant(event, intent):
            continue
        event_ts = _aware(event.ts, "event.ts")
        if event_ts - before <= order_ts <= event_ts + after:
            label = f"event at {event_ts.isoformat()}"
            if event.title:
                label = f"{label} ({event.title})"
            hits.append(label)
    if hits:
        return FilterResult(
            allowed=False,
            reasons=(FilterReason.NEWS_BLACKOUT,),
            details=tuple(hits),
        )
    return FilterResult.ok()


def _correlation(
    correlations: Mapping[object, object] | None,
    a: str,
    b: str,
) -> float | None:
    if not correlations:
        return None
    if (a, b) in correlations:
        return float(correlations[(a, b)])  # type: ignore[arg-type]
    if (b, a) in correlations:
        return float(correlations[(b, a)])  # type: ignore[arg-type]
    row = correlations.get(a)
    if isinstance(row, Mapping) and b in row:
        return float(row[b])
    row = correlations.get(b)
    if isinstance(row, Mapping) and a in row:
        return float(row[a])
    return None


def conflicting_exposure(
    intent: OrderIntent,
    open_positions: Sequence[OpenExposure],
    correlations: Mapping[object, object] | None = None,
    config: FilterConfig | None = None,
) -> FilterResult:
    """Block an entry opposite to an existing position on the same or a correlated symbol.

    Same-direction positions pass. Correlations can be a mapping of
    ``(symbol_a, symbol_b)`` to coefficient or a nested ``symbol -> symbol -> coeff``
    mapping; absolute correlation at or above ``max_correlation`` counts.
    """
    cfg = config or FilterConfig()
    side = normalize_side(intent.side)
    reasons: list[FilterReason] = []
    details: list[str] = []
    for position in open_positions:
        open_side = normalize_side(position.side)
        if open_side == side:
            continue
        if position.symbol == intent.symbol:
            if FilterReason.CONFLICTING_POSITION not in reasons:
                reasons.append(FilterReason.CONFLICTING_POSITION)
            details.append(f"open {open_side} position on {position.symbol}")
            continue
        corr = _correlation(correlations, intent.symbol, position.symbol)
        if corr is not None and abs(corr) >= cfg.max_correlation:
            if FilterReason.CORRELATED_CONFLICT not in reasons:
                reasons.append(FilterReason.CORRELATED_CONFLICT)
            details.append(
                f"open {open_side} on correlated {position.symbol} (corr {corr:+.2f})"
            )
    if reasons:
        return FilterResult(allowed=False, reasons=tuple(reasons), details=tuple(details))
    return FilterResult.ok()


def quote_freshness(
    intent: OrderIntent,
    quote: Quote,
    config: FilterConfig | None = None,
) -> FilterResult:
    """Reject quotes dated after the decision or older than ``max_quote_age_ms``."""
    cfg = config or FilterConfig()
    order_ts = _aware(intent.ts, "intent.ts")
    quote_ts = _aware(quote.ts, "quote.ts")
    if quote_ts > order_ts:
        return FilterResult.blocked(
            FilterReason.FUTURE_QUOTE,
            f"quote from {quote.venue} dated {quote_ts.isoformat()} is after order time",
        )
    age_ms = (order_ts - quote_ts).total_seconds() * 1000.0
    if age_ms > cfg.max_quote_age_ms:
        return FilterResult.blocked(
            FilterReason.STALE_QUOTE,
            f"quote from {quote.venue} is {age_ms:.0f}ms old (max {cfg.max_quote_age_ms}ms)",
        )
    return FilterResult.ok()


def arbitrage_strategy_filter(intent: OrderIntent) -> FilterResult:
    """Reject strategies whose edge is arbitrage or quote latency."""
    kind = intent.strategy_kind.strip().lower()
    if kind != "directional":
        return FilterResult.blocked(
            FilterReason.ARBITRAGE_LOGIC,
            f"strategy kind {intent.strategy_kind!r} is not directional",
        )
    return FilterResult.ok()


def _leg_profit_bps(buy_ask: float, sell_bid: float, fee_bps: float) -> float:
    if buy_ask <= 0:
        raise ValueError("ask price must be positive")
    return (sell_bid - buy_ask) / buy_ask * 10_000.0 - 2.0 * fee_bps


def cross_venue_arbitrage(
    quote_a: Quote,
    quote_b: Quote,
    config: FilterConfig | None = None,
    fee_bps: float = 0.0,
) -> FilterResult:
    """Block when two venues' quotes lock in a positive profit after fees.

    Buying at one venue's ask and selling at the other's bid is checked in both
    directions; profit must strictly exceed ``min_cross_venue_profit_bps``.
    Quotes for different symbols are not comparable and pass.
    """
    cfg = config or FilterConfig()
    if quote_a.symbol != quote_b.symbol:
        return FilterResult.ok()
    best = max(
        _leg_profit_bps(quote_a.ask, quote_b.bid, fee_bps),
        _leg_profit_bps(quote_b.ask, quote_a.bid, fee_bps),
    )
    if best > cfg.min_cross_venue_profit_bps:
        return FilterResult.blocked(
            FilterReason.CROSSED_QUOTES,
            f"locked profit {best:.2f} bps across {quote_a.venue}/{quote_b.venue}",
        )
    return FilterResult.ok()


def evaluate_hard_filters(
    intent: OrderIntent,
    *,
    events: Sequence[NewsEvent] = (),
    open_positions: Sequence[OpenExposure] = (),
    correlations: Mapping[object, object] | None = None,
    quotes: Sequence[Quote] = (),
    config: FilterConfig | None = None,
    fee_bps: float = 0.0,
) -> FilterResult:
    """Run every hard filter and return the combined decision.

    Pure: no I/O, every input explicit. All reasons are collected rather than
    stopping at the first failure.
    """
    cfg = config or FilterConfig()
    results: list[FilterResult] = [
        arbitrage_strategy_filter(intent),
        news_blackout(intent, events, cfg),
        conflicting_exposure(intent, open_positions, correlations, cfg),
    ]
    symbol_quotes = [q for q in quotes if q.symbol == intent.symbol]
    for quote in symbol_quotes:
        results.append(quote_freshness(intent, quote, cfg))
    for i in range(len(symbol_quotes)):
        for j in range(i + 1, len(symbol_quotes)):
            results.append(cross_venue_arbitrage(symbol_quotes[i], symbol_quotes[j], cfg, fee_bps))
    return _combine(results)


__all__ = [
    "FilterConfig",
    "FilterReason",
    "FilterResult",
    "NewsEvent",
    "OpenExposure",
    "OrderIntent",
    "Quote",
    "arbitrage_strategy_filter",
    "conflicting_exposure",
    "cross_venue_arbitrage",
    "evaluate_hard_filters",
    "news_blackout",
    "normalize_side",
    "quote_freshness",
]
