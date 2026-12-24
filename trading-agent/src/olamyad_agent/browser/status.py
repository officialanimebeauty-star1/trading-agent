"""Browser connection state machine, watchdog heartbeats and alert objects.

Implements the connection half of ARCHITECTURE.md B1/B4:

* the worker writes a heartbeat every loop; the watchdog treats a missing
  heartbeat or a failed driver health check as a dead browser;
* a dead / unresponsive browser moves the connection to ``HALTED``: new
  entries are halted immediately and a :class:`BrowserAlert` is produced that
  flags the open positions to the user (the platform, not the agent, holds
  those positions; nothing here closes them);
* the alert is emitted once per transition, not on every failed tick;
* reconnecting (a successful heartbeat / health check) moves back to
  ``CONNECTED`` and re-enables entries.

The alert object is shared by the rest of the browser layer (login timeout ->
``needs_reauth``; selector drift -> ``selector_health_failed``; failed
read-back -> ``execution_verification_failed``). The API/Telegram layer turns
``BrowserAlert`` into a user-facing message.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Protocol, Sequence, runtime_checkable


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


class AlertKind(str, Enum):
    NEEDS_REAUTH = "needs_reauth"
    BROWSER_DISCONNECTED = "browser_disconnected"
    BROWSER_UNRESPONSIVE = "browser_unresponsive"
    SELECTOR_HEALTH_FAILED = "selector_health_failed"
    EXECUTION_VERIFICATION_FAILED = "execution_verification_failed"
    SESSION_TAMPERED = "session_tampered"
    ENTRY_BLOCKED = "entry_blocked"
    FLOW_REJECTED = "flow_rejected"


@dataclass(frozen=True)
class BrowserAlert:
    """One alert for a human (dashboard / Telegram) about the browser worker."""

    kind: AlertKind
    message: str
    severity: str = "warning"  # info | warning | critical
    payload: dict[str, Any] = field(default_factory=dict)
    ts: datetime = field(default_factory=_utcnow)

    def __post_init__(self) -> None:
        if not isinstance(self.kind, AlertKind):
            object.__setattr__(self, "kind", AlertKind(str(self.kind)))

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "message": self.message,
            "severity": self.severity,
            "payload": dict(self.payload),
            "ts": self.ts.isoformat(),
        }


@runtime_checkable
class AlertSink(Protocol):
    def emit(self, alert: BrowserAlert) -> None:  # pragma: no cover - protocol
        ...


class CollectingAlertSink:
    """In-memory sink for tests and for assembling a digest at the API layer."""

    def __init__(self) -> None:
        self.alerts: list[BrowserAlert] = []

    def emit(self, alert: BrowserAlert) -> None:
        self.alerts.append(alert)

    def of_kind(self, kind: AlertKind | str) -> list[BrowserAlert]:
        target = kind if isinstance(kind, AlertKind) else AlertKind(str(kind))
        return [a for a in self.alerts if a.kind is target]

    def clear(self) -> None:
        self.alerts.clear()

    def __len__(self) -> int:
        return len(self.alerts)


def emit_alert(sink: AlertSink | None, alert: BrowserAlert) -> BrowserAlert:
    if sink is not None:
        sink.emit(alert)
    return alert


# ---------------------------------------------------------------------------
# Connection state machine
# ---------------------------------------------------------------------------


class ConnectionState(str, Enum):
    DISCONNECTED = "disconnected"  # never connected yet, or closed cleanly
    CONNECTED = "connected"  # browser alive and heartbeat fresh; entries allowed
    HALTED = "halted"  # lost after being connected: entries halted, positions flagged

    @property
    def entries_allowed(self) -> bool:
        return self is ConnectionState.CONNECTED


class EntriesHaltedError(Exception):
    """Raised by guards when the connection is not in CONNECTED."""

    def __init__(self, state: ConnectionState, reason: str = "") -> None:
        self.state = state
        self.reason = reason
        detail = f" ({reason})" if reason else ""
        super().__init__(f"browser connection is {state.value}{detail}: new entries are halted")


@dataclass(frozen=True)
class ConnectionTransition:
    from_state: ConnectionState
    to_state: ConnectionState
    reason: str
    at: float
    alert: BrowserAlert | None = None


class ConnectionWatchdog:
    """Heartbeat watchdog + connection state machine for one browser worker.

    States: ``DISCONNECTED -> CONNECTED`` on the first live heartbeat/health
    check; ``CONNECTED -> HALTED`` when the browser is reported dead or the
    heartbeat goes stale; ``HALTED -> CONNECTED`` once the browser answers
    again. Every transition into ``HALTED`` produces exactly one
    :class:`BrowserAlert` (critical, ``new_entries_halted=True`` and the open
    positions listed) unless an alert was already emitted for that outage.

    ``clock`` is a monotonic clock callable (seconds); pass a shared fake
    clock in tests.
    """

    def __init__(
        self,
        *,
        heartbeat_interval_s: float = 5.0,
        missed_heartbeats: int = 3,
        clock: Callable[[], float] = time.monotonic,
        alert_sink: AlertSink | None = None,
        on_transition: Callable[[ConnectionTransition], None] | None = None,
    ) -> None:
        if heartbeat_interval_s <= 0:
            raise ValueError("heartbeat_interval_s must be positive")
        if missed_heartbeats < 1:
            raise ValueError("missed_heartbeats must be >= 1")
        self.heartbeat_interval_s = float(heartbeat_interval_s)
        self.missed_heartbeats = int(missed_heartbeats)
        self.heartbeat_timeout_s = self.heartbeat_interval_s * self.missed_heartbeats
        self._clock = clock
        self.alert_sink = alert_sink
        self.on_transition = on_transition

        self.state = ConnectionState.DISCONNECTED
        self.last_heartbeat_at: float | None = None
        self.halt_reason: str | None = None
        self.open_positions: tuple[str, ...] = ()
        self.transitions: list[ConnectionTransition] = []

    # -- queries -----------------------------------------------------------

    @property
    def entries_allowed(self) -> bool:
        return self.state.entries_allowed

    def heartbeat_age_s(self, now: float | None = None) -> float | None:
        if self.last_heartbeat_at is None:
            return None
        return max(0.0, (self._clock() if now is None else now) - self.last_heartbeat_at)

    def require_entries_allowed(self) -> None:
        """Guard hook for the action runner: raises when entries are halted."""
        if not self.entries_allowed:
            reason = self.halt_reason or self.state.value
            raise EntriesHaltedError(self.state, reason)

    # -- transitions -------------------------------------------------------

    def _transition(
        self,
        to_state: ConnectionState,
        reason: str,
        *,
        at: float | None = None,
        alert: BrowserAlert | None = None,
    ) -> ConnectionTransition | None:
        if to_state is self.state:
            return None
        transition = ConnectionTransition(
            from_state=self.state,
            to_state=to_state,
            reason=reason,
            at=self._clock() if at is None else at,
            alert=alert,
        )
        self.state = to_state
        self.transitions.append(transition)
        if alert is not None:
            emit_alert(self.alert_sink, alert)
        if self.on_transition is not None:
            self.on_transition(transition)
        return transition

    def _halt_alert(
        self,
        kind: AlertKind,
        reason: str,
        *,
        now: float,
        open_positions: Sequence[str],
    ) -> BrowserAlert:
        positions = list(open_positions)
        self.open_positions = tuple(positions)
        self.halt_reason = reason
        if positions:
            pos_text = (
                f"Open positions remain on the platform and are flagged for review: "
                f"{', '.join(str(p) for p in positions)}."
            )
        else:
            pos_text = "No open positions are tracked by the worker."
        return BrowserAlert(
            kind=kind,
            severity="critical",
            message=(
                f"Browser connection lost ({reason}). New entries are halted. {pos_text}"
            ),
            payload={
                "state": ConnectionState.HALTED.value,
                "reason": reason,
                "new_entries_halted": True,
                "open_positions": positions,
                "positions_held_by": "platform",
                "at": now,
            },
        )

    # -- events ------------------------------------------------------------

    def connect(self, *, at: float | None = None) -> ConnectionTransition | None:
        """Mark the browser as connected/recovered (e.g. after launch + health check)."""
        now = self._clock() if at is None else at
        self.last_heartbeat_at = now
        self.halt_reason = None
        return self._transition(ConnectionState.CONNECTED, "browser connected", at=now)

    def record_heartbeat(
        self,
        *,
        at: float | None = None,
        open_positions: Sequence[str] | None = None,
    ) -> ConnectionTransition | None:
        """Record a live heartbeat. Also returns the worker to CONNECTED from HALTED."""
        now = self._clock() if at is None else at
        if open_positions is not None:
            self.open_positions = tuple(open_positions)
        self.last_heartbeat_at = now
        self.halt_reason = None
        return self._transition(ConnectionState.CONNECTED, "heartbeat received", at=now)

    def evaluate(
        self,
        *,
        alive: bool,
        now: float | None = None,
        open_positions: Sequence[str] | None = None,
        detail: str = "",
    ) -> ConnectionTransition | None:
        """One watchdog tick driven by a driver health check.

        ``alive=True`` counts as a heartbeat. ``alive=False`` halts a live
        connection and emits one critical alert; repeated failures are quiet.
        """
        now = self._clock() if now is None else now
        if open_positions is not None:
            self.open_positions = tuple(open_positions)
        if alive:
            return self.record_heartbeat(at=now)
        if self.state is ConnectionState.CONNECTED:
            reason = detail or "browser health check failed"
            alert = self._halt_alert(
                AlertKind.BROWSER_DISCONNECTED,
                reason,
                now=now,
                open_positions=self.open_positions,
            )
            return self._transition(ConnectionState.HALTED, reason, at=now, alert=alert)
        return None

    def check_staleness(self, *, now: float | None = None) -> ConnectionTransition | None:
        """Halt if the browser is CONNECTED but the heartbeat is older than the timeout."""
        now = self._clock() if now is None else now
        if self.state is not ConnectionState.CONNECTED:
            return None
        if self.last_heartbeat_at is None:
            return None
        if now - self.last_heartbeat_at < self.heartbeat_timeout_s:
            return None
        reason = (
            f"no heartbeat for {now - self.last_heartbeat_at:.1f}s "
            f"(timeout {self.heartbeat_timeout_s:.1f}s)"
        )
        alert = self._halt_alert(
            AlertKind.BROWSER_UNRESPONSIVE,
            reason,
            now=now,
            open_positions=self.open_positions,
        )
        return self._transition(ConnectionState.HALTED, reason, at=now, alert=alert)

    def mark_disconnected(
        self,
        reason: str = "browser closed",
        *,
        now: float | None = None,
        open_positions: Sequence[str] | None = None,
        kind: AlertKind = AlertKind.BROWSER_DISCONNECTED,
    ) -> ConnectionTransition | None:
        """Explicit disconnect (driver closed / crashed / page gone).

        From CONNECTED this halts entries and emits the alert. From HALTED or
        DISCONNECTED it does nothing (already halted, no duplicate alert).
        """
        now = self._clock() if now is None else now
        if open_positions is not None:
            self.open_positions = tuple(open_positions)
        if self.state is not ConnectionState.CONNECTED:
            if self.state is ConnectionState.DISCONNECTED:
                self.halt_reason = reason
            return None
        alert = self._halt_alert(kind, reason, now=now, open_positions=self.open_positions)
        return self._transition(ConnectionState.HALTED, reason, at=now, alert=alert)

    def close(self, *, now: float | None = None) -> ConnectionTransition | None:
        """Clean shutdown: DISCONNECTED without the critical disconnect alert."""
        now = self._clock() if now is None else now
        self.last_heartbeat_at = None
        return self._transition(ConnectionState.DISCONNECTED, "worker closed", at=now)


__all__ = [
    "AlertKind",
    "AlertSink",
    "BrowserAlert",
    "CollectingAlertSink",
    "ConnectionState",
    "ConnectionTransition",
    "ConnectionWatchdog",
    "EntriesHaltedError",
    "emit_alert",
]
