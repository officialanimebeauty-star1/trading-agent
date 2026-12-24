"""Risk-gated order-intent path (Phase 4).

A triggered signal is turned into a concrete entry intent only through
:func:`create_order_intent`, which is the single public entry point. That
function always runs the Phase 2 hard filters (``market/filters.py``) and the
existing :class:`RiskEngine` (all limits, including the kill switch). Only when
both pass does it produce an approved intent with a computed quantity and
notional, persist a pending ``orders`` row with the retry-safe idempotency key
derived from the signal id, and write the decision to ``audit_log``.

No other function in this module returns an order intent, and
:class:`OrderIntentDecision` refuses to be constructed as approved without the
approved :class:`RiskDecision` and passing :class:`FilterResult` as evidence
(duplicates aside, which point at an existing persisted order).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db.models import AuditLog, Order, OrderSide, OrderStatus, Signal as SignalRow
from ..market.filters import (
    FilterConfig,
    FilterResult,
    OpenExposure,
    OrderIntent as FilterOrderIntent,
    evaluate_hard_filters,
)
from ..risk.engine import RiskEngine
from ..risk.models import AccountState, Direction, OrderRequest, RiskDecision
from ..strategies.models import FilterContext

SIGNAL_NOT_TRIGGERED = "signal_not_triggered"
SIGNAL_EXPIRED = "signal_expired"
SIGNAL_MISSING_LEVELS = "signal_missing_levels"
INVALID_DIRECTION = "invalid_direction"
EXISTING_ORDER_NOT_ACTIVE = "existing_order_not_active"


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def idempotency_key_for_signal(signal_id: int) -> str:
    """Stable idempotency key for the entry order of one signal."""
    if signal_id is None or int(signal_id) <= 0:
        raise ValueError("signal_id must be a positive integer")
    return f"signal-{int(signal_id)}-entry"


@dataclass(frozen=True)
class OrderIntentDecision:
    """Result of the risk-gated intent path.

    Structural guard: an approved intent must carry an approved RiskDecision
    and a passing FilterResult; the only exception is a duplicate retry that
    returns the already-persisted order (``duplicate=True``, ``order_id`` set).
    """

    approved: bool
    signal_id: int
    idempotency_key: str
    rejection_codes: tuple[str, ...] = ()
    primary_code: str | None = None
    quantity: float = 0.0
    notional: float = 0.0
    risk_amount: float = 0.0
    risk_pct_actual: float = 0.0
    rr: float | None = None
    entry_price: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    symbol: str | None = None
    side: str | None = None
    direction: str | None = None
    order_id: int | None = None
    duplicate: bool = False
    risk_decision: Any = None
    filter_result: Any = None

    def __post_init__(self) -> None:
        if self.duplicate:
            if self.order_id is None:
                raise ValueError("duplicate intent must reference an existing order_id")
            return
        if self.approved:
            if self.risk_decision is None or not getattr(self.risk_decision, "approved", False):
                raise ValueError("approved order intent requires an approved RiskDecision")
            if self.filter_result is None or not getattr(self.filter_result, "allowed", False):
                raise ValueError("approved order intent requires a passing FilterResult")
        else:
            if not self.rejection_codes and self.primary_code is None:
                raise ValueError("rejected order intent requires a rejection code")
            if (
                self.risk_decision is not None
                and getattr(self.risk_decision, "approved", False)
                and self.filter_result is not None
                and getattr(self.filter_result, "allowed", False)
            ):
                raise ValueError("rejected order intent cannot have both gates approved")


def _risk_payload(decision: RiskDecision) -> dict[str, Any]:
    return {
        "approved": decision.approved,
        "quantity": decision.quantity,
        "risk_amount": decision.risk_amount,
        "risk_pct_actual": decision.risk_pct_actual,
        "notional": decision.notional,
        "rr": decision.rr,
        "rejections": [
            {"code": r.code.value, "message": r.message} for r in decision.rejections
        ],
    }


def _filter_payload(result: FilterResult) -> dict[str, Any]:
    return {
        "allowed": result.allowed,
        "reasons": [r.value for r in result.reasons],
        "details": list(result.details),
    }


def _reject(
    *,
    signal: SignalRow,
    key: str,
    code: str,
    symbol: str | None = None,
    side: str | None = None,
    direction: str | None = None,
    entry_price: float | None = None,
    stop_loss: float | None = None,
    take_profit: float | None = None,
    risk_decision: RiskDecision | None = None,
    filter_result: FilterResult | None = None,
    extra_codes: tuple[str, ...] = (),
    detail: str | None = None,
) -> OrderIntentDecision:
    codes = (code,) + tuple(c for c in extra_codes if c != code)
    decision = OrderIntentDecision(
        approved=False,
        signal_id=int(signal.id),
        idempotency_key=key,
        rejection_codes=codes,
        primary_code=codes[0],
        symbol=symbol if symbol is not None else signal.symbol,
        side=side,
        direction=direction if direction is not None else signal.direction,
        entry_price=entry_price,
        stop_loss=stop_loss if stop_loss is not None else _float_or_none(signal.stop_loss),
        take_profit=take_profit if take_profit is not None else _float_or_none(signal.tp1),
        risk_decision=risk_decision,
        filter_result=filter_result,
    )
    return decision


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _write_audit(
    session: Session,
    *,
    signal: SignalRow,
    decision: OrderIntentDecision,
    ts: datetime,
    detail: str | None = None,
) -> None:
    payload: dict[str, Any] = {
        "signal_id": decision.signal_id,
        "idempotency_key": decision.idempotency_key,
        "symbol": decision.symbol,
        "side": decision.side,
        "direction": decision.direction,
        "entry_price": decision.entry_price,
        "stop_loss": decision.stop_loss,
        "take_profit": decision.take_profit,
        "approved": decision.approved,
        "quantity": decision.quantity,
        "notional": decision.notional,
        "rr": decision.rr,
        "rejection_codes": list(decision.rejection_codes),
        "order_id": decision.order_id,
        "risk": _risk_payload(decision.risk_decision) if decision.risk_decision is not None else None,
        "filters": _filter_payload(decision.filter_result) if decision.filter_result is not None else None,
    }
    if detail:
        payload["detail"] = detail
    session.add(
        AuditLog(
            ts=ts,
            category="decision",
            actor="risk_engine",
            action="order_intent_approved" if decision.approved else "order_intent_rejected",
            entity_type="signal",
            entity_id=str(signal.id),
            payload=payload,
            reason=",".join(decision.rejection_codes) if decision.rejection_codes else None,
        )
    )
    session.flush()


def _duplicate_decision(signal: SignalRow, key: str, order: Order) -> OrderIntentDecision:
    approved = order.status not in (OrderStatus.REJECTED.value, OrderStatus.CANCELLED.value)
    codes: tuple[str, ...] = () if approved else (EXISTING_ORDER_NOT_ACTIVE,)
    return OrderIntentDecision(
        approved=approved,
        signal_id=int(signal.id),
        idempotency_key=key,
        rejection_codes=codes,
        primary_code=codes[0] if codes else None,
        quantity=float(order.quantity),
        symbol=order.symbol,
        side=order.side,
        direction=OrderSide.BUY.value if order.side == OrderSide.BUY.value else Direction.SHORT.value,
        stop_loss=_float_or_none(order.stop_loss),
        take_profit=_float_or_none(order.take_profit),
        order_id=int(order.id),
        duplicate=True,
        risk_decision=None,
        filter_result=None,
    )


def create_order_intent(
    session: Session,
    signal: SignalRow,
    account_state: AccountState,
    *,
    risk_engine: RiskEngine | None = None,
    filter_context: FilterContext | None = None,
    now: datetime | None = None,
    venue: str = "paper",
    mode: str = "manual_approval",
    entry_price: float | None = None,
) -> OrderIntentDecision:
    """The only public entry from a triggered signal to an order intent.

    Runs hard filters + RiskEngine (all limits), records the decision in
    ``audit_log``, and creates one pending ``Order`` on approval. Retries for
    the same signal return the existing order instead of creating a second one.
    """
    if signal.id is None:
        raise ValueError("signal must be persisted before creating an order intent")
    key = idempotency_key_for_signal(int(signal.id))
    ts = _as_utc(now or account_state.now)
    filters_ctx = filter_context or FilterContext()

    existing = session.scalars(
        select(Order).where(Order.idempotency_key == key)
    ).first()
    if existing is not None:
        return _duplicate_decision(signal, key, existing)

    status = str(signal.status)
    if status == "expired":
        decision = _reject(
            signal=signal,
            key=key,
            code=SIGNAL_EXPIRED,
            detail="signal expired before an order intent was created",
        )
        _write_audit(session, signal=signal, decision=decision, ts=ts)
        return decision
    if status != "triggered":
        decision = _reject(
            signal=signal,
            key=key,
            code=SIGNAL_NOT_TRIGGERED,
            detail=f"signal status is {status!r}, not 'triggered'",
        )
        _write_audit(session, signal=signal, decision=decision, ts=ts)
        return decision

    try:
        direction = Direction(str(signal.direction).lower())
    except ValueError:
        decision = _reject(
            signal=signal,
            key=key,
            code=INVALID_DIRECTION,
            detail=f"unknown direction {signal.direction!r}",
        )
        _write_audit(session, signal=signal, decision=decision, ts=ts)
        return decision
    side = "buy" if direction is Direction.LONG else "sell"

    resolved_entry = entry_price
    if resolved_entry is None:
        resolved_entry = _float_or_none(signal.entry_price)
    if resolved_entry is None and signal.entry_zone_low is not None and signal.entry_zone_high is not None:
        resolved_entry = (float(signal.entry_zone_low) + float(signal.entry_zone_high)) / 2.0
    stop_loss = _float_or_none(signal.stop_loss)
    take_profit = _float_or_none(signal.tp1)
    if resolved_entry is None or stop_loss is None or take_profit is None:
        decision = _reject(
            signal=signal,
            key=key,
            code=SIGNAL_MISSING_LEVELS,
            symbol=signal.symbol,
            side=side,
            direction=direction.value,
            entry_price=resolved_entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
            detail="signal lacks entry, stop or first target price",
        )
        _write_audit(session, signal=signal, decision=decision, ts=ts)
        return decision

    # Hard filters (market/filters.py): news blackout, conflicting exposure,
    # correlated conflict, quote freshness, arbitrage/crossed quotes.
    exposures = list(filters_ctx.open_positions)
    for pos in account_state.open_positions:
        exposures.append(
            OpenExposure(
                symbol=pos.symbol,
                side=pos.direction.value if hasattr(pos.direction, "value") else str(pos.direction),
            )
        )
    filter_intent = FilterOrderIntent(
        symbol=signal.symbol,
        side=side,
        ts=ts,
        strategy_kind="directional",
    )
    filter_result = evaluate_hard_filters(
        filter_intent,
        events=filters_ctx.events,
        open_positions=tuple(exposures),
        correlations=filters_ctx.correlations,
        quotes=filters_ctx.quotes,
        config=filters_ctx.filter_config or FilterConfig(),
        fee_bps=filters_ctx.fee_bps,
    )

    # Risk gate (RiskEngine, all limits).
    try:
        request = OrderRequest(
            symbol=signal.symbol,
            direction=direction,
            entry_price=resolved_entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
        )
    except ValidationError as exc:
        decision = _reject(
            signal=signal,
            key=key,
            code=SIGNAL_MISSING_LEVELS,
            symbol=signal.symbol,
            side=side,
            direction=direction.value,
            entry_price=resolved_entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
            filter_result=filter_result,
            detail=str(exc),
        )
        _write_audit(session, signal=signal, decision=decision, ts=ts)
        return decision

    engine = risk_engine or RiskEngine()
    risk_decision = engine.evaluate(request, account_state)

    codes: list[str] = []
    if not filter_result.allowed:
        codes.extend(reason.value for reason in filter_result.reasons)
    if not risk_decision.approved:
        codes.extend(code.value for code in risk_decision.rejection_codes())

    if codes:
        decision = OrderIntentDecision(
            approved=False,
            signal_id=int(signal.id),
            idempotency_key=key,
            rejection_codes=tuple(codes),
            primary_code=codes[0],
            quantity=0.0,
            notional=0.0,
            entry_price=resolved_entry,
            stop_loss=stop_loss,
            take_profit=take_profit,
            symbol=signal.symbol,
            side=side,
            direction=direction.value,
            risk_decision=risk_decision,
            filter_result=filter_result,
        )
        _write_audit(session, signal=signal, decision=decision, ts=ts)
        return decision

    order = Order(
        signal_id=int(signal.id),
        idempotency_key=key,
        venue=venue,
        symbol=signal.symbol,
        side=side,
        order_type="market",
        mode=mode,
        quantity=risk_decision.quantity,
        limit_price=None,
        stop_loss=stop_loss,
        take_profit=take_profit,
        status=OrderStatus.PENDING.value,
        created_at=ts,
        updated_at=ts,
    )
    try:
        with session.begin_nested():
            session.add(order)
            session.flush()
    except IntegrityError:
        existing = session.scalars(
            select(Order).where(Order.idempotency_key == key)
        ).first()
        if existing is None:
            raise
        return _duplicate_decision(signal, key, existing)

    decision = OrderIntentDecision(
        approved=True,
        signal_id=int(signal.id),
        idempotency_key=key,
        quantity=risk_decision.quantity,
        notional=risk_decision.notional,
        risk_amount=risk_decision.risk_amount,
        risk_pct_actual=risk_decision.risk_pct_actual,
        rr=risk_decision.rr,
        entry_price=resolved_entry,
        stop_loss=stop_loss,
        take_profit=take_profit,
        symbol=signal.symbol,
        side=side,
        direction=direction.value,
        order_id=int(order.id),
        risk_decision=risk_decision,
        filter_result=filter_result,
    )
    _write_audit(session, signal=signal, decision=decision, ts=ts)
    return decision


__all__ = [
    "EXISTING_ORDER_NOT_ACTIVE",
    "INVALID_DIRECTION",
    "OrderIntentDecision",
    "SIGNAL_EXPIRED",
    "SIGNAL_MISSING_LEVELS",
    "SIGNAL_NOT_TRIGGERED",
    "create_order_intent",
    "idempotency_key_for_signal",
]
