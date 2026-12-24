"""Bar-close pipeline (Phase 5b).

One orchestration function, :func:`run_bar_cycle`, runs the full bar-close
chain in order:

    candle store -> feature snapshot -> strategy evaluation -> signal engine
    ingest -> lifecycle on bar -> order intent -> OMS

It takes a session, a market-data provider and a clock, so it is fully testable
with fixtures and no wall-clock or network dependency. The worker loop
(:mod:`olamyad_agent.worker.main`) is a thin shell around it.

Idempotency: every processed bar is marked in ``audit_log`` (action
``bar_processed``, entity_type ``bar``). Re-running the same closed bar returns
a skipped result without creating duplicate signals, order intents or orders.
Order intents are additionally keyed by the signal idempotency key, and signal
creation is deduplicated by the signal engine, so a retry from either side is
safe.

Paper trading stream: :class:`BufferedCandleProvider` adapts a candle stream to
the provider interface and :func:`run_paper_stream` walks a stream bar by bar,
calling :func:`run_bar_cycle` with the bar-close clock for each bar.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Iterator, Protocol, Sequence, runtime_checkable

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..api.events import EventBus, EventBusNotifier
from ..data.schemas import Candle, Timeframe
from ..data.storage import get_candles, upsert_candles
from ..db.models import (
    AuditLog,
    EquitySnapshot,
    Order,
    OrderStatus,
    Position,
    PositionStatus,
    Signal as SignalRow,
)
from ..execution.broker import Broker
from ..execution.modes import get_execution_mode
from ..execution.oms import OMS
from ..market.features import (
    FEATURE_SET_VERSION,
    FeatureConfig,
    build_feature_snapshot,
    store_feature_snapshot,
)
from ..notifications.base import NotificationEvent, NotificationKind, Notifier
from ..risk.engine import RiskEngine
from ..risk.kill_switch import engage_kill_switch, is_kill_switch_engaged
from ..risk.models import AccountState, Direction, OpenPosition
from ..signals.confidence import outcomes_from_signals
from ..signals.engine import SignalEngine
from ..signals.lifecycle import process_bar
from ..signals.models import BarCloseResult
from ..signals.order_intent import create_order_intent, idempotency_key_for_signal
from ..strategies.base import Strategy

Clock = Callable[[], datetime]
BAR_PROCESSED_ACTION = "bar_processed"
BAR_ENTITY_TYPE = "bar"
DATA_QUALITY_CATEGORY = "data_quality"
HALT_STALE_DATA = "stale_data"
HALT_CLOCK_SKEW = "clock_skew"
HALT_DB_ERROR = "db_error"
DEFAULT_MAX_DATA_AGE_BARS = 2.0
DEFAULT_MAX_CLOCK_SKEW_SECONDS = 0.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Bar idempotency markers
# ---------------------------------------------------------------------------

def bar_key(venue: str, symbol: str, timeframe: Timeframe | str, bar_ts: datetime) -> str:
    """Stable key for one processed bar, fitting ``audit_log.entity_id`` (80 chars)."""
    tf = timeframe.value if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe)).value
    raw = f"{venue}:{symbol}:{tf}:{_as_utc(bar_ts).isoformat()}"
    if len(raw) <= 80:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"{raw[:15]}~{digest}"[:80]


def is_bar_processed(
    session: Session, venue: str, symbol: str, timeframe: Timeframe | str, bar_ts: datetime
) -> bool:
    key = bar_key(venue, symbol, timeframe, bar_ts)
    row = session.scalars(
        select(AuditLog.id).where(
            AuditLog.action == BAR_PROCESSED_ACTION,
            AuditLog.entity_type == BAR_ENTITY_TYPE,
            AuditLog.entity_id == key,
        )
    ).first()
    return row is not None


def mark_bar_processed(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe | str,
    bar_ts: datetime,
    *,
    ts: datetime | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditLog(
            ts=_as_utc(ts) if ts is not None else _utcnow(),
            category="pipeline",
            actor="worker",
            action=BAR_PROCESSED_ACTION,
            entity_type=BAR_ENTITY_TYPE,
            entity_id=bar_key(venue, symbol, timeframe, bar_ts),
            payload=dict(payload or {}),
        )
    )
    session.flush()


# ---------------------------------------------------------------------------
# Account state for the risk gate (built from recorded rows + broker balance)
# ---------------------------------------------------------------------------

def build_account_state(
    session: Session,
    *,
    now: datetime,
    broker: Broker | None = None,
    equity: float | None = None,
    day_start_equity: float | None = None,
    peak_equity: float | None = None,
) -> AccountState:
    """Account snapshot for ``create_order_intent`` from DB state and broker balance."""
    ts = _as_utc(now)
    current_equity = equity
    if current_equity is None and broker is not None:
        try:
            current_equity = float(broker.get_balance().equity)
        except Exception:  # noqa: BLE001 - broker balance is optional context
            current_equity = None
    if current_equity is None:
        snaps = session.scalars(
            select(EquitySnapshot).order_by(EquitySnapshot.ts.desc()).limit(1)
        ).first()
        current_equity = float(snaps.equity) if snaps is not None else 10_000.0

    snapshots = session.scalars(select(EquitySnapshot).order_by(EquitySnapshot.ts.asc())).all()
    day = ts.date()
    today_equity = [
        float(s.equity) for s in snapshots if s.ts is not None and _as_utc(s.ts).date() == day
    ]
    if day_start_equity is None:
        day_start_equity = today_equity[0] if today_equity else current_equity
    if peak_equity is None:
        peak_equity = max([current_equity] + [float(s.equity) for s in snapshots])

    open_positions: list[OpenPosition] = []
    for pos in session.scalars(
        select(Position).where(Position.status == PositionStatus.OPEN.value)
    ).all():
        qty = float(pos.quantity or 0.0)
        if qty <= 0:
            continue
        open_positions.append(
            OpenPosition(
                symbol=pos.symbol,
                direction=Direction(str(pos.direction).lower()),
                quantity=qty,
            )
        )

    filled_orders = session.scalars(
        select(Order).where(Order.status == OrderStatus.FILLED.value)
    ).all()
    trades_today = sum(
        1
        for o in filled_orders
        if o.filled_at is not None and _as_utc(o.filled_at).date() == day
    )

    closed = session.scalars(
        select(Position)
        .where(Position.status == PositionStatus.CLOSED.value)
        .order_by(Position.closed_at.asc(), Position.id.asc())
    ).all()
    consecutive_losses = 0
    last_loss_at: datetime | None = None
    for pos in closed:
        pnl = float(pos.realized_pnl or 0.0)
        if pnl < 0:
            consecutive_losses += 1
            last_loss_at = _as_utc(pos.closed_at) if pos.closed_at is not None else None
        elif pnl > 0:
            consecutive_losses = 0
            last_loss_at = None

    return AccountState(
        equity=float(current_equity),
        day_start_equity=float(day_start_equity),
        peak_equity=float(peak_equity),
        open_positions=open_positions,
        trades_today=trades_today,
        consecutive_losses=consecutive_losses,
        last_loss_at=last_loss_at,
        kill_switch_engaged=is_kill_switch_engaged(session),
        now=ts,
    )


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------

@dataclass
class BarCycleResult:
    venue: str
    symbol: str
    timeframe: str
    bar_ts: datetime | None = None
    bar_close: datetime | None = None
    skipped: bool = False
    reason: str | None = None
    candles_stored: int = 0
    feature_stored: bool = False
    decisions: list[BarCloseResult] = field(default_factory=list)
    signals_created: list[int] = field(default_factory=list)
    lifecycle_changes: list[Any] = field(default_factory=list)
    intents: list[Any] = field(default_factory=list)
    executions: list[Any] = field(default_factory=list)
    order_ids: list[int] = field(default_factory=list)
    approvals_executed: list[int] = field(default_factory=list)
    closed_positions: list[Any] = field(default_factory=list)
    notifications: list[NotificationEvent] = field(default_factory=list)
    halted: bool = False
    halt_detail: str | None = None


class _RecordingNotifier:
    """Records notifications published during one cycle, then forwards them."""

    def __init__(self, inner: Notifier | None) -> None:
        self.inner = inner
        self.events: list[NotificationEvent] = []

    def notify(self, event: NotificationEvent) -> None:
        self.events.append(event)
        if self.inner is not None:
            self.inner.notify(event)


def _effective_notifier(
    notifier: Notifier | None, event_bus: EventBus | None
) -> Notifier | None:
    if event_bus is None:
        return notifier
    if isinstance(notifier, EventBusNotifier):
        return notifier
    return EventBusNotifier(event_bus, inner=notifier)


def _announce_new_signal(
    notifier: Notifier | None, signal: SignalRow, *, ts: datetime
) -> NotificationEvent | None:
    if notifier is None or signal.id is None:
        return None
    rationale = signal.rationale if isinstance(signal.rationale, dict) else {}
    payload: dict[str, Any] = {
        "signal_id": int(signal.id),
        "symbol": signal.symbol,
        "direction": signal.direction,
        "timeframe": signal.timeframe,
        "entry_zone_low": float(signal.entry_zone_low)
        if signal.entry_zone_low is not None
        else None,
        "entry_zone_high": float(signal.entry_zone_high)
        if signal.entry_zone_high is not None
        else None,
        "stop_loss": float(signal.stop_loss) if signal.stop_loss is not None else None,
        "tp1": float(signal.tp1) if signal.tp1 is not None else None,
        "tp2": float(signal.tp2) if signal.tp2 is not None else None,
        "tp3": float(signal.tp3) if signal.tp3 is not None else None,
        "rr": float(signal.rr) if signal.rr is not None else None,
        "status": signal.status,
    }
    if rationale.get("setup_bucket"):
        payload["setup_bucket"] = rationale.get("setup_bucket")
    event = NotificationEvent(
        kind=NotificationKind.NEW_SIGNAL,
        message=f"new {signal.direction} signal on {signal.symbol} ({signal.timeframe})",
        payload=payload,
        ts=ts,
    )
    notifier.notify(event)
    return event


def _announce_risk_rejection(
    notifier: Notifier | None, decision: Any, *, ts: datetime
) -> NotificationEvent | None:
    if notifier is None:
        return None
    payload = {
        "signal_id": decision.signal_id,
        "idempotency_key": decision.idempotency_key,
        "symbol": decision.symbol,
        "side": decision.side,
        "rejection_codes": list(decision.rejection_codes),
        "primary_code": decision.primary_code,
    }
    event = NotificationEvent(
        kind=NotificationKind.RISK_LIMIT_REACHED,
        message=f"order intent rejected: {decision.primary_code or 'risk_limit'}",
        payload=payload,
        ts=ts,
        severity="warning",
    )
    notifier.notify(event)
    return event


def _has_approval(session: Session, order_id: int) -> bool:
    row = session.scalars(
        select(AuditLog.id).where(
            AuditLog.action == "order_approved",
            AuditLog.entity_type == "order",
            AuditLog.entity_id == str(order_id),
        )
    ).first()
    return row is not None


def _order_exists_for_signal(session: Session, signal_id: int, idempotency_key: str) -> bool:
    row = session.scalars(
        select(Order.id).where(
            (Order.idempotency_key == idempotency_key) | (Order.signal_id == signal_id)
        )
    ).first()
    return row is not None


def _wire_oms_bus(oms: OMS, event_bus: EventBus | None) -> None:
    """Route OMS (and its position manager) notifications to the live event bus once."""
    if event_bus is None or isinstance(oms.notifier, EventBusNotifier):
        return
    wrapped = EventBusNotifier(event_bus, inner=oms.notifier)
    oms.notifier = wrapped
    if getattr(oms, "position_manager", None) is not None:
        oms.position_manager.notifier = wrapped


# ---------------------------------------------------------------------------
# Failure halts
# ---------------------------------------------------------------------------

def _record_halt(
    session: Session,
    result: BarCycleResult,
    *,
    reason: str,
    detail: str,
    ts: datetime,
    notifier: Notifier | None = None,
    category: str = DATA_QUALITY_CATEGORY,
    action: str = "data_quality_halt",
    entity_type: str = "data_quality",
) -> NotificationEvent | None:
    """Engage the persistent kill switch, audit the halt and mark the cycle halted.

    Called when a data-quality or persistence failure must stop new entries.
    The kill-switch engage is idempotent (only audited when it flips) and an
    explicit halt audit entry is always written even if the switch was already
    engaged. If the database fails again the session is rolled back and the
    failure is left for the caller; no state is claimed.
    """
    ts = _as_utc(ts)
    try:
        if not is_kill_switch_engaged(session):
            engage_kill_switch(session, reason, actor="worker")
        session.add(
            AuditLog(
                ts=ts,
                category=category,
                actor="worker",
                action=action,
                entity_type=entity_type,
                entity_id=reason,
                payload={"reason": reason, "detail": detail},
                reason=reason,
            )
        )
        session.flush()
    except SQLAlchemyError:
        session.rollback()
        return None
    result.skipped = True
    result.halted = True
    result.reason = reason
    result.halt_detail = detail
    if notifier is None:
        return None
    event = NotificationEvent(
        kind=NotificationKind.KILL_SWITCH,
        message=f"trading halted: {reason}",
        payload={"reason": reason, "detail": detail},
        ts=ts,
        severity="critical",
    )
    notifier.notify(event)
    return event


# ---------------------------------------------------------------------------
# Main orchestration
# ---------------------------------------------------------------------------

def run_bar_cycle(
    session: Session,
    provider: Any,
    clock: Clock | None = None,
    *,
    symbol: str,
    timeframe: Timeframe | str,
    strategies: Sequence[Strategy] | Strategy,
    venue: str | None = None,
    broker: Broker | None = None,
    oms: OMS | None = None,
    notifier: Notifier | None = None,
    event_bus: EventBus | None = None,
    now: datetime | None = None,
    signal_engine: SignalEngine | None = None,
    risk_engine: RiskEngine | None = None,
    feature_config: FeatureConfig | None = None,
    feature_set_version: str = FEATURE_SET_VERSION,
    equity: float | None = None,
    limit: int = 500,
    use_outcomes: bool = True,
    commit: bool = False,
    max_data_age_bars: float = DEFAULT_MAX_DATA_AGE_BARS,
    max_clock_skew_seconds: float = DEFAULT_MAX_CLOCK_SKEW_SECONDS,
) -> BarCycleResult:
    """Run one bar-close cycle for ``symbol``/``timeframe``.

    ``provider`` only needs ``fetch_candles(symbol, timeframe, since=None, limit=...)``
    and a ``venue`` attribute. ``clock`` returns the current aware UTC time; the
    latest bar whose close time is at or before ``clock()`` is processed.

    Failure behaviour: data older than ``max_data_age_bars`` bar durations
    (``stale_data``) or a fetched candle timestamped more than
    ``max_clock_skew_seconds`` past ``clock()`` (``clock_skew``) halts the
    cycle, engages the persistent kill switch and writes an audit entry.
    A database error rolls the transaction back and halts the same way
    (``db_error``) with no partial rows committed.
    """
    try:
        return _run_bar_cycle(
            session,
            provider,
            clock,
            symbol=symbol,
            timeframe=timeframe,
            strategies=strategies,
            venue=venue,
            broker=broker,
            oms=oms,
            notifier=notifier,
            event_bus=event_bus,
            now=now,
            signal_engine=signal_engine,
            risk_engine=risk_engine,
            feature_config=feature_config,
            feature_set_version=feature_set_version,
            equity=equity,
            limit=limit,
            use_outcomes=use_outcomes,
            commit=commit,
            max_data_age_bars=max_data_age_bars,
            max_clock_skew_seconds=max_clock_skew_seconds,
        )
    except SQLAlchemyError as exc:
        session.rollback()
        tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
        resolved_venue = venue or getattr(provider, "venue", None) or "paper"
        result = BarCycleResult(venue=resolved_venue, symbol=symbol, timeframe=tf.value)
        try:
            now_ts = _as_utc(now if now is not None else (clock() if clock is not None else _utcnow()))
        except Exception:  # noqa: BLE001 - clock must never mask the DB failure
            now_ts = _utcnow()
        effective = _effective_notifier(notifier, event_bus)
        event = _record_halt(
            session,
            result,
            reason=HALT_DB_ERROR,
            detail=f"{type(exc).__name__}: {exc}",
            ts=now_ts,
            notifier=effective,
            category="system",
            action="db_error_halt",
            entity_type="system_state",
        )
        if event is not None:
            result.notifications.append(event)
        if commit:
            try:
                session.commit()
            except SQLAlchemyError:
                session.rollback()
        return result


def _run_bar_cycle(
    session: Session,
    provider: Any,
    clock: Clock | None = None,
    *,
    symbol: str,
    timeframe: Timeframe | str,
    strategies: Sequence[Strategy] | Strategy,
    venue: str | None = None,
    broker: Broker | None = None,
    oms: OMS | None = None,
    notifier: Notifier | None = None,
    event_bus: EventBus | None = None,
    now: datetime | None = None,
    signal_engine: SignalEngine | None = None,
    risk_engine: RiskEngine | None = None,
    feature_config: FeatureConfig | None = None,
    feature_set_version: str = FEATURE_SET_VERSION,
    equity: float | None = None,
    limit: int = 500,
    use_outcomes: bool = True,
    commit: bool = False,
    max_data_age_bars: float = DEFAULT_MAX_DATA_AGE_BARS,
    max_clock_skew_seconds: float = DEFAULT_MAX_CLOCK_SKEW_SECONDS,
) -> BarCycleResult:
    """Implementation of :func:`run_bar_cycle` (failure wrapper lives there)."""
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    now_ts = _as_utc(now if now is not None else (clock() if clock is not None else _utcnow()))
    resolved_venue = venue or getattr(provider, "venue", None) or "paper"
    strategy_list = [strategies] if not isinstance(strategies, (list, tuple)) else list(strategies)
    result = BarCycleResult(venue=resolved_venue, symbol=symbol, timeframe=tf.value)

    fetched = provider.fetch_candles(symbol, tf, limit=limit) if provider is not None else []
    effective = _effective_notifier(notifier, event_bus)

    closed: list[Candle] = [
        c for c in (fetched or []) if _as_utc(c.ts) + timedelta(seconds=tf.seconds) <= now_ts
    ]
    if not closed:
        result.skipped = True
        result.reason = "no_closed_bar"
        return result

    # 0a. clock-skew guard: a candle timestamped between our clock and the next
    # bar boundary is future data (a live feed should never produce one). This
    # catches a provider clock running up to one timeframe ahead without
    # tripping historical replay (where later bars sit at whole-bar offsets
    # after the replay clock). Halt and audit instead of trading on skewed time.
    skew_tolerance = timedelta(seconds=max(0.0, float(max_clock_skew_seconds)))
    tf_delta = timedelta(seconds=tf.seconds)
    future = [
        c
        for c in (fetched or [])
        if now_ts + skew_tolerance < _as_utc(c.ts) < now_ts + tf_delta
    ]
    if future:
        latest_future = max(future, key=lambda c: _as_utc(c.ts))
        detail = (
            f"future candle timestamp {(_as_utc(latest_future.ts)).isoformat()} "
            f"is after clock {now_ts.isoformat()} "
            f"(tolerance {skew_tolerance.total_seconds():.0f}s)"
        )
        event = _record_halt(
            session,
            result,
            reason=HALT_CLOCK_SKEW,
            detail=detail,
            ts=now_ts,
            notifier=effective,
        )
        if event is not None:
            result.notifications.append(event)
        if commit:
            session.commit()
        return result
    closed.sort(key=lambda c: _as_utc(c.ts))
    bar = closed[-1]
    result.bar_ts = _as_utc(bar.ts)
    result.bar_close = _as_utc(bar.ts) + timedelta(seconds=tf.seconds)

    # 0b. staleness guard: the latest closed bar must be recent relative to the
    # clock (default: at most 2 bar durations old). Stale data halts entries.
    max_age = timedelta(seconds=tf.seconds * float(max_data_age_bars))
    age = now_ts - _as_utc(bar.ts)
    if age > max_age:
        detail = (
            f"latest closed bar {_as_utc(bar.ts).isoformat()} is "
            f"{age.total_seconds():.0f}s old at clock {now_ts.isoformat()} "
            f"(limit {max_age.total_seconds():.0f}s)"
        )
        event = _record_halt(
            session,
            result,
            reason=HALT_STALE_DATA,
            detail=detail,
            ts=now_ts,
            notifier=effective,
        )
        if event is not None:
            result.notifications.append(event)
        if commit:
            session.commit()
        return result

    # 1. candle store (idempotent upsert).
    result.candles_stored = upsert_candles(session, resolved_venue, symbol, tf, closed)

    # Idempotent re-run guard: the same bar is not processed twice.
    if is_bar_processed(session, resolved_venue, symbol, tf, bar.ts):
        result.skipped = True
        result.reason = "already_processed"
        return result

    # 2. feature snapshot for the bar (causal: candles up to and including bar).
    history = get_candles(session, resolved_venue, symbol, tf, end=bar.ts)
    if not history:
        result.skipped = True
        result.reason = "no_stored_candles"
        return result
    bar_ts = _as_utc(bar.ts)
    idx = max(i for i, c in enumerate(history) if _as_utc(c.ts) == bar_ts)
    window = history[: idx + 1]
    feature_snapshot = build_feature_snapshot(
        resolved_venue,
        symbol,
        tf,
        window,
        index=idx,
        config=feature_config,
        feature_set_version=feature_set_version,
    )
    store_feature_snapshot(session, feature_snapshot)
    result.feature_stored = True

    # 3/4. strategy evaluation -> signal engine ingest.
    engine = signal_engine or SignalEngine(venue=resolved_venue)
    outcomes = outcomes_from_signals(session) if use_outcomes else None
    created_ids: list[int] = []
    recorder = _RecordingNotifier(effective)
    for strategy in strategy_list:
        bar_result = engine.on_bar_close(
            session,
            resolved_venue,
            symbol,
            tf,
            strategy,
            bar_index=idx,
            feature_set_version=feature_set_version,
            outcomes=outcomes,
        )
        result.decisions.append(bar_result)
        ingest = bar_result.ingest
        if ingest is not None and ingest.is_new and ingest.signal is not None:
            signal_row: SignalRow = ingest.signal
            if signal_row.id is not None:
                created_ids.append(int(signal_row.id))
            _announce_new_signal(recorder, signal_row, ts=result.bar_close)
    result.signals_created = list(created_ids)

    # 5. lifecycle on bar for signals that existed before this bar's decision.
    # Newly created signals are excluded: a signal decided at this bar's close
    # must not be triggered by this same bar's range (no lookahead).
    changes = process_bar(
        session,
        symbol,
        tf,
        bar,
        now=result.bar_close,
        exclude_signal_ids=created_ids,
    )
    result.lifecycle_changes = list(changes)

    # Price the paper broker at this bar close before any order is submitted.
    if broker is not None and hasattr(broker, "set_price"):
        try:
            broker.set_price(symbol, float(bar.close), result.bar_close)
        except Exception:  # noqa: BLE001 - symbol might not be registered yet
            pass

    # OMS housekeeping for existing positions and submitted orders on this bar
    # (runs before new intents so a freshly opened position never sees this bar).
    if oms is not None:
        result.closed_positions = list(
            oms.on_candle(symbol, tf, bar, now=result.bar_close)
        )
    elif broker is not None and hasattr(broker, "on_candle"):
        try:
            broker.on_candle(symbol, bar)
        except Exception:  # noqa: BLE001
            pass

    # 6. order intent for triggered signals, then OMS.
    mode = get_execution_mode(session).value
    account_state: AccountState | None = None
    triggered = session.scalars(
        select(SignalRow)
        .where(SignalRow.symbol == symbol, SignalRow.status == "triggered")
        .order_by(SignalRow.id.asc())
    ).all()
    for signal_row in triggered:
        if signal_row.id is None:
            continue
        key = idempotency_key_for_signal(int(signal_row.id))
        if _order_exists_for_signal(session, int(signal_row.id), key):
            continue
        if account_state is None:
            account_state = build_account_state(
                session, now=result.bar_close, broker=broker, equity=equity
            )
        decision = create_order_intent(
            session,
            signal_row,
            account_state,
            risk_engine=risk_engine,
            now=result.bar_close,
            venue="paper" if resolved_venue == "paper" else resolved_venue,
            mode=mode,
        )
        result.intents.append(decision)
        if decision.approved and decision.order_id is not None:
            result.order_ids.append(int(decision.order_id))
            if oms is not None:
                _wire_oms_bus(oms, event_bus)
                execution = oms.submit_intent(decision, now=result.bar_close)
                result.executions.append(execution)
        else:
            _announce_risk_rejection(recorder, decision, ts=result.bar_close)

    # Execute pending orders whose manual approval was recorded (e.g. from the API).
    if oms is not None:
        _wire_oms_bus(oms, event_bus)
        pending = session.scalars(
            select(Order)
            .where(Order.symbol == symbol, Order.status == OrderStatus.PENDING.value)
            .order_by(Order.id.asc())
        ).all()
        for order in pending:
            if order.id is None or not _has_approval(session, int(order.id)):
                continue
            if int(order.id) in result.order_ids:
                continue
            execution = oms.approve(int(order.id), now=result.bar_close)
            result.executions.append(execution)
            result.approvals_executed.append(int(order.id))

    # 7. mark the bar processed and (optionally) commit.
    mark_bar_processed(
        session,
        resolved_venue,
        symbol,
        tf,
        bar.ts,
        ts=result.bar_close,
        payload={
            "signals_created": list(result.signals_created),
            "orders": list(result.order_ids),
            "lifecycle_changes": len(result.lifecycle_changes),
        },
    )
    result.notifications = list(recorder.events)
    if commit:
        session.commit()
    return result


# ---------------------------------------------------------------------------
# Paper-trading candle stream runner
# ---------------------------------------------------------------------------

@runtime_checkable
class CandleStream(Protocol):
    """Anything iterable that yields :class:`Candle` objects in time order."""

    def __iter__(self) -> Iterator[Candle]:  # pragma: no cover - protocol
        ...


@runtime_checkable
class CandleStreamProvider(Protocol):
    """Provider interface for live/paper candle streams."""

    def stream(self, symbol: str, timeframe: Timeframe | str) -> Iterator[Candle]:  # pragma: no cover
        ...


class BufferedCandleProvider:
    """Market-data provider fed by a pushed candle stream (paper trading runner)."""

    def __init__(self, *, symbol: str, timeframe: Timeframe | str, venue: str = "paper") -> None:
        self.venue = venue
        self.symbol = symbol
        self.timeframe = (
            timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
        )
        self._candles: list[Candle] = []

    def push(self, candle: Candle) -> None:
        if self._candles and _as_utc(candle.ts) <= _as_utc(self._candles[-1].ts):
            # Replace a same-ts bar (the forming bar) and keep order stable.
            merged = [c for c in self._candles if _as_utc(c.ts) != _as_utc(candle.ts)]
            merged.append(candle)
            merged.sort(key=lambda c: _as_utc(c.ts))
            self._candles = merged
            return
        self._candles.append(candle)

    def fetch_candles(
        self,
        symbol: str,
        timeframe: Timeframe | str,
        since: datetime | None = None,
        limit: int = 500,
    ) -> list[Candle]:
        tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
        if symbol != self.symbol or tf is not self.timeframe:
            return []
        candles = self._candles
        if since is not None:
            since_ts = _as_utc(since)
            candles = [c for c in candles if _as_utc(c.ts) >= since_ts]
        if limit is not None and limit > 0:
            candles = candles[-limit:]
        return list(candles)


def run_paper_stream(
    session: Session,
    stream: Iterable[Candle] | CandleStreamProvider,
    *,
    symbol: str,
    timeframe: Timeframe | str,
    strategies: Sequence[Strategy] | Strategy,
    broker: Broker | None = None,
    oms: OMS | None = None,
    notifier: Notifier | None = None,
    event_bus: EventBus | None = None,
    provider: BufferedCandleProvider | None = None,
    signal_engine: SignalEngine | None = None,
    risk_engine: RiskEngine | None = None,
    feature_config: FeatureConfig | None = None,
    equity: float | None = None,
    max_bars: int | None = None,
    commit: bool = True,
) -> list[BarCycleResult]:
    """Consume a candle stream bar by bar and run the bar-close cycle for each.

    ``stream`` is either any iterable of candles or a provider exposing
    ``stream(symbol, timeframe)``. Each bar becomes the "now" of its cycle via
    a bar-close clock, so a historical or live stream behaves exactly like the
    worker loop.
    """
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    venue = getattr(broker, "venue", None) or (getattr(provider, "venue", None) if provider else None) or "paper"
    buf = provider or BufferedCandleProvider(symbol=symbol, timeframe=tf, venue=venue)
    iterable: Iterable[Candle]
    if hasattr(stream, "stream") and callable(getattr(stream, "stream")):
        iterable = stream.stream(symbol, tf)  # type: ignore[union-attr]
    else:
        iterable = stream  # type: ignore[assignment]
    results: list[BarCycleResult] = []
    for i, candle in enumerate(iterable):
        if max_bars is not None and i >= max_bars:
            break
        buf.push(candle)
        close_time = _as_utc(candle.ts) + timedelta(seconds=tf.seconds)

        def _clock(_close: datetime = close_time) -> datetime:
            return _close

        cycle = run_bar_cycle(
            session,
            buf,
            _clock,
            symbol=symbol,
            timeframe=tf,
            strategies=strategies,
            venue=buf.venue,
            broker=broker,
            oms=oms,
            notifier=notifier,
            event_bus=event_bus,
            signal_engine=signal_engine,
            risk_engine=risk_engine,
            feature_config=feature_config,
            equity=equity,
            commit=commit,
        )
        results.append(cycle)
    return results


__all__ = [
    "BAR_ENTITY_TYPE",
    "BAR_PROCESSED_ACTION",
    "BarCycleResult",
    "BufferedCandleProvider",
    "CandleStream",
    "CandleStreamProvider",
    "bar_key",
    "build_account_state",
    "is_bar_processed",
    "mark_bar_processed",
    "run_bar_cycle",
    "run_paper_stream",
]
