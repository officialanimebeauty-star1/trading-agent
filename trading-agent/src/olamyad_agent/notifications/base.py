"""Notification contracts and in-memory implementation (Phase 5a).

The execution layer emits typed :class:`NotificationEvent` objects through a
small :class:`Notifier` protocol. Tests use :class:`FakeNotifier`, which keeps
every event in memory; nothing here touches the network.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol, runtime_checkable


class NotificationKind(str, Enum):
    NEW_SIGNAL = "new_signal"
    ORDER_FILLED = "order_filled"
    POSITION_CLOSED = "position_closed"
    RISK_LIMIT_REACHED = "risk_limit_reached"
    KILL_SWITCH = "kill_switch"
    ORDER_REJECTED = "order_rejected"
    RECONCILIATION_MISMATCH = "reconciliation_mismatch"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class NotificationEvent:
    """One event for a human (or an adapter such as Telegram)."""

    kind: NotificationKind
    message: str
    payload: dict[str, Any] = field(default_factory=dict)
    ts: datetime = field(default_factory=_utcnow)
    severity: str = "info"

    def __post_init__(self) -> None:
        if not isinstance(self.kind, NotificationKind):
            object.__setattr__(self, "kind", NotificationKind(str(self.kind)))


@runtime_checkable
class Notifier(Protocol):
    def notify(self, event: NotificationEvent) -> None:  # pragma: no cover - protocol
        ...


class FakeNotifier:
    """In-memory notifier for tests; records every event in order."""

    def __init__(self) -> None:
        self.events: list[NotificationEvent] = []

    def notify(self, event: NotificationEvent) -> None:
        self.events.append(event)

    def of_kind(self, kind: NotificationKind | str) -> list[NotificationEvent]:
        target = kind if isinstance(kind, NotificationKind) else NotificationKind(str(kind))
        return [e for e in self.events if e.kind is target]

    def clear(self) -> None:
        self.events.clear()

    def __len__(self) -> int:
        return len(self.events)


__all__ = [
    "FakeNotifier",
    "NotificationEvent",
    "NotificationKind",
    "Notifier",
]
