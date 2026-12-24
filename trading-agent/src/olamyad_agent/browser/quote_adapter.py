"""Reads market quotes, account balance and positions from the browser worker.

Primary source: structured network captures (XHR / WebSocket JSON payloads
recorded by the driver). Fallback: DOM parsing of the named selectors. DOM is
second choice only (ARCHITECTURE.md B1).

Canonical schemas: :class:`Quote`, :class:`Balance`, :class:`Position`,
:class:`AccountSnapshot`; candles reuse :class:`olamyad_agent.data.schemas.Candle`.

The payload shapes this module understands (``{"quotes": [...]}``,
``{"positions": [...]}``, ...) and the endpoint URL patterns in
``DEFAULT_ENDPOINTS`` are SYNTHETIC PLACEHOLDERS shaped after typical retail
trading web apps. They are NOT captured from Olymptrade traffic and must be
confirmed against a logged-in demo account before use (docs/BROWSER_WORKER.md).
The test fixtures under ``tests/fixtures/browser/`` are synthetic too.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ..data.schemas import Candle, Timeframe
from ..risk.models import Direction
from .driver import BrowserDriver, ElementInfo, NetworkCapture
from .selectors import SELECTORS


class QuoteAdapterError(Exception):
    """Base class for quote/account/position read failures."""


class QuoteParseError(QuoteAdapterError):
    """A captured or scraped payload did not match any understood shape."""


class QuoteReadError(QuoteAdapterError):
    """No usable data was available from network capture or DOM."""


# ---------------------------------------------------------------------------
# Canonical schemas
# ---------------------------------------------------------------------------


def _utc_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        try:
            value = float(str(value).replace(",", ""))
        except (TypeError, ValueError) as exc:
            raise QuoteParseError(f"{name} is not numeric: {value!r}") from exc
    number = float(value)
    if not math.isfinite(number):
        raise QuoteParseError(f"{name} is not finite: {value!r}")
    return number


def parse_timestamp(value: Any, *, default: datetime | None = None) -> datetime:
    """Parse epoch seconds/ms/us or ISO-8601 text into an aware UTC datetime."""
    if value is None or value == "":
        if default is not None:
            return _utc_aware(default)
        raise QuoteParseError("missing timestamp")
    if isinstance(value, datetime):
        return _utc_aware(value)
    if isinstance(value, bool):
        raise QuoteParseError(f"invalid timestamp: {value!r}")
    if isinstance(value, (int, float)):
        number = float(value)
        magnitude = abs(number)
        if magnitude >= 1e14:  # microseconds
            number = number / 1e6
        elif magnitude >= 1e11:  # milliseconds
            number = number / 1e3
        try:
            return datetime.fromtimestamp(number, tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise QuoteParseError(f"invalid epoch timestamp: {value!r}") from exc
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return parse_timestamp(None, default=default)
        try:
            number = float(text)
        except ValueError:
            number = None
        if number is not None:
            return parse_timestamp(number)
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            return _utc_aware(datetime.fromisoformat(normalized))
        except ValueError as exc:
            raise QuoteParseError(f"invalid timestamp string: {value!r}") from exc
    raise QuoteParseError(f"invalid timestamp: {value!r}")


def normalize_symbol(symbol: str) -> str:
    """Matching key for symbols: uppercase, separators removed (EUR/USD -> EURUSD)."""
    return re.sub(r"[/_\-\s]", "", str(symbol)).upper()


_DIRECTION_ALIASES = {
    "up": Direction.LONG,
    "long": Direction.LONG,
    "buy": Direction.LONG,
    "call": Direction.LONG,
    "down": Direction.SHORT,
    "short": Direction.SHORT,
    "sell": Direction.SHORT,
    "put": Direction.SHORT,
}


def parse_direction(value: Any) -> Direction:
    if isinstance(value, Direction):
        return value
    key = str(value or "").strip().lower()
    if key in _DIRECTION_ALIASES:
        return _DIRECTION_ALIASES[key]
    raise QuoteParseError(f"unknown direction: {value!r}")


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: float
    ask: float
    ts: datetime
    source: str = "network"

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise QuoteParseError("quote symbol must be a non-empty string")
        bid = _finite(self.bid, "bid")
        ask = _finite(self.ask, "ask")
        if bid <= 0 or ask <= 0:
            raise QuoteParseError(f"quote prices must be positive: bid={bid}, ask={ask}")
        if ask < bid:
            raise QuoteParseError(f"crossed quote: bid={bid} > ask={ask}")
        object.__setattr__(self, "bid", bid)
        object.__setattr__(self, "ask", ask)
        object.__setattr__(self, "ts", _utc_aware(self.ts))

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "bid": self.bid,
            "ask": self.ask,
            "ts": self.ts.isoformat(),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Quote":
        return cls(
            symbol=str(data["symbol"]),
            bid=float(data["bid"]),
            ask=float(data["ask"]),
            ts=parse_timestamp(data["ts"]),
            source=str(data.get("source", "network")),
        )


@dataclass(frozen=True)
class Balance:
    currency: str
    total: float
    available: float | None = None
    equity: float | None = None
    ts: datetime | None = None
    source: str = "network"

    def __post_init__(self) -> None:
        currency = str(self.currency or "").strip().upper()
        if not currency:
            raise QuoteParseError("balance currency is required")
        total = _finite(self.total, "total")
        if total < 0:
            raise QuoteParseError(f"balance total cannot be negative: {total}")
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "total", total)
        if self.available is not None:
            object.__setattr__(self, "available", _finite(self.available, "available"))
        if self.equity is not None:
            object.__setattr__(self, "equity", _finite(self.equity, "equity"))
        if self.ts is not None:
            object.__setattr__(self, "ts", _utc_aware(self.ts))

    def to_dict(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "total": self.total,
            "available": self.available,
            "equity": self.equity,
            "ts": self.ts.isoformat() if self.ts else None,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Balance":
        ts = data.get("ts")
        return cls(
            currency=str(data["currency"]),
            total=float(data["total"]),
            available=None if data.get("available") is None else float(data["available"]),
            equity=None if data.get("equity") is None else float(data["equity"]),
            ts=parse_timestamp(ts) if ts else None,
            source=str(data.get("source", "network")),
        )


@dataclass(frozen=True)
class Position:
    position_id: str
    symbol: str
    direction: Direction
    size: float
    entry_price: float
    opened_at: datetime | None = None
    expiry_at: datetime | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    pnl: float | None = None
    source: str = "network"

    def __post_init__(self) -> None:
        if not isinstance(self.position_id, str) or not self.position_id:
            raise QuoteParseError("position_id must be a non-empty string")
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise QuoteParseError("position symbol must be a non-empty string")
        if not isinstance(self.direction, Direction):
            object.__setattr__(self, "direction", parse_direction(self.direction))
        size = _finite(self.size, "size")
        if size <= 0:
            raise QuoteParseError(f"position size must be positive: {size}")
        object.__setattr__(self, "size", size)
        object.__setattr__(self, "entry_price", _finite(self.entry_price, "entry_price"))
        for name in ("opened_at", "expiry_at"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _utc_aware(value))
        for name in ("stop_loss", "take_profit", "pnl"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _finite(value, name))

    def to_dict(self) -> dict[str, Any]:
        return {
            "position_id": self.position_id,
            "symbol": self.symbol,
            "direction": self.direction.value,
            "size": self.size,
            "entry_price": self.entry_price,
            "opened_at": self.opened_at.isoformat() if self.opened_at else None,
            "expiry_at": self.expiry_at.isoformat() if self.expiry_at else None,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "pnl": self.pnl,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Position":
        def _ts(key: str) -> datetime | None:
            value = data.get(key)
            return parse_timestamp(value) if value else None

        return cls(
            position_id=str(data["position_id"]),
            symbol=str(data["symbol"]),
            direction=parse_direction(data["direction"]),
            size=float(data["size"]),
            entry_price=float(data["entry_price"]),
            opened_at=_ts("opened_at"),
            expiry_at=_ts("expiry_at"),
            stop_loss=None if data.get("stop_loss") is None else float(data["stop_loss"]),
            take_profit=None if data.get("take_profit") is None else float(data["take_profit"]),
            pnl=None if data.get("pnl") is None else float(data["pnl"]),
            source=str(data.get("source", "network")),
        )


@dataclass(frozen=True)
class AccountSnapshot:
    balance: Balance
    positions: tuple[Position, ...] = ()
    ts: datetime | None = None
    source: str = "network"

    def to_dict(self) -> dict[str, Any]:
        return {
            "balance": self.balance.to_dict(),
            "positions": [p.to_dict() for p in self.positions],
            "ts": self.ts.isoformat() if self.ts else None,
            "source": self.source,
        }


# ---------------------------------------------------------------------------
# Payload parsers (network)
# ---------------------------------------------------------------------------


def _first_present(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _extract_quote_dict(item: Mapping[str, Any]) -> Quote:
    symbol = _first_present(item, "symbol", "asset", "instrument", "pair", "ticker")
    if not isinstance(symbol, str) or not symbol.strip():
        raise QuoteParseError(f"quote entry has no symbol: {item!r}")
    bid = _first_present(item, "bid", "bidPrice", "bid_price", "b")
    ask = _first_present(item, "ask", "askPrice", "ask_price", "a")
    if bid is None or ask is None:
        last = _first_present(item, "last", "price", "lastPrice", "last_price")
        if last is None:
            raise QuoteParseError(f"quote entry has no bid/ask: {item!r}")
        bid = ask = last
    ts_raw = _first_present(item, "ts", "timestamp", "time", "t")
    ts = parse_timestamp(ts_raw) if ts_raw is not None else datetime.now(timezone.utc)
    return Quote(symbol=symbol.strip(), bid=bid, ask=ask, ts=ts)


def parse_quotes_payload(payload: Any, *, ts: datetime | None = None) -> list[Quote]:
    """Parse understood quote payload shapes.

    Accepted (synthetic placeholder shapes):
      {"quotes": [{"symbol": ..., "bid": ..., "ask": ..., "ts": ...}, ...]}
      {"quotes": {"EURUSD": {"bid": ..., "ask": ...}, ...}}
      {"type": "quote", "data": {"symbol": ..., "bid": ..., "ask": ...}}
      [{"symbol": ..., "bid": ..., "ask": ...}, ...]
    """
    default_ts = _utc_aware(ts) if ts is not None else datetime.now(timezone.utc)
    items: Iterable[Any]
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, Mapping):
        if isinstance(payload.get("quotes"), list):
            items = payload["quotes"]
        elif isinstance(payload.get("quotes"), Mapping):
            items = [{"symbol": k, **dict(v)} for k, v in payload["quotes"].items() if isinstance(v, Mapping)]
        elif str(payload.get("type", "")).lower() in {"quote", "tick", "price"} and isinstance(payload.get("data"), Mapping):
            items = [payload["data"]]
        elif isinstance(payload.get("data"), list):
            items = payload["data"]
        elif _first_present(payload, "symbol", "asset", "instrument") and _first_present(
            payload, "bid", "ask", "last", "price"
        ) is not None:
            items = [payload]
        else:
            raise QuoteParseError("payload does not look like a quotes response")
    else:
        raise QuoteParseError("payload does not look like a quotes response")

    quotes: list[Quote] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise QuoteParseError(f"quote entry is not an object: {item!r}")
        quote = _extract_quote_dict(item)
        if _first_present(item, "ts", "timestamp", "time", "t") is None:
            quote = Quote(quote.symbol, quote.bid, quote.ask, default_ts)
        quotes.append(quote)
    return quotes


def parse_balance_payload(payload: Any, *, ts: datetime | None = None) -> Balance:
    """Parse a balance/account payload.

    Accepted shapes:
      {"balance": {"currency": "USD", "total": 10000, "available": 9500, "equity": 10000}}
      {"account": {"currency": "USD", "balance": 10000, "free": 9500}}
      {"currency": "USD", "balance": 10000, "equity": 10000}
    """
    default_ts = _utc_aware(ts) if ts is not None else datetime.now(timezone.utc)
    if not isinstance(payload, Mapping):
        raise QuoteParseError("balance payload must be an object")
    source: Mapping[str, Any] = payload
    for wrapper in ("balance", "account", "data"):
        inner = payload.get(wrapper)
        if isinstance(inner, Mapping) and (
            "total" in inner or "balance" in inner or "equity" in inner or "amount" in inner
        ):
            source = inner
            break
    total = _first_present(source, "total", "balance", "equity", "amount")
    if total is None:
        raise QuoteParseError("balance payload has no total/balance field")
    available = _first_present(source, "available", "free", "available_balance", "availableBalance")
    equity = _first_present(source, "equity", "net_equity", "netEquity")
    currency = _first_present(source, "currency", "ccy") or payload.get("currency") or "USD"
    ts_raw = _first_present(source, "ts", "timestamp", "time") or _first_present(
        payload, "ts", "timestamp", "time"
    )
    parsed_ts = parse_timestamp(ts_raw) if ts_raw is not None else default_ts
    return Balance(
        currency=str(currency),
        total=total,
        available=available,
        equity=equity,
        ts=parsed_ts,
        source="network",
    )


def _parse_position_item(item: Mapping[str, Any], index: int, ts: datetime) -> Position:
    symbol = _first_present(item, "symbol", "asset", "instrument", "pair")
    if not isinstance(symbol, str) or not symbol.strip():
        raise QuoteParseError(f"position entry has no symbol: {item!r}")
    raw_direction = _first_present(item, "direction", "side", "type", "order_type")
    direction = parse_direction(raw_direction)
    size = _first_present(item, "size", "amount", "volume", "stake", "quantity")
    if size is None:
        raise QuoteParseError(f"position entry has no size/amount: {item!r}")
    entry = _first_present(item, "entry_price", "entryPrice", "open_price", "openPrice", "price", "rate")
    if entry is None:
        raise QuoteParseError(f"position entry has no entry price: {item!r}")
    position_id = _first_present(item, "id", "position_id", "positionId", "trade_id", "tradeId")
    opened_raw = _first_present(item, "opened_at", "openedAt", "open_time", "openTime", "created_at")
    if not position_id:
        opened_key = str(opened_raw) if opened_raw is not None else f"{index}"
        position_id = f"{normalize_symbol(symbol)}-{direction.value}-{size}-{opened_key}"
    expiry_raw = _first_present(item, "expiry_at", "expiryAt", "expires_at", "expiresAt")
    stop_raw = _first_present(item, "stop_loss", "stopLoss", "sl")
    take_raw = _first_present(item, "take_profit", "takeProfit", "tp")
    pnl_raw = _first_present(item, "pnl", "unrealized_pnl", "unrealizedPnl", "profit")
    return Position(
        position_id=str(position_id),
        symbol=symbol.strip(),
        direction=direction,
        size=size,
        entry_price=entry,
        opened_at=parse_timestamp(opened_raw) if opened_raw is not None else None,
        expiry_at=parse_timestamp(expiry_raw) if expiry_raw is not None else None,
        stop_loss=stop_raw,
        take_profit=take_raw,
        pnl=pnl_raw,
        source="network",
    )


def parse_positions_payload(payload: Any, *, ts: datetime | None = None) -> list[Position]:
    """Parse an open-positions payload (a full snapshot of open positions).

    Accepted shapes:
      {"positions": [ {...}, ... ]}
      {"open_positions": [...]} / {"openPositions": [...]} / {"trades": [...]}
      {"data": [...]}
      [ {...}, ... ]
    An empty list is a valid "flat" snapshot.
    """
    default_ts = _utc_aware(ts) if ts is not None else datetime.now(timezone.utc)
    items: Any
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, Mapping):
        for key in ("positions", "open_positions", "openPositions", "trades", "data"):
            if key in payload and isinstance(payload[key], list):
                items = payload[key]
                break
        else:
            raise QuoteParseError("payload does not look like a positions snapshot")
    else:
        raise QuoteParseError("payload does not look like a positions snapshot")
    positions: list[Position] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise QuoteParseError(f"position entry is not an object: {item!r}")
        positions.append(_parse_position_item(item, index, default_ts))
    return positions


def parse_candles_payload(
    payload: Any, *, timeframe: Timeframe | str, ts: datetime | None = None
) -> list[Candle]:
    """Parse candle payloads: dict rows or [t, o, h, l, c, v] arrays."""
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    items: Any
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, Mapping):
        for key in ("candles", "bars", "data", "klines"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
        else:
            raise QuoteParseError("payload does not look like a candles response")
    else:
        raise QuoteParseError("payload does not look like a candles response")
    candles: list[Candle] = []
    for index, item in enumerate(items):
        if isinstance(item, Mapping):
            open_raw = _first_present(item, "ts", "time", "t", "timestamp")
            o = _first_present(item, "open", "o")
            h = _first_present(item, "high", "h")
            l = _first_present(item, "low", "l")
            c = _first_present(item, "close", "c")
            v = _first_present(item, "volume", "v")
            if v is None:
                v = 0.0
        elif isinstance(item, (list, tuple)) and len(item) >= 5:
            open_raw = item[0]
            o, h, l, c = item[1], item[2], item[3], item[4]
            v = item[5] if len(item) > 5 else 0.0
        else:
            raise QuoteParseError(f"candle[{index}] has an unsupported shape: {item!r}")
        if None in (open_raw, o, h, l, c):
            raise QuoteParseError(f"candle[{index}] is missing OHLC fields")
        bar_ts = parse_timestamp(open_raw)
        candle = Candle(
            ts=bar_ts,
            open=_finite(o, "open"),
            high=_finite(h, "high"),
            low=_finite(l, "low"),
            close=_finite(c, "close"),
            volume=_finite(v, "volume"),
        )
        if candle.high < candle.low:
            raise QuoteParseError(f"candle[{index}] high < low")
        candles.append(candle)
    # sanity: bars must align to the timeframe and be ascending
    if any(candles[i].ts >= candles[i + 1].ts for i in range(len(candles) - 1)):
        raise QuoteParseError(f"candles are not in ascending time order for {tf.value}")
    return candles


# ---------------------------------------------------------------------------
# DOM fallback parsers
# ---------------------------------------------------------------------------

_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}
_NUMBER_RE = re.compile(r"-?\d[\d\s.,]*")
_CODE_RE = re.compile(r"\b([A-Z]{3})\b")


def _parse_localized_number(text: str) -> float:
    token = _NUMBER_RE.search(text)
    if not token:
        raise QuoteParseError(f"no number found in {text!r}")
    raw = token.group(0).strip().rstrip(".,")
    raw = raw.replace(" ", "").replace("\u00a0", "")
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        if re.fullmatch(r"-?\d{1,3}(,\d{3})+", raw):
            raw = raw.replace(",", "")
        else:
            raw = raw.replace(",", ".")
    elif raw.count(".") > 1:
        raw = raw.replace(".", "")
    return _finite(raw, "number")


def parse_balance_dom(info: ElementInfo, *, ts: datetime | None = None) -> Balance:
    """Parse a displayed balance like "$10,000.00", "10 000,50 EUR", "€950.25"."""
    text = (info.text or "").strip()
    if not text:
        raise QuoteParseError("balance element has no text")
    currency: str | None = None
    for symbol, code in _CURRENCY_SYMBOLS.items():
        if symbol in text:
            currency = code
            break
    if currency is None:
        match = _CODE_RE.search(_NUMBER_RE.sub(" ", text))
        if match:
            currency = match.group(1)
    if currency is None:
        currency = "USD"
    total = _parse_localized_number(text)
    return Balance(
        currency=currency,
        total=total,
        available=None,
        equity=None,
        ts=_utc_aware(ts) if ts is not None else datetime.now(timezone.utc),
        source="dom",
    )


def parse_quotes_dom(elements: Sequence[ElementInfo], *, ts: datetime | None = None) -> list[Quote]:
    """Parse watchlist rows carrying data-symbol/data-bid/data-ask (or "SYM bid ask" text)."""
    default_ts = _utc_aware(ts) if ts is not None else datetime.now(timezone.utc)
    quotes: list[Quote] = []
    for element in elements:
        attrs = dict(element.attributes or {})
        symbol = attrs.get("data-symbol")
        bid_raw = attrs.get("data-bid")
        ask_raw = attrs.get("data-ask")
        row_ts = parse_timestamp(attrs["data-ts"]) if attrs.get("data-ts") else default_ts
        if not (symbol and bid_raw and ask_raw):
            parts = (element.text or "").split()
            if len(parts) >= 3:
                symbol = symbol or parts[0]
                bid_raw = bid_raw or parts[1]
                ask_raw = ask_raw or parts[2]
        if not (symbol and bid_raw and ask_raw):
            raise QuoteParseError(f"quote row does not expose symbol/bid/ask: {attrs!r}")
        quotes.append(
            Quote(
                symbol=symbol.strip(),
                bid=_parse_localized_number(str(bid_raw)),
                ask=_parse_localized_number(str(ask_raw)),
                ts=row_ts,
                source="dom",
            )
        )
    return quotes


def parse_positions_dom(elements: Sequence[ElementInfo], *, ts: datetime | None = None) -> list[Position]:
    """Parse position rows carrying data-position-id/data-symbol/data-direction/data-size/data-entry-price."""
    default_ts = _utc_aware(ts) if ts is not None else datetime.now(timezone.utc)
    positions: list[Position] = []
    for index, element in enumerate(elements):
        attrs = dict(element.attributes or {})
        symbol = attrs.get("data-symbol")
        direction = attrs.get("data-direction")
        size = attrs.get("data-size") or attrs.get("data-amount")
        entry = attrs.get("data-entry-price") or attrs.get("data-entry")
        if not (symbol and direction and size and entry):
            raise QuoteParseError(f"position row does not expose required data-* attributes: {attrs!r}")
        position_id = attrs.get("data-position-id") or f"dom-{normalize_symbol(symbol)}-{index}"
        opened = attrs.get("data-opened-at")
        expiry = attrs.get("data-expiry-at")
        pnl = attrs.get("data-pnl")
        positions.append(
            Position(
                position_id=position_id,
                symbol=symbol,
                direction=parse_direction(direction),
                size=_parse_localized_number(size),
                entry_price=_parse_localized_number(entry),
                opened_at=parse_timestamp(opened) if opened else None,
                expiry_at=parse_timestamp(expiry) if expiry else None,
                pnl=_parse_localized_number(pnl) if pnl else None,
                source="dom",
            )
        )
    return positions


# ---------------------------------------------------------------------------
# Endpoint routing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EndpointSpec:
    kind: str  # quotes | account | positions | candles
    pattern: re.Pattern[str]
    description: str
    verified: bool = False


# SYNTHETIC placeholders: URL patterns are guesses, not captured Olymptrade traffic.
DEFAULT_ENDPOINTS: tuple[EndpointSpec, ...] = (
    EndpointSpec(
        "quotes",
        re.compile(r"(quotes?|ticks?|prices?|stream)(/|\?|$)", re.IGNORECASE),
        "Quote/tick REST or WebSocket endpoint (synthetic placeholder).",
    ),
    EndpointSpec(
        "account",
        re.compile(r"(accounts?|balances?|wallet)(/|\?|$)", re.IGNORECASE),
        "Account/balance endpoint (synthetic placeholder).",
    ),
    EndpointSpec(
        "positions",
        re.compile(r"(positions?|open-?positions?|open-?trades?|portfolio)(/|\?|$)", re.IGNORECASE),
        "Open positions snapshot endpoint (synthetic placeholder).",
    ),
    EndpointSpec(
        "candles",
        re.compile(r"(candles?|bars?|klines?|charts?|history)(/|\?|$)", re.IGNORECASE),
        "Candle/chart history endpoint (synthetic placeholder).",
    ),
)


def _payload_shape_kind(payload: Any) -> str | None:
    if isinstance(payload, Mapping):
        if "quotes" in payload:
            return "quotes"
        if str(payload.get("type", "")).lower() in {"quote", "tick", "price"} and "data" in payload:
            return "quotes"
        for key in ("positions", "open_positions", "openPositions"):
            if key in payload:
                return "positions"
        if "candles" in payload or "klines" in payload:
            return "candles"
        if any(key in payload for key in ("balance", "equity", "available", "free")) and any(
            key in payload for key in ("currency", "total", "balance", "equity")
        ):
            lower_keys = {str(k).lower() for k in payload}
            if "balance" in lower_keys or "equity" in lower_keys or "available" in lower_keys:
                return "account"
        if "symbol" in payload and ("bid" in payload or "ask" in payload):
            return "quotes"
    return None


class QuoteAdapter:
    """Turns driver captures / DOM into canonical quotes, balance and positions."""

    def __init__(self, *, endpoints: Sequence[EndpointSpec] | None = None) -> None:
        self.endpoints: tuple[EndpointSpec, ...] = tuple(endpoints or DEFAULT_ENDPOINTS)

    # -- classification ----------------------------------------------------

    def classify(self, capture: NetworkCapture) -> str | None:
        url = capture.url or ""
        for endpoint in self.endpoints:
            if endpoint.pattern.search(url):
                # a websocket stream of account updates is possible; shape wins for ws
                if capture.kind == "websocket":
                    kind = _payload_shape_kind(capture.payload)
                    if kind is not None:
                        return kind
                return endpoint.kind
        return _payload_shape_kind(capture.payload)

    def parse_capture(
        self, capture: NetworkCapture, *, timeframe: Timeframe | str = Timeframe.M1
    ) -> tuple[str, Any] | None:
        kind = self.classify(capture)
        if kind is None or capture.payload is None:
            return None
        ts = capture.received_at
        if kind == "quotes":
            return kind, parse_quotes_payload(capture.payload, ts=ts)
        if kind == "account":
            return kind, parse_balance_payload(capture.payload, ts=ts)
        if kind == "positions":
            return kind, parse_positions_payload(capture.payload, ts=ts)
        if kind == "candles":
            return kind, parse_candles_payload(capture.payload, timeframe=timeframe, ts=ts)
        return None

    # -- from captures -----------------------------------------------------

    def quotes_from_captures(
        self, captures: Sequence[NetworkCapture], *, since: float | None = None
    ) -> dict[str, Quote]:
        latest: dict[str, Quote] = {}
        for capture in captures:
            if since is not None and capture.ts < since:
                continue
            kind = self.classify(capture)
            if kind != "quotes" or capture.payload is None:
                continue
            for quote in parse_quotes_payload(capture.payload, ts=capture.received_at):
                latest[normalize_symbol(quote.symbol)] = quote
        return latest

    def balance_from_captures(
        self, captures: Sequence[NetworkCapture], *, since: float | None = None
    ) -> Balance | None:
        latest: Balance | None = None
        for capture in captures:
            if since is not None and capture.ts < since:
                continue
            if self.classify(capture) != "account" or capture.payload is None:
                continue
            latest = parse_balance_payload(capture.payload, ts=capture.received_at)
        return latest

    def positions_from_captures(
        self, captures: Sequence[NetworkCapture], *, since: float | None = None
    ) -> list[Position] | None:
        latest: list[Position] | None = None
        for capture in captures:
            if since is not None and capture.ts < since:
                continue
            if self.classify(capture) != "positions" or capture.payload is None:
                continue
            latest = parse_positions_payload(capture.payload, ts=capture.received_at)
        return latest

    # -- driver-facing reads (captures first, DOM fallback) ----------------

    def read_quotes(
        self,
        driver: BrowserDriver,
        *,
        symbols: Sequence[str] | None = None,
        since: float | None = None,
    ) -> dict[str, Quote]:
        captures = driver.read_network(since=since)
        quotes = self.quotes_from_captures(captures)
        if not quotes:
            rows = driver.query_all(SELECTORS["quotes.row"].selector)
            if rows:
                quotes = {normalize_symbol(q.symbol): q for q in parse_quotes_dom(rows)}
        if symbols is not None:
            wanted = {normalize_symbol(s) for s in symbols}
            quotes = {k: v for k, v in quotes.items() if k in wanted}
        return quotes

    def read_balance(self, driver: BrowserDriver, *, since: float | None = None) -> Balance:
        captures = driver.read_network(since=since)
        balance = self.balance_from_captures(captures)
        if balance is not None:
            return balance
        element = driver.query(SELECTORS["account.balance"].selector)
        if element is not None and (element.text or "").strip():
            return parse_balance_dom(element, ts=datetime.now(timezone.utc))
        raise QuoteReadError("no balance data in network captures or account.balance element")

    def read_positions(
        self, driver: BrowserDriver, *, since: float | None = None
    ) -> list[Position]:
        captures = driver.read_network(since=since)
        positions = self.positions_from_captures(captures)
        if positions is not None:
            return positions
        rows = driver.query_all(SELECTORS["positions.row"].selector)
        if rows:
            return parse_positions_dom(rows, ts=datetime.now(timezone.utc))
        empty = driver.query(SELECTORS["positions.empty_state"].selector)
        if empty is not None and empty.visible:
            # the explicit "no open positions" state is on screen: flat
            return []
        raise QuoteReadError("no positions data in network captures or DOM")

    def read_account(self, driver: BrowserDriver, *, since: float | None = None) -> AccountSnapshot:
        balance = self.read_balance(driver, since=since)
        positions = self.read_positions(driver, since=since)
        return AccountSnapshot(
            balance=balance,
            positions=tuple(positions),
            ts=datetime.now(timezone.utc),
            source=balance.source if all(p.source == balance.source for p in positions) else "mixed",
        )


def find_matching_position(
    positions: Iterable[Position],
    *,
    symbol: str,
    direction: Direction,
    size: float,
    tolerance: float = 1e-6,
    exclude_ids: Iterable[str] = (),
) -> Position | None:
    """First open position matching symbol, direction and size (abs tolerance)."""
    wanted_symbol = normalize_symbol(symbol)
    excluded = set(exclude_ids)
    for position in positions:
        if position.position_id in excluded:
            continue
        if normalize_symbol(position.symbol) != wanted_symbol:
            continue
        if position.direction is not direction:
            continue
        if abs(position.size - float(size)) > max(tolerance, 1e-9 * abs(float(size))):
            continue
        return position
    return None


__all__ = [
    "AccountSnapshot",
    "Balance",
    "DEFAULT_ENDPOINTS",
    "EndpointSpec",
    "Position",
    "Quote",
    "QuoteAdapter",
    "QuoteAdapterError",
    "QuoteParseError",
    "QuoteReadError",
    "find_matching_position",
    "normalize_symbol",
    "parse_balance_dom",
    "parse_balance_payload",
    "parse_candles_payload",
    "parse_direction",
    "parse_positions_dom",
    "parse_positions_payload",
    "parse_quotes_dom",
    "parse_quotes_payload",
    "parse_timestamp",
]
