"""Persistent kill switch stored in system_state (id=1). Survives restarts."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from ..db.models import AuditLog, SystemState


def _get_or_create_state(session: Session) -> SystemState:
    state = session.get(SystemState, 1)
    if state is None:
        state = SystemState(id=1, kill_switch_engaged=False, active_mode="signal")
        session.add(state)
        session.flush()
    return state


def is_kill_switch_engaged(session: Session) -> bool:
    state = session.get(SystemState, 1)
    return bool(state and state.kill_switch_engaged)


def engage_kill_switch(session: Session, reason: str, actor: str = "system") -> SystemState:
    """Engage the hard stop. Every new entry checks this flag before anything else."""
    state = _get_or_create_state(session)
    now = datetime.now(timezone.utc)
    state.kill_switch_engaged = True
    state.kill_switch_reason = reason
    state.kill_switch_engaged_at = now
    state.updated_at = now
    session.add(
        AuditLog(
            ts=now,
            category="kill_switch",
            actor=actor,
            action="engage",
            entity_type="system_state",
            entity_id="1",
            payload={"reason": reason},
            reason=reason,
        )
    )
    session.flush()
    return state


def disengage_kill_switch(session: Session, actor: str = "user", reason: str = "") -> SystemState:
    state = _get_or_create_state(session)
    now = datetime.now(timezone.utc)
    state.kill_switch_engaged = False
    state.kill_switch_reason = None
    state.kill_switch_engaged_at = None
    state.updated_at = now
    session.add(
        AuditLog(
            ts=now,
            category="kill_switch",
            actor=actor,
            action="disengage",
            entity_type="system_state",
            entity_id="1",
            payload={"reason": reason},
            reason=reason or None,
        )
    )
    session.flush()
    return state


def set_active_mode(session: Session, mode: str, actor: str = "user") -> SystemState:
    state = _get_or_create_state(session)
    previous = state.active_mode
    state.active_mode = mode
    state.updated_at = datetime.now(timezone.utc)
    session.add(
        AuditLog(
            ts=datetime.now(timezone.utc),
            category="config",
            actor=actor,
            action="set_mode",
            entity_type="system_state",
            entity_id="1",
            payload={"from": previous, "to": mode},
        )
    )
    session.flush()
    return state
