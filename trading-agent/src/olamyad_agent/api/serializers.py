"""JSON serializers for API responses (Phase 5b)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import (
    AuditLog,
    EquitySnapshot,
    Fill,
    Order,
    Position,
    PositionStatus,
    Signal as SignalRow,
    Strategy as StrategyRow,
)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    value = _as_utc(dt)
    return value.isoformat() if value is not None else None


def num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def signal_to_dict(signal: SignalRow, *, include_rationale: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": int(signal.id) if signal.id is not None else None,
        "strategy_id": int(signal.strategy_id) if signal.strategy_id is not None else None,
        "strategy_version": int(signal.strategy_version) if signal.strategy_version is not None else None,
        "symbol": signal.symbol,
        "timeframe": signal.timeframe,
        "direction": signal.direction,
        "status": signal.status,
        "entry_zone_low": num(signal.entry_zone_low),
        "entry_zone_high": num(signal.entry_zone_high),
        "entry_price": num(signal.entry_price),
        "stop_loss": num(signal.stop_loss),
        "tp1": num(signal.tp1),
        "tp2": num(signal.tp2),
        "tp3": num(signal.tp3),
        "rr": num(signal.rr),
        "confidence": num(signal.confidence),
        "confidence_sample_size": int_or_none(signal.confidence_sample_size),
        "invalidation": num(signal.invalidation),
        "expires_at": iso(signal.expires_at),
        "created_at": iso(signal.created_at),
        "updated_at": iso(signal.updated_at),
    }
    if include_rationale:
        data["rationale"] = signal.rationale if isinstance(signal.rationale, dict) else {}
    return data


def order_to_dict(order: Order) -> dict[str, Any]:
    return {
        "id": int(order.id) if order.id is not None else None,
        "signal_id": int_or_none(order.signal_id),
        "idempotency_key": order.idempotency_key,
        "venue": order.venue,
        "symbol": order.symbol,
        "side": order.side,
        "order_type": order.order_type,
        "mode": order.mode,
        "quantity": num(order.quantity),
        "limit_price": num(order.limit_price),
        "stop_loss": num(order.stop_loss),
        "take_profit": num(order.take_profit),
        "status": order.status,
        "broker_order_id": order.broker_order_id,
        "submitted_at": iso(order.submitted_at),
        "filled_at": iso(order.filled_at),
        "created_at": iso(order.created_at),
        "updated_at": iso(order.updated_at),
    }


def fill_to_dict(fill: Fill) -> dict[str, Any]:
    return {
        "id": int(fill.id) if fill.id is not None else None,
        "order_id": int_or_none(fill.order_id),
        "venue_fill_id": fill.venue_fill_id,
        "quantity": num(fill.quantity),
        "price": num(fill.price),
        "fee": num(fill.fee),
        "fee_currency": fill.fee_currency,
        "filled_at": iso(fill.filled_at),
    }


def position_to_dict(position: Position) -> dict[str, Any]:
    return {
        "id": int(position.id) if position.id is not None else None,
        "venue": position.venue,
        "symbol": position.symbol,
        "direction": position.direction,
        "quantity": num(position.quantity),
        "entry_price": num(position.entry_price),
        "stop_loss": num(position.stop_loss),
        "tp1": num(position.tp1),
        "tp2": num(position.tp2),
        "tp3": num(position.tp3),
        "status": position.status,
        "signal_id": int_or_none(position.signal_id),
        "opened_at": iso(position.opened_at),
        "closed_at": iso(position.closed_at),
        "exit_price": num(position.exit_price),
        "realized_pnl": num(position.realized_pnl),
    }


def equity_to_dict(snapshot: EquitySnapshot) -> dict[str, Any]:
    return {
        "id": int(snapshot.id) if snapshot.id is not None else None,
        "ts": iso(snapshot.ts),
        "equity": num(snapshot.equity),
        "balance": num(snapshot.balance),
        "unrealized_pnl": num(snapshot.unrealized_pnl),
        "realized_pnl_day": num(snapshot.realized_pnl_day),
        "source": snapshot.source,
    }


def audit_to_dict(row: AuditLog) -> dict[str, Any]:
    return {
        "id": int(row.id) if row.id is not None else None,
        "ts": iso(row.ts),
        "category": row.category,
        "actor": row.actor,
        "action": row.action,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "payload": row.payload if isinstance(row.payload, dict) else {},
        "reason": row.reason,
    }


def strategy_performance(session: Session) -> list[dict[str, Any]]:
    """Per-strategy signal/trade aggregates computed from recorded rows only."""
    strategies = session.scalars(select(StrategyRow).order_by(StrategyRow.id.asc())).all()
    results: list[dict[str, Any]] = []
    for strategy in strategies:
        signals = session.scalars(
            select(SignalRow).where(SignalRow.strategy_id == strategy.id)
        ).all()
        signal_ids = [int(s.id) for s in signals if s.id is not None]
        closed: list[Position] = []
        open_count = 0
        if signal_ids:
            positions = session.scalars(
                select(Position).where(Position.signal_id.in_(signal_ids))
            ).all()
            for pos in positions:
                if pos.status == PositionStatus.CLOSED.value:
                    closed.append(pos)
                else:
                    open_count += 1
        wins = sum(1 for p in closed if (p.realized_pnl or 0) > 0)
        losses = sum(1 for p in closed if (p.realized_pnl or 0) < 0)
        total_pnl = sum(float(p.realized_pnl or 0.0) for p in closed)
        gross_profit = sum(float(p.realized_pnl or 0.0) for p in closed if (p.realized_pnl or 0) > 0)
        gross_loss = -sum(float(p.realized_pnl or 0.0) for p in closed if (p.realized_pnl or 0) < 0)
        decided = wins + losses
        results.append(
            {
                "strategy_id": int(strategy.id),
                "name": strategy.name,
                "version": int(strategy.version),
                "timeframe": strategy.timeframe,
                "symbols": list(strategy.symbols or []),
                "is_active": bool(strategy.is_active),
                "signals_total": len(signals),
                "signals_open": sum(1 for s in signals if s.status in ("new", "active")),
                "signals_triggered": sum(1 for s in signals if s.status == "triggered"),
                "signals_executed": sum(1 for s in signals if s.status == "executed"),
                "positions_open": open_count,
                "trades_closed": len(closed),
                "wins": wins,
                "losses": losses,
                "win_rate": (wins / decided) if decided else None,
                "total_realized_pnl": total_pnl,
                "average_pnl": (total_pnl / len(closed)) if closed else None,
                "profit_factor": (
                    (gross_profit / gross_loss)
                    if gross_loss > 0
                    else (None if gross_profit == 0 else None)
                ),
                "gross_profit": gross_profit,
                "gross_loss": gross_loss,
            }
        )
    return results


__all__ = [
    "audit_to_dict",
    "equity_to_dict",
    "fill_to_dict",
    "int_or_none",
    "iso",
    "num",
    "order_to_dict",
    "position_to_dict",
    "signal_to_dict",
    "strategy_performance",
]
