"""Notifications: notifier protocol, in-memory fake, Telegram adapter (Phase 5a/5b)."""

from .base import FakeNotifier, NotificationEvent, NotificationKind, Notifier
from .telegram import (
    EXPLANATIONS,
    HttpTransport,
    NotificationConfigError,
    TelegramNotifier,
    TelegramTransportError,
    explain,
    format_details,
    urllib_post,
)

__all__ = [
    "EXPLANATIONS",
    "FakeNotifier",
    "HttpTransport",
    "NotificationConfigError",
    "NotificationEvent",
    "NotificationKind",
    "Notifier",
    "TelegramNotifier",
    "TelegramTransportError",
    "explain",
    "format_details",
    "urllib_post",
]
