"""API routers for system status, trading reads, controls and audit (Phase 5b).

Every route below ``/api`` requires the API token (``X-API-Token`` header or
``Authorization: Bearer <token>``); ``/health`` stays public for liveness.
Routes are thin: reads come straight from the database, control actions run
through :mod:`olamyad_agent.api.controls` so they audit consistently.
"""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..db.models import (
    AuditLog,
    EquitySnapshot,
    Fill,
    Order,
    Position,
    Signal as SignalRow,
)
from ..db.session import init_engine, make_session_factory
from . import controls
from .serializers import (
    audit_to_dict,
    equity_to_dict,
    fill_to_dict,
    order_to_dict,
    position_to_dict,
    signal_to_dict,
    strategy_performance,
)


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

def _app_settings(request: Request) -> Settings:
    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        settings = get_settings()
    return settings


def configured_api_token(app: Any) -> str:
    override = getattr(app.state, "api_token", None)
    if override is not None:
        return str(override)
    settings = getattr(app.state, "settings", None) or get_settings()
    return str(getattr(settings, "api_token", "") or "")


def _token_from_headers(x_api_token: str | None, authorization: str | None) -> str | None:
    if x_api_token:
        return x_api_token.strip()
    if authorization:
        parts = authorization.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    return None


def require_token(
    request: Request,
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
    authorization: str | None = Header(default=None),
) -> None:
    """401 unless the request carries the configured API token (fail closed if unset)."""
    expected = configured_api_token(request.app)
    provided = _token_from_headers(x_api_token, authorization)
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        raise HTTPException(
            status_code=401,
            detail="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def get_session(request: Request):
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        settings = _app_settings(request)
        engine = init_engine(settings)
        factory = make_session_factory(engine)
        request.app.state.session_factory = factory
    session: Session = factory()
    try:
        yield session
    finally:
        session.close()


def _publish(request: Request, kind: str, data: dict[str, Any]) -> None:
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        bus.publish("alert", {"kind": kind, **data})


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------

class ModeRequest(BaseModel):
    mode: str = Field(description="manual_approval | semi_auto | autonomous")
    explicit: bool = False
    reason: str = ""


class KillSwitchRequest(BaseModel):
    engaged: bool
    reason: str = ""


class StateRequest(BaseModel):
    action: str = Field(description="start | pause | stop | enable_signals")


class RejectRequest(BaseModel):
    reason: str = "rejected_by_user"


# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

protected = [Depends(require_token)]

system_router = APIRouter(prefix="/api", tags=["system"], dependencies=protected)
signals_router = APIRouter(prefix="/api", tags=["signals"], dependencies=protected)
trading_router = APIRouter(prefix="/api", tags=["trading"], dependencies=protected)
control_router = APIRouter(prefix="/api/control", tags=["control"], dependencies=protected)


@system_router.get("/status")
def system_status(request: Request, session: Session = Depends(get_session)) -> dict[str, Any]:
    payload = controls.status_payload(session, _app_settings(request))
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        payload["ws_subscribers"] = bus.subscriber_count
    return payload


@signals_router.get("/signals")
def list_signals(
    status: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    direction: str | None = Query(default=None),
    include_rationale: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(SignalRow)
    if status:
        stmt = stmt.where(SignalRow.status == status.strip().lower())
    if symbol:
        stmt = stmt.where(SignalRow.symbol == symbol)
    if direction:
        stmt = stmt.where(SignalRow.direction == direction.strip().lower())
    stmt = stmt.order_by(SignalRow.created_at.desc(), SignalRow.id.desc()).offset(offset).limit(limit)
    rows = session.scalars(stmt).all()
    return {
        "signals": [
            signal_to_dict(row, include_rationale=include_rationale) for row in rows
        ],
        "count": len(rows),
    }


@signals_router.get("/signals/{signal_id}")
def get_signal(signal_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    row = session.get(SignalRow, signal_id)
    if row is None:
        raise HTTPException(status_code=404, detail="signal not found")
    data = signal_to_dict(row, include_rationale=True)
    orders = session.scalars(
        select(Order).where(Order.signal_id == signal_id).order_by(Order.id.asc())
    ).all()
    data["orders"] = [order_to_dict(o) for o in orders]
    return data


@trading_router.get("/positions")
def list_positions(
    status: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(Position)
    if status:
        stmt = stmt.where(Position.status == status.strip().lower())
    if symbol:
        stmt = stmt.where(Position.symbol == symbol)
    stmt = stmt.order_by(Position.opened_at.desc(), Position.id.desc()).limit(limit)
    rows = session.scalars(stmt).all()
    return {"positions": [position_to_dict(row) for row in rows], "count": len(rows)}


@trading_router.get("/orders")
def list_orders(
    status: str | None = Query(default=None),
    symbol: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(Order)
    if status:
        stmt = stmt.where(Order.status == status.strip().lower())
    if symbol:
        stmt = stmt.where(Order.symbol == symbol)
    stmt = stmt.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit)
    rows = session.scalars(stmt).all()
    return {"orders": [order_to_dict(row) for row in rows], "count": len(rows)}


@trading_router.get("/orders/history")
def order_history(
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    orders = session.scalars(
        select(Order).order_by(Order.created_at.desc(), Order.id.desc()).limit(limit)
    ).all()
    order_ids = [int(o.id) for o in orders if o.id is not None]
    fills_by_order: dict[int, list[dict[str, Any]]] = {}
    if order_ids:
        fills = session.scalars(
            select(Fill).where(Fill.order_id.in_(order_ids)).order_by(Fill.filled_at.asc(), Fill.id.asc())
        ).all()
        for fill in fills:
            fills_by_order.setdefault(int(fill.order_id), []).append(fill_to_dict(fill))
    payload = []
    for order in orders:
        item = order_to_dict(order)
        item["fills"] = fills_by_order.get(int(order.id), [])
        payload.append(item)
    return {"orders": payload, "count": len(payload)}


@trading_router.get("/equity-curve")
def equity_curve(
    limit: int = Query(default=200, ge=1, le=5000),
    source: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(EquitySnapshot)
    if source:
        stmt = stmt.where(EquitySnapshot.source == source)
    stmt = stmt.order_by(EquitySnapshot.ts.desc(), EquitySnapshot.id.desc()).limit(limit)
    rows = list(session.scalars(stmt).all())
    rows.reverse()
    return {"points": [equity_to_dict(row) for row in rows], "count": len(rows)}


@trading_router.get("/strategies/performance")
def strategies_performance(session: Session = Depends(get_session)) -> dict[str, Any]:
    items = strategy_performance(session)
    return {"strategies": items, "count": len(items)}


@trading_router.get("/audit")
def audit_tail(
    limit: int = Query(default=100, ge=1, le=1000),
    category: str | None = Query(default=None),
    action: str | None = Query(default=None),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    stmt = select(AuditLog)
    if category:
        stmt = stmt.where(AuditLog.category == category.strip())
    if action:
        stmt = stmt.where(AuditLog.action == action.strip())
    stmt = stmt.order_by(AuditLog.ts.desc(), AuditLog.id.desc()).limit(limit)
    rows = session.scalars(stmt).all()
    return {"entries": [audit_to_dict(row) for row in rows], "count": len(rows)}


@control_router.post("/mode")
def control_mode(
    body: ModeRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        result = controls.set_mode(session, body.mode, explicit=body.explicit, reason=body.reason)
    except controls.ControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    session.commit()
    _publish(request, "mode_changed", {"execution_mode": result["execution_mode"], "explicit": body.explicit})
    return {**result, "status": controls.status_payload(session, _app_settings(request))}


@control_router.post("/kill-switch")
def control_kill_switch(
    body: KillSwitchRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    result = controls.set_kill_switch(session, engaged=body.engaged, reason=body.reason)
    session.commit()
    _publish(request, "kill_switch", {"engaged": result["engaged"], "reason": result["reason"]})
    return {**result, "status": controls.status_payload(session, _app_settings(request))}


@control_router.post("/state")
def control_state(
    body: StateRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    try:
        result = controls.set_run_state(session, body.action)
    except controls.ControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    session.commit()
    _publish(request, "run_state", {"action": result["action"], "active_mode": result["active_mode"]})
    return {**result, "status": controls.status_payload(session, _app_settings(request))}


@control_router.post("/orders/{order_id}/approve")
def control_approve_order(
    order_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    oms = getattr(request.app.state, "oms", None)
    if oms is None:
        factory = getattr(request.app.state, "oms_factory", None)
        if factory is not None:
            oms = factory(session)
    try:
        result = controls.approve_order(session, order_id, oms=oms)
    except controls.ControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    session.commit()
    _publish(request, "order_approved", {"order_id": order_id, "order_status": result.get("order_status")})
    return result


@control_router.post("/orders/{order_id}/reject")
def control_reject_order(
    order_id: int,
    request: Request,
    body: RejectRequest | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    reason = body.reason if body is not None else "rejected_by_user"
    try:
        result = controls.reject_order(session, order_id, reason=reason)
    except controls.ControlError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    session.commit()
    _publish(request, "order_rejected", {"order_id": order_id, "reason": reason})
    return result


__all__ = [
    "configured_api_token",
    "control_router",
    "get_session",
    "require_token",
    "signals_router",
    "system_router",
    "trading_router",
]
