"""Stored-fact extraction and number guarding for the teacher (Phase 7).

Every number shown or allowed through an LLM explanation must exist in the
stored record. These helpers:

- convert ORM objects / dicts into plain JSON-safe dictionaries;
- format stored numbers deterministically;
- collect every numeric value present in the stored facts;
- strip any number from model narrative that is not in that stored set.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping

NUMBER_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?%?")


def plain_value(value: Any) -> Any:
    """Convert an arbitrary stored value to a JSON-safe plain Python value."""
    if value is None:
        return None
    if isinstance(value, Enum):
        return plain_value(value.value)
    if isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): plain_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain_value(v) for v in value]
    return str(value)


def format_number(value: float | int) -> str:
    """Human-friendly number string without float noise (100.0 -> "100")."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    text = f"{value:.8f}".rstrip("0").rstrip(".")
    return text


def fmt_any(value: Any) -> str:
    """Format a stored value for a templated fact line."""
    value = plain_value(value)
    if value is None:
        return "not recorded"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return format_number(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(fmt_any(v) for v in value)
    if isinstance(value, Mapping):
        return ", ".join(f"{k}={fmt_any(v)}" for k, v in value.items())
    return str(value)


def collect_stored_numbers(value: Any, out: set[float] | None = None) -> set[float]:
    """Every numeric value present in stored facts (including digits in labels)."""
    if out is None:
        out = set()
    value = plain_value(value)
    if isinstance(value, bool) or value is None:
        return out
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)):
            out.add(float(value))
        return out
    if isinstance(value, str):
        for token in NUMBER_RE.findall(value):
            cleaned = token.rstrip("%").replace(",", "")
            try:
                number = float(cleaned)
            except ValueError:
                continue
            if math.isfinite(number):
                out.add(number)
        return out
    if isinstance(value, Mapping):
        for key, item in value.items():
            collect_stored_numbers(key, out)
            collect_stored_numbers(item, out)
        return out
    if isinstance(value, (list, tuple, set)):
        for item in value:
            collect_stored_numbers(item, out)
    return out


def _number_allowed(number: float, allowed: set[float]) -> bool:
    for candidate in allowed:
        if math.isclose(number, candidate, rel_tol=1e-9, abs_tol=1e-9):
            return True
    return False


def sanitize_narrative(text: str, allowed: set[float]) -> tuple[str, list[str]]:
    """Remove numeric tokens from model narrative that are not in stored facts.

    Returns ``(cleaned_text, removed_tokens)``. A token is allowed when it
    matches a stored number (``100`` matches ``100.0``; ``65%`` matches
    ``0.65`` or ``65``). Disallowed tokens are replaced with
    ``[unverified number]`` so the model cannot add numbers of its own.
    """
    removed: list[str] = []

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        is_percent = token.endswith("%")
        cleaned = token.rstrip("%").replace(",", "")
        try:
            number = float(cleaned)
        except ValueError:
            return token
        candidates = [number]
        if is_percent:
            candidates.append(number / 100.0)
        if any(_number_allowed(c, allowed) for c in candidates):
            return token
        removed.append(token)
        return "[unverified number]"

    cleaned_text = NUMBER_RE.sub(replace, text)
    return cleaned_text, removed


__all__ = [
    "NUMBER_RE",
    "collect_stored_numbers",
    "fmt_any",
    "format_number",
    "plain_value",
    "sanitize_narrative",
]
