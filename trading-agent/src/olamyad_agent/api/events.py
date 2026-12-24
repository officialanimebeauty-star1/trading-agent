"""In-process event bus stub for live dashboard updates (Phase 5b).

The worker publishes typed events (new signal, fill, close, alert) and every
connected dashboard WebSocket receives them. This is deliberately an
in-process stub: a single API/worker process for Phase 5b, to be swapped for
Redis pub/sub later behind the same ``publish``/``subscribe`` surface.

``publish`` is thread-safe: callers on other threads (sync endpoints, worker
threads) schedule delivery onto each subscriber's event loop.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from typing import Any

from ..notifications.base import NotificationEvent, NotificationKind, Notifier

EVENT_NEW_SIGNAL = "new_signal"
EVENT_FILL = "fill"
EVENT_CLOSE = "close"
EVENT_ALERT = "alert"

EVENT_TYPE_BY_KIND: dict[NotificationKind, str] = {
    NotificationKind.NEW_SIGNAL: EVENT_NEW_SIGNAL,
    NotificationKind.ORDER_FILLED: EVENT_FILL,
    NotificationKind.POSITION_CLOSED: EVENT_CLOSE,
}


def event_type_for(kind: NotificationKind | str) -> str:
    """Map a notification kind to its live-update event type."""
    if isinstance(kind, NotificationKind):
        target = kind
    else:
        try:
            target = NotificationKind(str(kind).lower())
        except ValueError:
            return EVENT_ALERT
    return EVENT_TYPE_BY_KIND.get(target, EVENT_ALERT)


class EventBus:
    """Tiny publish/subscribe bus keyed to asyncio queues (one per WebSocket)."""

    def __init__(self, *, max_recent: int = 100) -> None:
        self._lock = threading.Lock()
        self._subs: dict[int, tuple[asyncio.Queue, asyncio.AbstractEventLoop]] = {}
        self._next_id = 0
        self._recent: list[dict[str, Any]] = []
        self.max_recent = max(1, int(max_recent))

    def subscribe(self, maxsize: int = 100) -> asyncio.Queue:
        """Register a subscriber queue bound to the current running loop."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        with self._lock:
            self._next_id += 1
            self._subs[self._next_id] = (queue, loop)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            for key, (candidate, _loop) in list(self._subs.items()):
                if candidate is queue:
                    del self._subs[key]

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    @property
    def recent(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)

    @staticmethod
    def _offer(queue: asyncio.Queue, event: dict[str, Any]) -> None:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def publish(self, event_type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Publish an event to every subscriber; returns the event envelope."""
        event = {
            "type": str(event_type),
            "data": dict(data or {}),
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self._recent.append(event)
            if len(self._recent) > self.max_recent:
                del self._recent[: len(self._recent) - self.max_recent]
            subs = list(self._subs.items())
        stale: list[int] = []
        for sub_id, (queue, loop) in subs:
            try:
                loop.call_soon_threadsafe(self._offer, queue, event)
            except RuntimeError:  # loop closed -> subscriber is gone
                stale.append(sub_id)
        if stale:
            with self._lock:
                for sub_id in stale:
                    self._subs.pop(sub_id, None)
        return event


class EventBusNotifier:
    """Forwards notification events to a bus and (optionally) an inner notifier."""

    def __init__(self, bus: EventBus, inner: Notifier | None = None) -> None:
        self.bus = bus
        self.inner = inner
        self.events: list[NotificationEvent] = []

    def notify(self, event: NotificationEvent) -> None:
        self.events.append(event)
        kind = event.kind if isinstance(event.kind, NotificationKind) else NotificationKind(str(event.kind).lower())
        self.bus.publish(
            event_type_for(kind),
            {
                "kind": kind.value,
                "message": event.message,
                "severity": event.severity,
                "payload": dict(event.payload or {}),
                "ts": event.ts.isoformat(),
            },
        )
        if self.inner is not None:
            self.inner.notify(event)


__all__ = [
    "EVENT_ALERT",
    "EVENT_CLOSE",
    "EVENT_FILL",
    "EVENT_NEW_SIGNAL",
    "EVENT_TYPE_BY_KIND",
    "EventBus",
    "EventBusNotifier",
    "event_type_for",
]
