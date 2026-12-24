"""Broker abstraction and PaperBroker (Phase 5a).

The :class:`Broker` protocol is the only surface the OMS uses to reach a venue:
submit, cancel, status, positions, balance. :class:`PaperBroker` implements it
against a supplied price feed / candle stream with deterministic order, fill
and position ids.

Fill model (identical to the Phase 3 backtester, via ``backtest.costs``):

- market entries/exits pay half the spread plus adverse slippage and the taker
  fee; take-profit targets are maker limit fills (no slippage);
- a stop that gaps through fills at the bar open, not at the stop level;
- **stop-first**: if a bar's range contains both the stop and a target, the
  stop is assumed to hit first and no target counts for that bar;
- TP1/TP2/TP3 close ``allocations[k] * initial_quantity`` (the last target
  closes whatever remains); an optional breakeven move after TP1 and an ATR
  trailing stop (moving only in the favorable direction, checked from the next
  bar) are supported;
- unknown symbols and invalid orders are rejected (``BrokerError`` subclasses).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Protocol, Sequence, runtime_checkable

from ..backtest.costs import CostModel
from ..data.schemas import Candle
from ..db.models import OrderSide, OrderStatus, PositionStatus
from ..risk.models import Direction

_EPS = 1e-12


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _positive(value: float, name: str) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise InvalidOrderError(f"{name} must be a positive finite number, got {value!r}")
    return float(value)


class BrokerError(Exception):
    """Base class for broker-level failures."""


class UnknownSymbolError(BrokerError):
    """The symbol is not registered with this broker."""


class InvalidOrderError(BrokerError):
    """The order request is structurally invalid or violates price rules."""


class OrderNotFoundError(BrokerError):
    """No order with that id exists at the broker."""


def _check_allocations(allocations: Sequence[float]) -> tuple[float, float, float]:
    if len(allocations) != 3:
        raise InvalidOrderError("allocations must hold three fractions (TP1, TP2, TP3)")
    values: list[float] = []
    for value in allocations:
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value <= 0
        ):
            raise InvalidOrderError("each allocation must be a positive finite number")
        values.append(float(value))
    if abs(sum(values) - 1.0) > 1e-9:
        raise InvalidOrderError(f"allocations must sum to 1.0, got {sum(values)}")
    return (values[0], values[1], values[2])


@dataclass(frozen=True)
class TrailingSpec:
    """Trail the remaining stop after ``activate_after_tp`` targets fill.

    The stop moves at each bar close to ``atr_mult * atr_at_entry`` behind the
    bar's favorable extreme and only ever in the favorable direction; it is
    checked from the next bar onwards.
    """

    activate_after_tp: int = 1
    atr_mult: float = 2.0
    atr_at_entry: float = 1.0

    def __post_init__(self) -> None:
        if self.activate_after_tp not in (1, 2):
            raise ValueError("activate_after_tp must be 1 or 2 (TP3 closes the position)")
        if not math.isfinite(self.atr_mult) or self.atr_mult <= 0:
            raise ValueError("atr_mult must be positive")
        if not math.isfinite(self.atr_at_entry) or self.atr_at_entry <= 0:
            raise ValueError("atr_at_entry must be positive")


@dataclass(frozen=True)
class BrokerFill:
    fill_id: str
    broker_order_id: str | None
    position_id: str | None
    symbol: str
    side: OrderSide
    quantity: float
    price: float
    fee: float
    fee_currency: str
    ts: datetime
    maker: bool
    reason: str
    gross_pnl: float = 0.0


@dataclass(frozen=True)
class BrokerOrderRequest:
    symbol: str
    side: OrderSide
    quantity: float
    order_type: str = "market"
    limit_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    take_profit_2: float | None = None
    take_profit_3: float | None = None
    client_order_id: str | None = None
    allocations: tuple[float, float, float] = (0.4, 0.3, 0.3)
    trailing: TrailingSpec | None = None
    breakeven_after_tp1: bool = False
    ts: datetime | None = None

    def __post_init__(self) -> None:
        if not self.symbol or not str(self.symbol).strip():
            raise InvalidOrderError("symbol is required")
        if not isinstance(self.side, OrderSide):
            try:
                object.__setattr__(self, "side", OrderSide(str(self.side).strip().lower()))
            except ValueError as exc:
                raise InvalidOrderError(f"invalid side {self.side!r}") from exc
        _positive(self.quantity, "quantity")
        order_type = str(self.order_type).strip().lower()
        if order_type not in ("market", "limit"):
            raise InvalidOrderError(f"unsupported order_type {self.order_type!r}")
        object.__setattr__(self, "order_type", order_type)
        if order_type == "limit":
            if self.limit_price is None:
                raise InvalidOrderError("limit order requires limit_price")
            _positive(self.limit_price, "limit_price")
        for name in ("stop_loss", "take_profit", "take_profit_2", "take_profit_3"):
            value = getattr(self, name)
            if value is not None:
                _positive(value, name)
        if self.take_profit_2 is not None and self.take_profit is None:
            raise InvalidOrderError("take_profit_2 requires take_profit (TP1)")
        if self.take_profit_3 is not None and self.take_profit_2 is None:
            raise InvalidOrderError("take_profit_3 requires take_profit_2")
        object.__setattr__(self, "allocations", _check_allocations(self.allocations))


@dataclass(frozen=True)
class BrokerOrder:
    broker_order_id: str
    client_order_id: str | None
    symbol: str
    side: OrderSide
    order_type: str
    quantity: float
    limit_price: float | None
    status: OrderStatus
    filled_quantity: float = 0.0
    avg_fill_price: float | None = None
    fee: float = 0.0
    stop_loss: float | None = None
    take_profit: float | None = None
    take_profit_2: float | None = None
    take_profit_3: float | None = None
    reject_reason: str | None = None
    position_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    fills: tuple[BrokerFill, ...] = ()


@dataclass(frozen=True)
class BrokerPosition:
    position_id: str
    symbol: str
    direction: Direction
    quantity: float
    remaining: float
    entry_price: float
    stop_loss: float | None
    take_profit_1: float | None
    take_profit_2: float | None
    take_profit_3: float | None
    status: PositionStatus
    opened_at: datetime
    closed_at: datetime | None
    exit_price: float | None
    realized_pnl: float
    entry_fee: float
    exit_fees: float
    stop_label: str
    tp_filled: int
    trailing_active: bool
    close_reason: str | None
    fills: tuple[BrokerFill, ...] = ()


@dataclass(frozen=True)
class BrokerBalance:
    balance: float
    equity: float
    realized_pnl: float
    fees_paid: float
    open_positions: int = 0
    currency: str = "USDT"


@runtime_checkable
class Broker(Protocol):
    """Minimal venue interface consumed by the OMS."""

    def submit_order(self, request: BrokerOrderRequest) -> BrokerOrder:  # pragma: no cover
        ...

    def cancel_order(self, broker_order_id: str) -> BrokerOrder:  # pragma: no cover
        ...

    def get_order(self, broker_order_id: str) -> BrokerOrder:  # pragma: no cover
        ...

    def get_positions(self, open_only: bool = True) -> list[BrokerPosition]:  # pragma: no cover
        ...

    def get_balance(self) -> BrokerBalance:  # pragma: no cover
        ...


# ---------------------------------------------------------------------------
# Internal mutable state
# ---------------------------------------------------------------------------


@dataclass
class _OrderState:
    broker_order_id: str
    client_order_id: str | None
    request: BrokerOrderRequest
    status: OrderStatus
    filled_quantity: float = 0.0
    avg_fill_price: float | None = None
    fee: float = 0.0
    reject_reason: str | None = None
    position_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    fills: list[BrokerFill] = field(default_factory=list)


@dataclass
class _PositionState:
    position_id: str
    symbol: str
    direction: Direction
    quantity: float
    remaining: float
    entry_price: float
    stop_loss: float | None
    initial_stop: float | None
    stop_label: str
    tp1: float | None
    tp2: float | None
    tp3: float | None
    allocations: tuple[float, float, float]
    trailing: TrailingSpec | None
    trailing_active: bool
    breakeven_after_tp1: bool
    opened_at: datetime
    status: PositionStatus = PositionStatus.OPEN
    closed_at: datetime | None = None
    close_reason: str | None = None
    tp_filled: int = 0
    entry_fee: float = 0.0
    fills: list[BrokerFill] = field(default_factory=list)
    exit_notional: float = 0.0
    exit_quantity: float = 0.0

    @property
    def exit_fees(self) -> float:
        return sum(f.fee for f in self.fills)

    @property
    def realized_pnl(self) -> float:
        return sum(f.gross_pnl for f in self.fills) - self.entry_fee - self.exit_fees

    @property
    def exit_price(self) -> float | None:
        if self.exit_quantity <= 0:
            return None
        return self.exit_notional / self.exit_quantity

    def targets(self) -> list[float]:
        return [level for level in (self.tp1, self.tp2, self.tp3) if level is not None]


class PaperBroker:
    """Deterministic in-memory broker filling against supplied prices/candles."""

    venue = "paper"

    def __init__(
        self,
        symbols: Iterable[str] = ("BTC/USDT",),
        *,
        initial_balance: float = 10_000.0,
        costs: CostModel | None = None,
        allocations: tuple[float, float, float] = (0.4, 0.3, 0.3),
        venue: str = "paper",
    ) -> None:
        if initial_balance <= 0:
            raise ValueError("initial_balance must be positive")
        self.symbols: set[str] = set(symbols)
        self.initial_balance = float(initial_balance)
        self.costs = costs or CostModel()
        self.allocations = _check_allocations(allocations)
        self.venue = venue
        self._order_seq = 0
        self._fill_seq = 0
        self._position_seq = 0
        self._orders: dict[str, _OrderState] = {}
        self._client_index: dict[str, str] = {}
        self._positions: dict[str, _PositionState] = {}
        self._last_price: dict[str, float] = {}
        self._last_ts: dict[str, datetime] = {}

    # -- market data feed ---------------------------------------------------
    def register_symbol(self, symbol: str) -> None:
        self.symbols.add(symbol)

    def set_price(self, symbol: str, price: float, ts: datetime | None = None) -> None:
        self._require_symbol(symbol)
        _positive(price, "price")
        self._last_price[symbol] = float(price)
        if ts is not None:
            self._last_ts[symbol] = _as_utc(ts)

    def _require_symbol(self, symbol: str) -> None:
        if symbol not in self.symbols:
            raise UnknownSymbolError(f"unknown symbol {symbol!r}")

    def _next_order_id(self) -> str:
        self._order_seq += 1
        return f"paper-ord-{self._order_seq:06d}"

    def _next_fill_id(self) -> str:
        self._fill_seq += 1
        return f"paper-fill-{self._fill_seq:06d}"

    def _next_position_id(self) -> str:
        self._position_seq += 1
        return f"paper-pos-{self._position_seq:06d}"

    # -- snapshots ----------------------------------------------------------
    def _order_snapshot(self, state: _OrderState) -> BrokerOrder:
        req = state.request
        return BrokerOrder(
            broker_order_id=state.broker_order_id,
            client_order_id=state.client_order_id,
            symbol=req.symbol,
            side=req.side,
            order_type=req.order_type,
            quantity=req.quantity,
            limit_price=req.limit_price,
            status=state.status,
            filled_quantity=state.filled_quantity,
            avg_fill_price=state.avg_fill_price,
            fee=state.fee,
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
            take_profit_2=req.take_profit_2,
            take_profit_3=req.take_profit_3,
            reject_reason=state.reject_reason,
            position_id=state.position_id,
            created_at=state.created_at,
            updated_at=state.updated_at,
            fills=tuple(state.fills),
        )

    def _position_snapshot(self, state: _PositionState) -> BrokerPosition:
        return BrokerPosition(
            position_id=state.position_id,
            symbol=state.symbol,
            direction=state.direction,
            quantity=state.quantity,
            remaining=state.remaining,
            entry_price=state.entry_price,
            stop_loss=state.stop_loss,
            take_profit_1=state.tp1,
            take_profit_2=state.tp2,
            take_profit_3=state.tp3,
            status=state.status,
            opened_at=state.opened_at,
            closed_at=state.closed_at,
            exit_price=state.exit_price,
            realized_pnl=state.realized_pnl,
            entry_fee=state.entry_fee,
            exit_fees=state.exit_fees,
            stop_label=state.stop_label,
            tp_filled=state.tp_filled,
            trailing_active=state.trailing_active,
            close_reason=state.close_reason,
            fills=tuple(state.fills),
        )

    # -- validation ---------------------------------------------------------
    @staticmethod
    def _direction(side: OrderSide) -> Direction:
        return Direction.LONG if side is OrderSide.BUY else Direction.SHORT

    @staticmethod
    def _validate_levels(request: BrokerOrderRequest, reference: float) -> None:
        direction = PaperBroker._direction(request.side)
        sl = request.stop_loss
        if sl is not None:
            if direction is Direction.LONG and sl >= reference:
                raise InvalidOrderError(f"long stop_loss {sl} must be below entry {reference}")
            if direction is Direction.SHORT and sl <= reference:
                raise InvalidOrderError(f"short stop_loss {sl} must be above entry {reference}")
        targets = [t for t in (request.take_profit, request.take_profit_2, request.take_profit_3) if t is not None]
        for target in targets:
            if direction is Direction.LONG and target <= reference:
                raise InvalidOrderError(f"long take profit {target} must be above entry {reference}")
            if direction is Direction.SHORT and target >= reference:
                raise InvalidOrderError(f"short take profit {target} must be below entry {reference}")
        for earlier, later in zip(targets, targets[1:]):
            if direction is Direction.LONG and later <= earlier:
                raise InvalidOrderError("long take profits must be increasing (TP1 < TP2 < TP3)")
            if direction is Direction.SHORT and later >= earlier:
                raise InvalidOrderError("short take profits must be decreasing (TP1 > TP2 > TP3)")

    # -- order entry --------------------------------------------------------
    def submit_order(self, request: BrokerOrderRequest) -> BrokerOrder:
        if not isinstance(request, BrokerOrderRequest):
            raise InvalidOrderError("submit_order requires a BrokerOrderRequest")
        self._require_symbol(request.symbol)
        if request.client_order_id and request.client_order_id in self._client_index:
            existing = self._orders[self._client_index[request.client_order_id]]
            return self._order_snapshot(existing)

        if request.order_type == "limit":
            assert request.limit_price is not None
            self._validate_levels(request, float(request.limit_price))
            ts = _as_utc(request.ts or self._last_ts.get(request.symbol) or datetime.now(timezone.utc))
            order_id = self._next_order_id()
            state = _OrderState(
                broker_order_id=order_id,
                client_order_id=request.client_order_id,
                request=request,
                status=OrderStatus.SUBMITTED,
                created_at=ts,
                updated_at=ts,
            )
            self._orders[order_id] = state
            if request.client_order_id:
                self._client_index[request.client_order_id] = order_id
            return self._order_snapshot(state)

        return self._fill_market_entry(request)

    def _fill_market_entry(self, request: BrokerOrderRequest) -> BrokerOrder:
        mid = self._last_price.get(request.symbol)
        if mid is None:
            raise InvalidOrderError(f"no price available for {request.symbol}")
        direction = self._direction(request.side)
        fill_price = self.costs.entry_fill(mid, direction)
        self._validate_levels(request, fill_price)
        ts = _as_utc(request.ts or self._last_ts.get(request.symbol) or datetime.now(timezone.utc))

        order_id = self._next_order_id()
        position_id = self._next_position_id()
        qty = float(request.quantity)
        fee = self.costs.fee(qty, fill_price, maker=False)
        fill = BrokerFill(
            fill_id=self._next_fill_id(),
            broker_order_id=order_id,
            position_id=position_id,
            symbol=request.symbol,
            side=request.side,
            quantity=qty,
            price=fill_price,
            fee=fee,
            fee_currency="USDT",
            ts=ts,
            maker=False,
            reason="entry",
            gross_pnl=0.0,
        )
        state = _OrderState(
            broker_order_id=order_id,
            client_order_id=request.client_order_id,
            request=request,
            status=OrderStatus.FILLED,
            filled_quantity=qty,
            avg_fill_price=fill_price,
            fee=fee,
            position_id=position_id,
            created_at=ts,
            updated_at=ts,
            fills=[fill],
        )
        self._orders[order_id] = state
        if request.client_order_id:
            self._client_index[request.client_order_id] = order_id

        position = _PositionState(
            position_id=position_id,
            symbol=request.symbol,
            direction=direction,
            quantity=qty,
            remaining=qty,
            entry_price=fill_price,
            stop_loss=request.stop_loss,
            initial_stop=request.stop_loss,
            stop_label="stop",
            tp1=request.take_profit,
            tp2=request.take_profit_2,
            tp3=request.take_profit_3,
            allocations=request.allocations,
            trailing=request.trailing,
            trailing_active=False,
            breakeven_after_tp1=request.breakeven_after_tp1,
            opened_at=ts,
            entry_fee=fee,
        )
        self._positions[position_id] = position
        return self._order_snapshot(state)

    # -- cancels / reads ----------------------------------------------------
    def cancel_order(self, broker_order_id: str) -> BrokerOrder:
        state = self._orders.get(broker_order_id)
        if state is None:
            raise OrderNotFoundError(f"unknown order {broker_order_id}")
        if state.status is OrderStatus.SUBMITTED:
            state.status = OrderStatus.CANCELLED
            state.updated_at = datetime.now(timezone.utc)
        return self._order_snapshot(state)

    def get_order(self, broker_order_id: str) -> BrokerOrder:
        state = self._orders.get(broker_order_id)
        if state is None:
            raise OrderNotFoundError(f"unknown order {broker_order_id}")
        return self._order_snapshot(state)

    def get_positions(self, open_only: bool = True) -> list[BrokerPosition]:
        states = [p for p in self._positions.values() if not open_only or p.status is PositionStatus.OPEN]
        return [self._position_snapshot(p) for p in states]

    def list_orders(self) -> list[BrokerOrder]:
        """All orders known to the broker, in submission order."""
        return [self._order_snapshot(o) for o in self._orders.values()]

    def get_balance(self) -> BrokerBalance:
        realized = sum(p.realized_pnl for p in self._positions.values())
        fees = sum(p.entry_fee + p.exit_fees for p in self._positions.values())
        balance = self.initial_balance + realized
        unrealized = 0.0
        open_count = 0
        for pos in self._positions.values():
            if pos.status is not PositionStatus.OPEN or pos.remaining <= 0:
                continue
            open_count += 1
            mark = self._last_price.get(pos.symbol, pos.entry_price)
            sign = 1.0 if pos.direction is Direction.LONG else -1.0
            unrealized += pos.remaining * (mark - pos.entry_price) * sign
        return BrokerBalance(
            balance=balance,
            equity=balance + unrealized,
            realized_pnl=realized,
            fees_paid=fees,
            open_positions=open_count,
        )

    # -- price stream processing -------------------------------------------
    def on_candle(self, symbol: str, candle: Candle) -> list[BrokerFill]:
        """Apply one closed bar to pending limit orders and open positions."""
        self._require_symbol(symbol)
        self._last_price[symbol] = float(candle.close)
        self._last_ts[symbol] = _as_utc(candle.ts)
        fills: list[BrokerFill] = []

        for order in list(self._orders.values()):
            if order.status is not OrderStatus.SUBMITTED or order.request.symbol != symbol:
                continue
            fills.extend(self._try_fill_limit(order, candle))

        for position in list(self._positions.values()):
            if position.status is not PositionStatus.OPEN or position.symbol != symbol:
                continue
            fills.extend(self._process_position(position, candle))
        return fills

    def on_price(self, symbol: str, price: float, ts: datetime) -> list[BrokerFill]:
        """Process one tick as a flat synthetic candle (high = low = price)."""
        candle = Candle(ts=_as_utc(ts), open=float(price), high=float(price), low=float(price), close=float(price), volume=0.0)
        return self.on_candle(symbol, candle)

    def _try_fill_limit(self, order: _OrderState, candle: Candle) -> list[BrokerFill]:
        req = order.request
        assert req.limit_price is not None
        limit = float(req.limit_price)
        is_buy = req.side is OrderSide.BUY
        triggered = candle.low <= limit if is_buy else candle.high >= limit
        if not triggered:
            return []
        fill_price = min(limit, candle.open) if is_buy else max(limit, candle.open)
        try:
            self._validate_levels(req, fill_price)
        except InvalidOrderError as exc:
            order.status = OrderStatus.REJECTED
            order.reject_reason = str(exc)
            order.updated_at = _as_utc(candle.ts)
            return []
        qty = float(req.quantity)
        ts = _as_utc(candle.ts)
        fee = self.costs.fee(qty, fill_price, maker=True)
        position_id = self._next_position_id()
        fill = BrokerFill(
            fill_id=self._next_fill_id(),
            broker_order_id=order.broker_order_id,
            position_id=position_id,
            symbol=req.symbol,
            side=req.side,
            quantity=qty,
            price=fill_price,
            fee=fee,
            fee_currency="USDT",
            ts=ts,
            maker=True,
            reason="entry",
        )
        order.status = OrderStatus.FILLED
        order.filled_quantity = qty
        order.avg_fill_price = fill_price
        order.fee = fee
        order.position_id = position_id
        order.updated_at = ts
        order.fills.append(fill)
        direction = self._direction(req.side)
        self._positions[position_id] = _PositionState(
            position_id=position_id,
            symbol=req.symbol,
            direction=direction,
            quantity=qty,
            remaining=qty,
            entry_price=fill_price,
            stop_loss=req.stop_loss,
            initial_stop=req.stop_loss,
            stop_label="stop",
            tp1=req.take_profit,
            tp2=req.take_profit_2,
            tp3=req.take_profit_3,
            allocations=req.allocations,
            trailing=req.trailing,
            trailing_active=False,
            breakeven_after_tp1=req.breakeven_after_tp1,
            opened_at=ts,
            entry_fee=fee,
        )
        return [fill]

    def _exit_fill(
        self,
        position: _PositionState,
        *,
        quantity: float,
        price: float,
        ts: datetime,
        reason: str,
        maker: bool,
    ) -> BrokerFill:
        sign = 1.0 if position.direction is Direction.LONG else -1.0
        gross = (price - position.entry_price) * quantity * sign
        fee = self.costs.fee(quantity, price, maker=maker)
        side = OrderSide.SELL if position.direction is Direction.LONG else OrderSide.BUY
        fill = BrokerFill(
            fill_id=self._next_fill_id(),
            broker_order_id=None,
            position_id=position.position_id,
            symbol=position.symbol,
            side=side,
            quantity=quantity,
            price=price,
            fee=fee,
            fee_currency="USDT",
            ts=ts,
            maker=maker,
            reason=reason,
            gross_pnl=gross,
        )
        position.fills.append(fill)
        position.remaining -= quantity
        if position.remaining < _EPS * max(1.0, position.quantity):
            position.remaining = 0.0
        position.exit_notional += price * quantity
        position.exit_quantity += quantity
        return fill

    def _close_remaining(
        self, position: _PositionState, *, price: float, ts: datetime, reason: str
    ) -> BrokerFill:
        fill = self._exit_fill(
            position,
            quantity=position.remaining,
            price=price,
            ts=ts,
            reason=reason,
            maker=False,
        )
        position.status = PositionStatus.CLOSED
        position.closed_at = ts
        position.close_reason = reason
        return fill

    def _process_position(self, position: _PositionState, candle: Candle) -> list[BrokerFill]:
        filled: list[BrokerFill] = []
        ts = _as_utc(candle.ts)
        is_long = position.direction is Direction.LONG

        # 1. Conservative intrabar rule: stop first; no target counts in that bar.
        if position.stop_loss is not None:
            stop = float(position.stop_loss)
            stopped = candle.low <= stop if is_long else candle.high >= stop
            if stopped:
                trigger_mid = self.costs.stop_trigger_mid(stop, candle.open, position.direction)
                exit_price = self.costs.market_exit_fill(trigger_mid, position.direction)
                filled.append(
                    self._close_remaining(position, price=exit_price, ts=ts, reason=position.stop_label)
                )
                return filled

        # 2. Targets (maker limit fills, no slippage).
        targets = position.targets()
        while position.tp_filled < len(targets) and position.remaining > 0:
            level = targets[position.tp_filled]
            reached = candle.high >= level if is_long else candle.low <= level
            if not reached:
                break
            fill_price = self.costs.limit_tp_fill(level, candle.open, position.direction)
            k = position.tp_filled
            if k == len(targets) - 1:
                qty = position.remaining
            else:
                qty = min(position.remaining, position.quantity * position.allocations[k])
            fill = self._exit_fill(
                position,
                quantity=qty,
                price=fill_price,
                ts=ts,
                reason=f"tp{k + 1}",
                maker=True,
            )
            filled.append(fill)
            position.tp_filled = k + 1
            if k == 0 and position.breakeven_after_tp1 and position.remaining > 0:
                entry = position.entry_price
                if is_long and entry > (position.stop_loss if position.stop_loss is not None else -math.inf):
                    position.stop_loss = entry
                    position.stop_label = "breakeven_stop"
                elif (not is_long) and entry < (position.stop_loss if position.stop_loss is not None else math.inf):
                    position.stop_loss = entry
                    position.stop_label = "breakeven_stop"
            if (
                position.trailing is not None
                and position.tp_filled >= position.trailing.activate_after_tp
            ):
                position.trailing_active = True
            if position.remaining <= 0:
                break

        if position.remaining <= 0:
            position.remaining = 0.0
            position.status = PositionStatus.CLOSED
            position.closed_at = ts
            position.close_reason = f"tp{min(position.tp_filled, 3)}"
            return filled

        # 3. Trailing stop update at the bar close (checked from the next bar).
        if position.trailing_active and position.trailing is not None:
            dist = position.trailing.atr_mult * position.trailing.atr_at_entry
            if is_long:
                new_stop = candle.high - dist
                if position.stop_loss is None or new_stop > position.stop_loss:
                    position.stop_loss = new_stop
                    position.stop_label = "trailing_stop"
            else:
                new_stop = candle.low + dist
                if position.stop_loss is None or new_stop < position.stop_loss:
                    position.stop_loss = new_stop
                    position.stop_label = "trailing_stop"
        return filled

    # -- explicit closes ----------------------------------------------------
    def close_position(
        self,
        position_id: str,
        *,
        ts: datetime | None = None,
        price: float | None = None,
        reason: str = "market_exit",
    ) -> BrokerPosition:
        position = self._positions.get(position_id)
        if position is None:
            raise OrderNotFoundError(f"unknown position {position_id}")
        if position.status is PositionStatus.CLOSED:
            return self._position_snapshot(position)
        mid = price if price is not None else self._last_price.get(position.symbol)
        if mid is None:
            raise InvalidOrderError(f"no price available to close {position.symbol}")
        ts = _as_utc(ts or self._last_ts.get(position.symbol) or datetime.now(timezone.utc))
        exit_price = self.costs.market_exit_fill(float(mid), position.direction)
        self._close_remaining(position, price=exit_price, ts=ts, reason=reason)
        return self._position_snapshot(position)


__all__ = [
    "Broker",
    "BrokerBalance",
    "BrokerError",
    "BrokerFill",
    "BrokerOrder",
    "BrokerOrderRequest",
    "BrokerPosition",
    "InvalidOrderError",
    "OrderNotFoundError",
    "PaperBroker",
    "TrailingSpec",
    "UnknownSymbolError",
]
