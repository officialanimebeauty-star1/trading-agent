"""System state reads and control actions behind the API (Phase 5b).

Every control action is explicit, writes an ``audit_log`` entry (through the
same helpers the worker uses, or directly here for order approval/rejection),
and is idempotent where re-sending the same request changes nothing.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import __version__
from ..config import Settings
from ..db.models import (
    AuditLog,
    Order,
    OrderStatus,
    Signal as SignalRow,
    SystemState,
)
from ..execution.modes import (
    ExecutionMode,
    ModeError,
    ExplicitModeRequired,
    get_execution_mode,
    set_execution_mode,
)
from ..risk.kill_switch import (
    disengage_kill_switch,
    engage_kill_switch,
    is_kill_switch_engaged,
    set_active_mode,
)
from ..signals.lifecycle import can_transition, transition_signal

RUN_STATE_TO_ACTIVE_MODE: dict[str, str] = {
    "start": "signal",
    "pause": "paused",
    "stop": "stopped",
    "enable_signals": "signal",
}
ACTIVE_MODE_LABELS: dict[str, str] = {
    "signal": "running",
    "paused": "paused",
    "stopped": "stopped",
    "analysis_only": "analysis_only",
    "autonomous": "autonomous",
}


class ControlError(Exception):
    """A control request that cannot be applied, with its HTTP status."""

    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _get_or_create_state(session: Session) -> SystemState:
    state = session.get(SystemState, 1)
    if state is None:
        state = SystemState(
            id=1,
            kill_switch_engaged=False,
            active_mode="signal",
            execution_mode=ExecutionMode.MANUAL_APPROVAL.value,
        )
        session.add(state)
        session.flush()
    return state


def status_payload(session: Session, settings: Settings | None = None) -> dict[str, Any]:
    """Current system status: modes, kill switch, run state."""
    state = _get_or_create_state(session)
    execution_mode = get_execution_mode(session).value
    active_mode = str(state.active_mode or "signal")
    engaged = is_kill_switch_engaged(session)
    return {
        "status": "ok",
        "version": __version__,
        "env": settings.app_env if settings is not None else None,
        "mode": settings.mode.value if settings is not None else active_mode,
        "active_mode": active_mode,
        "run_state": ACTIVE_MODE_LABELS.get(active_mode, active_mode),
        "execution_mode": execution_mode,
        "kill_switch": {
            "engaged": engaged,
            "reason": state.kill_switch_reason,
            "engaged_at": state.kill_switch_engaged_at.isoformat()
            if state.kill_switch_engaged_at is not None
            else None,
        },
        "server_time": datetime.now(timezone.utc).isoformat(),
    }


def set_mode(session: Session, mode: str, *, explicit: bool, actor: str = "user", reason: str = "") -> dict[str, Any]:
    """Set the execution mode (manual_approval | semi_auto | autonomous)."""
    try:
        state = set_execution_mode(session, mode, actor=actor, explicit=explicit, reason=reason)
    except ExplicitModeRequired as exc:
        raise ControlError(str(exc), status_code=400) from exc
    except ModeError as exc:
        raise ControlError(str(exc), status_code=400) from exc
    return {"execution_mode": state.execution_mode, "mode": state.execution_mode}


def set_kill_switch(
    session: Session, *, engaged: bool, reason: str = "", actor: str = "user"
) -> dict[str, Any]:
    """Engage or release the persistent kill switch."""
    current = is_kill_switch_engaged(session)
    if engaged and not current:
        engage_kill_switch(session, reason or "manual kill switch", actor=actor)
    elif not engaged and current:
        disengage_kill_switch(session, actor=actor, reason=reason or "released by user")
    state = _get_or_create_state(session)
    return {
        "engaged": bool(state.kill_switch_engaged),
        "reason": state.kill_switch_reason,
        "engaged_at": state.kill_switch_engaged_at.isoformat()
        if state.kill_switch_engaged_at is not None
        else None,
        "changed": engaged != current,
    }


def set_run_state(session: Session, action: str, *, actor: str = "user") -> dict[str, Any]:
    """START / PAUSE / STOP / ENABLE SIGNALS mapped to ``system_state.active_mode``."""
    key = str(action or "").strip().lower()
    if key not in RUN_STATE_TO_ACTIVE_MODE:
        raise ControlError(
            f"unknown run-state action {action!r}; expected one of {sorted(RUN_STATE_TO_ACTIVE_MODE)}",
            status_code=400,
        )
    target = RUN_STATE_TO_ACTIVE_MODE[key]
    state = _get_or_create_state(session)
    changed = False
    if str(state.active_mode) != target:
        set_active_mode(session, target, actor=actor)
        changed = True
    return {
        "action": key,
        "active_mode": target,
        "run_state": ACTIVE_MODE_LABELS.get(target, target),
        "changed": changed,
    }


def _has_approval(session: Session, order_id: int) -> bool:
    row = session.scalars(
        select(AuditLog).where(
            AuditLog.action == "order_approved",
            AuditLog.entity_type == "order",
            AuditLog.entity_id == str(order_id),
        )
    ).first()
    return row is not None


def _execution_to_dict(result: Any) -> dict[str, Any]:
    return {
        "status": result.status,
        "order_id": result.order_id,
        "broker_order_id": result.broker_order_id,
        "position_id": result.position_id,
        "fill_ids": list(result.fill_ids or ()),
        "reason": result.reason,
        "order_status": result.order_status,
    }


def approve_order(
    session: Session,
    order_id: int,
    *,
    actor: str = "user",
    now: datetime | None = None,
    oms: Any | None = None,
) -> dict[str, Any]:
    """Approve a pending manual-approval order intent (idempotent)."""
    order = session.get(Order, int(order_id))
    if order is None:
        raise ControlError(f"unknown order {order_id}", status_code=404)
    ts = _as_utc(now)
    result: dict[str, Any] = {
        "order_id": int(order.id),
        "order_status": order.status,
        "approved": True,
        "changed": False,
        "execution": None,
    }
    if order.status in (OrderStatus.REJECTED.value, OrderStatus.CANCELLED.value):
        raise ControlError(f"order {order_id} is already {order.status}", status_code=409)
    if order.status in (
        OrderStatus.SUBMITTED.value,
        OrderStatus.PARTIALLY_FILLED.value,
        OrderStatus.FILLED.value,
    ):
        result["approved"] = True
        if oms is not None and hasattr(oms, "approve"):
            result["execution"] = _execution_to_dict(oms.approve(int(order.id), now=ts))
            result["order_status"] = order.status
        return result
    if is_kill_switch_engaged(session):
        raise ControlError("kill switch engaged; approval blocked", status_code=409)
    if not _has_approval(session, int(order.id)):
        session.add(
            AuditLog(
                ts=ts,
                category="decision",
                actor=actor,
                action="order_approved",
                entity_type="order",
                entity_id=str(order.id),
                payload={
                    "order_id": int(order.id),
                    "signal_id": order.signal_id,
                    "symbol": order.symbol,
                    "side": order.side,
                    "quantity": float(order.quantity) if order.quantity is not None else None,
                },
            )
        )
        session.flush()
        result["changed"] = True
    if oms is not None and hasattr(oms, "approve"):
        exec_result = oms.approve(int(order.id), now=ts)
        result["execution"] = _execution_to_dict(exec_result)
        result["order_status"] = order.status
    return result


def reject_order(
    session: Session,
    order_id: int,
    *,
    actor: str = "user",
    reason: str = "rejected_by_user",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reject a pending order intent and reject its triggered signal."""
    order = session.get(Order, int(order_id))
    if order is None:
        raise ControlError(f"unknown order {order_id}", status_code=404)
    ts = _as_utc(now)
    if order.status in (OrderStatus.REJECTED.value, OrderStatus.CANCELLED.value):
        return {
            "order_id": int(order.id),
            "order_status": order.status,
            "rejected": True,
            "changed": False,
        }
    if order.status != OrderStatus.PENDING.value:
        raise ControlError(
            f"order {order_id} cannot be rejected from status {order.status}", status_code=409
        )
    order.status = OrderStatus.REJECTED.value
    order.updated_at = ts
    session.add(order)
    session.add(
        AuditLog(
            ts=ts,
            category="decision",
            actor=actor,
            action="order_rejected",
            entity_type="order",
            entity_id=str(order.id),
            payload={
                "order_id": int(order.id),
                "signal_id": order.signal_id,
                "symbol": order.symbol,
                "side": order.side,
                "reason": reason,
            },
            reason=reason,
        )
    )
    signal_row = session.get(SignalRow, order.signal_id) if order.signal_id else None
    if signal_row is not None and can_transition(signal_row.status, "rejected"):
        transition_signal(
            session,
            signal_row,
            "rejected",
            ts=ts,
            reason=reason,
            actor=actor,
            extra={"order_id": int(order.id)},
        )
    session.flush()
    return {
        "order_id": int(order.id),
        "order_status": order.status,
        "rejected": True,
        "changed": True,
    }


__all__ = [
    "ACTIVE_MODE_LABELS",
    "ControlError",
    "RUN_STATE_TO_ACTIVE_MODE",
    "approve_order",
    "reject_order",
    "set_kill_switch",
    "set_mode",
    "set_run_state",
    "status_payload",
]
