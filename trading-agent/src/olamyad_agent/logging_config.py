"""Logging setup: plain or JSON lines, no secrets, safe default level."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

_CONFIGURED_FLAG = "_olamyad_log_configured"

_EXTRA_ALLOWLIST = (
    "event",
    "symbol",
    "timeframe",
    "venue",
    "signal_id",
    "order_id",
    "mode",
    "rejection_codes",
)


class JsonFormatter(logging.Formatter):
    """One JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in _EXTRA_ALLOWLIST:
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = f"{self.formatTime(record, '%Y-%m-%d %H:%M:%S')} {record.levelname} {record.name}: {record.getMessage()}"
        extra = {key: getattr(record, key) for key in _EXTRA_ALLOWLIST if getattr(record, key, None) is not None}
        if extra:
            base += " " + " ".join(f"{k}={v}" for k, v in extra.items())
        if record.exc_info:
            base += "\n" + self.formatException(record.exc_info)
        return base


def setup_logging(level: str = "INFO", json_output: bool = False, force: bool = False) -> logging.Logger:
    """Configure the root logger once. Returns the package logger."""
    root = logging.getLogger()
    if force or not getattr(root, _CONFIGURED_FLAG, False):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonFormatter() if json_output else TextFormatter())
        root.handlers = [handler]
        root.setLevel(level.upper())
        setattr(root, _CONFIGURED_FLAG, True)
    return logging.getLogger("olamyad_agent")
