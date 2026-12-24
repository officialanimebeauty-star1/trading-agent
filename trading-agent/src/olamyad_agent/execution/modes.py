"""Operating modes for the execution layer (Phase 5a).

Three modes exist, stored on the singleton ``system_state`` row so they survive
restarts:

- ``manual_approval`` (default): an approved order intent waits until an
  explicit :meth:`OMS.approve` call before anything is sent to the broker.
- ``semi_auto``: entries are sent automatically, but a manual override window
  lets the owner cancel/close the new order right after submission.
- ``autonomous``: entries are sent automatically with no override window. It
  requires an explicit flip (``explicit=True``) so no config default or retry
  can silently put the system into autonomous mode.

Every mode change is written to ``audit_log``. The kill switch (see
``risk/kill_switch.py``) is checked by the OMS before every new entry and
approval, so engaging it halts all execution.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from sqlalchemy.orm import Session

from ..db.models import AuditLog, SystemState
from ..risk.kill_switch import is_kill_switch_engaged

DEFAULT_EXECUTION_MODE_VALUE = "manual_approval"


class ExecutionMode(str, Enum):
    MANUAL_APPROVAL = "manual_approval"
    SEMI_AUTO = "semi_auto"
    AUTONOMOUS = "autonomous"


class ModeError(ValueError):
    """Raised for an unknown mode or an autonomous switch without explicit flip."""


class ExplicitModeRequired(ModeError):
    """Autonomous mode was requested without ``explicit=True``."""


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


def parse_execution_mode(value: ExecutionMode | str) -> ExecutionMode:
    if isinstance(value, ExecutionMode):
        return value
    try:
        return ExecutionMode(str(value).strip().lower())
    except ValueError as exc:
        raise ModeError(f"unknown execution mode {value!r}") from exc


def get_execution_mode(session: Session) -> ExecutionMode:
    """Current execution mode; defaults to MANUAL_APPROVAL when unset."""
    state = _get_or_create_state(session)
    raw = state.execution_mode or DEFAULT_EXECUTION_MODE_VALUE
    try:
        return ExecutionMode(str(raw).strip().lower())
    except ValueError:
        return ExecutionMode.MANUAL_APPROVAL


def set_execution_mode(
    session: Session,
    mode: ExecutionMode | str,
    *,
    actor: str = "user",
    explicit: bool = False,
    reason: str = "",
    now: datetime | None = None,
) -> SystemState:
    """Switch the execution mode and audit the change.

    Switching to AUTONOMOUS requires ``explicit=True``; this is the
    "explicit flip" the architecture calls for.
    """
    target = parse_execution_mode(mode)
    if target is ExecutionMode.AUTONOMOUS and not explicit:
        raise ExplicitModeRequired(
            "switching to autonomous mode requires explicit=True (explicit flip)"
        )
    state = _get_or_create_state(session)
    try:
        previous = ExecutionMode(str(state.execution_mode).strip().lower())
    except ValueError:
        previous = ExecutionMode.MANUAL_APPROVAL
    if previous is target:
        return state
    ts = _as_utc(now)
    state.execution_mode = target.value
    state.updated_at = ts
    session.add(
        AuditLog(
            ts=ts,
            category="config",
            actor=actor,
            action="set_execution_mode",
            entity_type="system_state",
            entity_id="1",
            payload={
                "from": previous.value,
                "to": target.value,
                "explicit": bool(explicit),
            },
            reason=reason or None,
        )
    )
    session.flush()
    return state


def kill_switch_engaged(session: Session) -> bool:
    """True when the persistent kill switch is engaged."""
    return is_kill_switch_engaged(session)


__all__ = [
    "DEFAULT_EXECUTION_MODE_VALUE",
    "ExecutionMode",
    "ExplicitModeRequired",
    "ModeError",
    "get_execution_mode",
    "kill_switch_engaged",
    "parse_execution_mode",
    "set_execution_mode",
]
