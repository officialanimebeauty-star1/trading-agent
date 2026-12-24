"""Telegram notification adapter (Phase 5b).

Sends :class:`NotificationEvent` objects to the Telegram Bot API through an
injectable HTTP transport so tests can verify the exact payloads with a fake
and nothing touches the network in the test suite.

Configuration comes from the environment (``TELEGRAM_BOT_TOKEN``,
``TELEGRAM_CHAT_ID``). ``format_text`` renders each :class:`NotificationKind`
with its required explanation so a reader always knows what happened and what
the system is doing about it (e.g. whether an order was sent or halted).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from .base import NotificationEvent, NotificationKind


class NotificationConfigError(RuntimeError):
    """Raised when the Telegram adapter is used without a token or chat id."""


class TelegramTransportError(RuntimeError):
    """Raised when the injected HTTP transport fails to deliver a message."""


@runtime_checkable
class HttpTransport(Protocol):
    """Minimal synchronous POST transport: ``post(url, payload, timeout) -> response``."""

    def __call__(
        self, url: str, payload: Mapping[str, Any], *, timeout: float
    ) -> Any:  # pragma: no cover - protocol
        ...


def urllib_post(url: str, payload: Mapping[str, Any], *, timeout: float) -> int:
    """Default transport: JSON POST through urllib; returns the HTTP status code."""
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        response.read()
        return int(getattr(response, "status", 200))


# Required explanation text per notification kind. Every Telegram message
# carries the explanation for its kind so the reader knows what was done and
# what, if anything, is still needed from them.
EXPLANATIONS: dict[NotificationKind, str] = {
    NotificationKind.NEW_SIGNAL: (
        "This is a new trading signal; no order is sent until the risk gate approves "
        "it and, in manual approval mode, a human approves the order."
    ),
    NotificationKind.ORDER_FILLED: (
        "The order was filled by the broker; the position is now open and tracked "
        "with its stop loss and take-profit targets."
    ),
    NotificationKind.POSITION_CLOSED: (
        "The position is closed; the realized profit or loss has been booked to the "
        "equity curve and recorded as an outcome."
    ),
    NotificationKind.RISK_LIMIT_REACHED: (
        "The risk gate rejected this order; no order was sent to the broker."
    ),
    NotificationKind.KILL_SWITCH: (
        "The kill switch is engaged; all new entries are halted until it is released."
    ),
    NotificationKind.ORDER_REJECTED: (
        "The order was rejected and was not executed by the broker."
    ),
    NotificationKind.RECONCILIATION_MISMATCH: (
        "Internal records and broker state disagree; new entries are halted until "
        "the mismatch is cleared."
    ),
}

_DETAIL_FIELDS: dict[NotificationKind, tuple[str, ...]] = {
    NotificationKind.NEW_SIGNAL: (
        "symbol",
        "direction",
        "timeframe",
        "entry_zone_low",
        "entry_zone_high",
        "stop_loss",
        "tp1",
        "tp2",
        "tp3",
        "rr",
        "signal_id",
    ),
    NotificationKind.ORDER_FILLED: (
        "symbol",
        "side",
        "quantity",
        "price",
        "fee",
        "mode",
        "order_id",
        "position_id",
    ),
    NotificationKind.POSITION_CLOSED: (
        "symbol",
        "direction",
        "exit_price",
        "realized_pnl",
        "reason",
        "outcome",
        "position_id",
    ),
    NotificationKind.RISK_LIMIT_REACHED: (
        "symbol",
        "side",
        "primary_code",
        "rejection_codes",
        "signal_id",
    ),
    NotificationKind.KILL_SWITCH: ("reason", "actor", "cancelled_orders"),
    NotificationKind.ORDER_REJECTED: ("order_id", "symbol", "side", "reason"),
    NotificationKind.RECONCILIATION_MISMATCH: ("mismatches",),
}


def _as_kind(kind: NotificationKind | str) -> NotificationKind:
    if isinstance(kind, NotificationKind):
        return kind
    return NotificationKind(str(kind).lower())


def explain(event: NotificationEvent) -> str:
    """The required explanation sentence for an event's kind."""
    return EXPLANATIONS[_as_kind(event.kind)]


def _format_value(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.8g}"
    if isinstance(value, (list, tuple)):
        return ",".join(_format_value(v) for v in value)
    if isinstance(value, dict):
        return ",".join(f"{k}={_format_value(v)}" for k, v in value.items())
    return str(value)


def format_details(kind: NotificationKind, payload: Mapping[str, Any]) -> str:
    """One-line key facts for the kind, from the payload, skipping missing keys."""
    fields = _DETAIL_FIELDS.get(kind, ())
    parts: list[str] = []
    for field in fields:
        value = payload.get(field)
        if value is None or value == "":
            continue
        parts.append(f"{field}={_format_value(value)}")
    return " | ".join(parts)


class TelegramNotifier:
    """Minimal Bot API sender with an injectable transport; no network until ``notify``."""

    def __init__(
        self,
        token: str | None = None,
        chat_id: str | None = None,
        *,
        api_base: str = "https://api.telegram.org",
        timeout: float = 10.0,
        transport: Callable[..., Any] | None = None,
    ) -> None:
        self.token = token
        self.chat_id = chat_id
        self.api_base = api_base.rstrip("/")
        self.timeout = float(timeout)
        self.transport: Callable[..., Any] = transport or urllib_post

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        transport: Callable[..., Any] | None = None,
    ) -> "TelegramNotifier":
        source = os.environ if env is None else env
        return cls(
            token=source.get("TELEGRAM_BOT_TOKEN"),
            chat_id=source.get("TELEGRAM_CHAT_ID"),
            transport=transport,
        )

    def _url(self) -> str:
        if not self.token:
            raise NotificationConfigError("TELEGRAM_BOT_TOKEN is not set")
        return f"{self.api_base}/bot{self.token}/sendMessage"

    def format_text(self, event: NotificationEvent) -> str:
        kind = _as_kind(event.kind)
        lines = [f"[{kind.value}] {event.message}"]
        details = format_details(kind, event.payload or {})
        if details:
            lines.append(details)
        lines.append(explain(event))
        return "\n".join(lines)

    def build_payload(self, event: NotificationEvent) -> dict[str, object]:
        if not self.chat_id:
            raise NotificationConfigError("TELEGRAM_CHAT_ID is not set")
        self._url()  # validates the token before anything is sent
        return {
            "chat_id": self.chat_id,
            "text": self.format_text(event),
            "disable_web_page_preview": True,
        }

    def notify(self, event: NotificationEvent) -> Any:
        """Send one event through the configured transport; returns its response."""
        payload = self.build_payload(event)
        url = self._url()
        try:
            return self.transport(url, payload, timeout=self.timeout)
        except NotificationConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport boundary
            raise TelegramTransportError(f"telegram send failed: {exc}") from exc

    @staticmethod
    def now() -> datetime:
        return datetime.now(timezone.utc)


__all__ = [
    "EXPLANATIONS",
    "HttpTransport",
    "NotificationConfigError",
    "TelegramNotifier",
    "TelegramTransportError",
    "explain",
    "format_details",
    "urllib_post",
]
