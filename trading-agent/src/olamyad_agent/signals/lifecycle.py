"""Signal lifecycle: transitions, dedupe/conflict guards, expiry and invalidation.

Lifecycle (documents/architecture Phase 4):

    new -> active -> triggered -> executed
                    \\-> expired
                    \\-> invalidated
                    \\-> rejected

Rules:

- ``new`` becomes ``active`` once the engine has checked dedupe/conflict.
- A price in the entry zone triggers an active signal; a price through the
  invalidation level invalidates it; reaching ``expires_at`` expires it.
- Terminal states (triggered -> executed/rejected excepted) never transition
  again.
- One live (new/active) signal per (symbol, strategy, direction); no live signal
  may exist in the opposite direction on the same symbol.

Every transition is written to ``audit_log`` with the from/to status and the
reason so the record explains itself.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..data.schemas import Candle, Timeframe
from ..db.models import AuditLog, Signal as SignalRow, SignalStatus
from .models import LifecycleChange

LIVE_STATUSES = (SignalStatus.NEW.value, SignalStatus.ACTIVE.value)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    SignalStatus.NEW.value: frozenset(
        {
            SignalStatus.ACTIVE.value,
            SignalStatus.EXPIRED.value,
            SignalStatus.INVALIDATED.value,
            SignalStatus.REJECTED.value,
        }
    ),
    SignalStatus.ACTIVE.value: frozenset(
        {
            SignalStatus.TRIGGERED.value,
            SignalStatus.EXPIRED.value,
            SignalStatus.INVALIDATED.value,
            SignalStatus.REJECTED.value,
        }
    ),
    SignalStatus.TRIGGERED.value: frozenset(
        {SignalStatus.EXECUTED.value, SignalStatus.REJECTED.value}
    ),
    SignalStatus.EXECUTED.value: frozenset(),
    SignalStatus.EXPIRED.value: frozenset(),
    SignalStatus.INVALIDATED.value: frozenset(),
    SignalStatus.REJECTED.value: frozenset(),
}


class InvalidSignalTransition(ValueError):
    """Raised when a signal is asked to move through a disallowed transition."""


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo; stored signal timestamps are UTC by contract."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _status_value(status: SignalStatus | str) -> str:
    if isinstance(status, SignalStatus):
        return status.value
    return SignalStatus(str(status).strip().lower()).value


def can_transition(from_status: SignalStatus | str, to_status: SignalStatus | str) -> bool:
    src = _status_value(from_status)
    dst = _status_value(to_status)
    return dst in ALLOWED_TRANSITIONS.get(src, frozenset())


def transition_signal(
    session: Session,
    signal: SignalRow,
    to_status: SignalStatus | str,
    *,
    ts: datetime,
    reason: str = "",
    actor: str = "signal_engine",
    extra: dict | None = None,
) -> LifecycleChange:
    """Validate and apply one status transition, writing an audit row."""
    from_status = str(signal.status)
    target = _status_value(to_status)
    if not can_transition(from_status, target):
        raise InvalidSignalTransition(
            f"signal {signal.id}: cannot transition {from_status!r} -> {target!r}"
        )
    ts = as_utc(ts)
    signal.status = target
    signal.updated_at = ts
    payload = {
        "signal_id": signal.id,
        "symbol": signal.symbol,
        "direction": signal.direction,
        "from_status": from_status,
        "to_status": target,
        "ts": ts.isoformat(),
    }
    if extra:
        payload.update(extra)
    session.add(
        AuditLog(
            ts=ts,
            category="decision",
            actor=actor,
            action=f"signal_{target}",
            entity_type="signal",
            entity_id=str(signal.id),
            payload=payload,
            reason=reason or None,
        )
    )
    session.flush()
    return LifecycleChange(
        signal_id=int(signal.id),
        from_status=from_status,
        to_status=target,
        reason=reason,
        ts=ts,
    )


def activate_signal(
    session: Session, signal: SignalRow, *, ts: datetime | None = None, reason: str = "signal_created"
) -> LifecycleChange:
    when = ts if ts is not None else (as_utc(signal.created_at) or datetime.now(timezone.utc))
    return transition_signal(session, signal, SignalStatus.ACTIVE, ts=when, reason=reason)


# ---------------------------------------------------------------------------
# Dedupe and conflict guards
# ---------------------------------------------------------------------------


def live_signals(
    session: Session,
    *,
    symbol: str | None = None,
    strategy_id: int | None = None,
    direction: str | None = None,
) -> list[SignalRow]:
    """Signals in a live state (new/active), optionally filtered."""
    stmt = select(SignalRow).where(SignalRow.status.in_(LIVE_STATUSES))
    if symbol is not None:
        stmt = stmt.where(SignalRow.symbol == symbol)
    if strategy_id is not None:
        stmt = stmt.where(SignalRow.strategy_id == strategy_id)
    if direction is not None:
        stmt = stmt.where(SignalRow.direction == direction)
    return list(session.scalars(stmt.order_by(SignalRow.id.asc())).all())


def find_duplicate_active(
    session: Session, symbol: str, strategy_id: int, direction: str
) -> SignalRow | None:
    """Existing live signal for the same symbol + strategy + direction."""
    rows = live_signals(session, symbol=symbol, strategy_id=strategy_id, direction=direction)
    return rows[0] if rows else None


def find_conflicting_active(session: Session, symbol: str, direction: str) -> SignalRow | None:
    """Existing live signal on the same symbol in the opposite direction."""
    opposite = "short" if str(direction).lower() == "long" else "long"
    rows = live_signals(session, symbol=symbol, direction=opposite)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Expiry, invalidation, trigger
# ---------------------------------------------------------------------------


def _is_expired(signal: SignalRow, ts: datetime) -> bool:
    expires = as_utc(signal.expires_at)
    return expires is not None and as_utc(ts) >= expires


def _invalidation_crossed(signal: SignalRow, *, price: float | None, high: float | None, low: float | None) -> bool:
    level = signal.invalidation
    if level is None:
        return False
    level = float(level)
    direction = str(signal.direction).lower()
    if direction == "long":
        probe = low if low is not None else price
        return probe is not None and float(probe) <= level
    probe = high if high is not None else price
    return probe is not None and float(probe) >= level


def _zone_contains(signal: SignalRow, price: float) -> bool:
    low = signal.entry_zone_low
    high = signal.entry_zone_high
    if low is None or high is None:
        return False
    return float(low) <= float(price) <= float(high)


def sweep_expired(session: Session, now: datetime) -> list[LifecycleChange]:
    """Expire every live signal whose ``expires_at`` has been reached."""
    now = as_utc(now)
    changes: list[LifecycleChange] = []
    for signal in live_signals(session):
        if _is_expired(signal, now):
            changes.append(
                transition_signal(
                    session,
                    signal,
                    SignalStatus.EXPIRED,
                    ts=now,
                    reason=f"expired at {as_utc(signal.expires_at).isoformat()}",
                )
            )
    return changes


def apply_price(
    session: Session,
    symbol: str,
    price: float,
    ts: datetime,
    *,
    venue_note: str | None = None,
) -> list[LifecycleChange]:
    """Process one price tick for all live signals on ``symbol``.

    Per signal, in order: expiry (tick time at/after expiry), invalidation
    (price through the invalidation level), trigger (price inside the entry
    zone, recording ``entry_price``).
    """
    ts = as_utc(ts)
    price = float(price)
    changes: list[LifecycleChange] = []
    for signal in live_signals(session, symbol=symbol):
        extra: dict = {"price": price}
        if venue_note:
            extra["note"] = venue_note
        if _is_expired(signal, ts):
            changes.append(
                transition_signal(
                    session,
                    signal,
                    SignalStatus.EXPIRED,
                    ts=ts,
                    reason=f"expired at {as_utc(signal.expires_at).isoformat()}",
                    extra=extra,
                )
            )
            continue
        if _invalidation_crossed(signal, price=price, high=None, low=None):
            changes.append(
                transition_signal(
                    session,
                    signal,
                    SignalStatus.INVALIDATED,
                    ts=ts,
                    reason=f"price {price} crossed invalidation {signal.invalidation}",
                    extra=extra,
                )
            )
            continue
        if _zone_contains(signal, price):
            signal.entry_price = price
            changes.append(
                transition_signal(
                    session,
                    signal,
                    SignalStatus.TRIGGERED,
                    ts=ts,
                    reason=f"price {price} entered zone [{signal.entry_zone_low}, {signal.entry_zone_high}]",
                    extra={**extra, "entry_price": price},
                )
            )
    return changes


def _bar_entry_price(signal: SignalRow, open_price: float, high: float, low: float) -> float:
    """First touch price inside the entry zone for a bar that spans it.

    If the bar opens inside the zone, the open is the fill; otherwise the zone
    boundary nearest the open is the price at which the bar first enters it.
    """
    low_zone = float(signal.entry_zone_low)
    high_zone = float(signal.entry_zone_high)
    if low_zone <= open_price <= high_zone:
        return open_price
    if open_price > high_zone:
        return high_zone
    return low_zone


def process_bar(
    session: Session,
    symbol: str,
    timeframe: Timeframe | str,
    candle: Candle,
    *,
    now: datetime | None = None,
    exclude_signal_ids: Iterable[int] | None = None,
) -> list[LifecycleChange]:
    """Process one closed bar for all live signals on ``symbol``.

    Order of checks, conservative: invalidation on the bar extreme first,
    then trigger when the bar range overlaps the entry zone, then expiry at the
    bar close time. A bar that only touches the invalidation level before the
    signal would have triggered invalidates it.
    """
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    bar_close = as_utc(candle.ts) + timedelta(seconds=tf.seconds)
    ts = as_utc(now) if now is not None else bar_close
    changes: list[LifecycleChange] = []
    excluded = {int(sid) for sid in (exclude_signal_ids or ())}
    for signal in live_signals(session, symbol=symbol):
        if signal.id is not None and int(signal.id) in excluded:
            continue
        extra = {
            "bar_ts": as_utc(candle.ts).isoformat(),
            "bar_open": candle.open,
            "bar_high": candle.high,
            "bar_low": candle.low,
            "bar_close": candle.close,
        }
        if _invalidation_crossed(signal, price=None, high=candle.high, low=candle.low):
            changes.append(
                transition_signal(
                    session,
                    signal,
                    SignalStatus.INVALIDATED,
                    ts=bar_close if now is None else ts,
                    reason=f"bar range [{candle.low}, {candle.high}] crossed invalidation {signal.invalidation}",
                    extra=extra,
                )
            )
            continue
        zone_low = signal.entry_zone_low
        zone_high = signal.entry_zone_high
        overlaps = (
            zone_low is not None
            and zone_high is not None
            and candle.low <= float(zone_high)
            and candle.high >= float(zone_low)
        )
        if overlaps:
            entry = _bar_entry_price(signal, candle.open, candle.high, candle.low)
            signal.entry_price = entry
            changes.append(
                transition_signal(
                    session,
                    signal,
                    SignalStatus.TRIGGERED,
                    ts=bar_close if now is None else ts,
                    reason=f"bar range [{candle.low}, {candle.high}] entered zone [{zone_low}, {zone_high}]",
                    extra={**extra, "entry_price": entry},
                )
            )
            continue
        if _is_expired(signal, ts):
            changes.append(
                transition_signal(
                    session,
                    signal,
                    SignalStatus.EXPIRED,
                    ts=ts,
                    reason=f"expired at {as_utc(signal.expires_at).isoformat()}",
                    extra=extra,
                )
            )
    return changes


def apply_bar(
    session: Session,
    symbol: str,
    timeframe: Timeframe | str,
    candle: Candle,
    *,
    now: datetime | None = None,
    exclude_signal_ids: Iterable[int] | None = None,
) -> list[LifecycleChange]:
    """Alias of :func:`process_bar` kept as the public bar-processing name."""
    return process_bar(
        session, symbol, timeframe, candle, now=now, exclude_signal_ids=exclude_signal_ids
    )


__all__ = [
    "ALLOWED_TRANSITIONS",
    "InvalidSignalTransition",
    "LIVE_STATUSES",
    "activate_signal",
    "apply_bar",
    "apply_price",
    "as_utc",
    "can_transition",
    "find_conflicting_active",
    "find_duplicate_active",
    "live_signals",
    "process_bar",
    "sweep_expired",
    "transition_signal",
]
