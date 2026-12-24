"""Live performance evaluation from recorded rows (Phase 6).

Loads closed positions (with their signal, strategy and exit reason), plus
recorded signals, orders, fills and equity snapshots, turns the closed positions
into :class:`TradeRecord` objects and computes a full performance report with
the same metric functions the backtester uses (:mod:`olamyad_agent.backtest.metrics`).

Everything is computed from stored rows; nothing is estimated. When the sample
is small the report says ``insufficient_data`` with the sample size instead of
presenting a number as meaningful.

Persisted reports go to ``eval_reports`` (report_type ``live``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..backtest.metrics import summarize
from ..backtest.models import TradeRecord
from ..data.schemas import Timeframe
from ..db.models import (
    AuditLog,
    EquitySnapshot,
    EvalReport,
    Fill,
    Order,
    Position,
    PositionStatus,
    Signal as SignalRow,
    Strategy as StrategyRow,
)
from ..risk.models import Direction

DEFAULT_MIN_TRADES = 20


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _in_window(ts: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if ts is None:
        return since is None and until is None
    value = _as_utc(ts)
    assert value is not None
    if since is not None and value < _as_utc(since):  # type: ignore[operator]
        return False
    if until is not None and value > _as_utc(until):  # type: ignore[operator]
        return False
    return True


def _timeframe_seconds(timeframe: str | None) -> int | None:
    if not timeframe:
        return None
    try:
        return Timeframe.parse(str(timeframe)).seconds
    except Exception:  # noqa: BLE001 - unknown label simply gives no bar count
        return None


# ---------------------------------------------------------------------------
# Loading recorded rows
# ---------------------------------------------------------------------------

def load_closed_positions(
    session: Session,
    *,
    strategy_name: str | None = None,
    symbol: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[tuple[Position, SignalRow | None, str, int | None]]:
    """Closed positions in the window, with their signal and strategy name.

    Returned as ``(position, signal_row, strategy_name, strategy_version)``
    ordered by ``closed_at``, then id. The window filters on ``closed_at``.
    """
    stmt = (
        select(Position)
        .where(Position.status == PositionStatus.CLOSED.value)
        .order_by(Position.closed_at.asc(), Position.id.asc())
    )
    if symbol:
        stmt = stmt.where(Position.symbol == symbol)
    positions = list(session.scalars(stmt).all())
    positions = [p for p in positions if _in_window(p.closed_at, since, until)]

    signal_ids = sorted({int(p.signal_id) for p in positions if p.signal_id is not None})
    signals: dict[int, SignalRow] = {}
    if signal_ids:
        for row in session.scalars(select(SignalRow).where(SignalRow.id.in_(signal_ids))).all():
            signals[int(row.id)] = row
    strategy_ids = sorted({int(s.strategy_id) for s in signals.values() if s.strategy_id})
    strategies: dict[int, StrategyRow] = {}
    if strategy_ids:
        for row in session.scalars(
            select(StrategyRow).where(StrategyRow.id.in_(strategy_ids))
        ).all():
            strategies[int(row.id)] = row

    result: list[tuple[Position, SignalRow | None, str, int | None]] = []
    for pos in positions:
        signal = signals.get(int(pos.signal_id)) if pos.signal_id is not None else None
        strategy_row = strategies.get(int(signal.strategy_id)) if signal is not None else None
        name = strategy_row.name if strategy_row is not None else (
            str(signal.rationale.get("strategy_id"))
            if signal is not None and isinstance(signal.rationale, dict)
            and signal.rationale.get("strategy_id")
            else "unknown"
        )
        version = int(signal.strategy_version) if signal is not None else None
        if strategy_name is not None and name != strategy_name:
            continue
        result.append((pos, signal, name, version))
    return result


def load_equity_snapshots(
    session: Session,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    source: str | None = None,
) -> list[EquitySnapshot]:
    """Equity snapshots ordered by ts; the window filters on ``ts``."""
    stmt = select(EquitySnapshot).order_by(EquitySnapshot.ts.asc(), EquitySnapshot.id.asc())
    if source:
        stmt = stmt.where(EquitySnapshot.source == source)
    rows = list(session.scalars(stmt).all())
    return [r for r in rows if _in_window(r.ts, since, until)]


def _load_exit_reasons(session: Session, position_ids: Sequence[int]) -> dict[int, str]:
    ids = [str(int(pid)) for pid in position_ids if pid is not None]
    if not ids:
        return {}
    rows = session.scalars(
        select(AuditLog)
        .where(
            AuditLog.action == "position_closed",
            AuditLog.entity_type == "position",
            AuditLog.entity_id.in_(ids),
        )
        .order_by(AuditLog.ts.asc(), AuditLog.id.asc())
    ).all()
    reasons: dict[int, str] = {}
    for row in rows:
        try:
            pid = int(row.entity_id)
        except (TypeError, ValueError):
            continue
        if row.reason:
            reasons[pid] = str(row.reason)
        elif isinstance(row.payload, dict) and row.payload.get("reason"):
            reasons[pid] = str(row.payload["reason"])
    return reasons


def _position_fees(session: Session, signal_ids: Sequence[int]) -> dict[int, float]:
    """Sum of recorded fill fees for orders linked to each signal id."""
    ids = [int(sid) for sid in signal_ids if sid is not None]
    if not ids:
        return {}
    orders = session.scalars(select(Order).where(Order.signal_id.in_(ids))).all()
    order_to_signal = {int(o.id): int(o.signal_id) for o in orders if o.signal_id is not None}
    if not order_to_signal:
        return {}
    fills = session.scalars(
        select(Fill).where(Fill.order_id.in_(sorted(order_to_signal)))
    ).all()
    by_signal: dict[int, float] = {}
    for fill in fills:
        sid = order_to_signal.get(int(fill.order_id))
        if sid is None:
            continue
        by_signal[sid] = by_signal.get(sid, 0.0) + float(fill.fee or 0.0)
    return by_signal


# ---------------------------------------------------------------------------
# Position -> TradeRecord
# ---------------------------------------------------------------------------

def trade_from_position(
    position: Position,
    *,
    signal: SignalRow | None = None,
    strategy_name: str = "unknown",
    strategy_version: str = "0",
    entry_index: int = 0,
    exit_index: int = 1,
    exit_reason: str = "closed",
    fees: float = 0.0,
) -> TradeRecord:
    """Build a :class:`TradeRecord` from one closed ``positions`` row.

    The fields are taken from the stored row: entry/exit price, quantity,
    stop, targets, realized PnL and timestamps. Derived fields (risk per unit,
    R multiple, planned RR, bars held) are arithmetic from those stored values;
    when the stop is missing (no risk distance recorded) they are 0 instead of
    being guessed.
    """
    entry_price = float(position.entry_price)
    exit_price = float(position.exit_price) if position.exit_price is not None else entry_price
    quantity = float(position.quantity or 0.0)
    stop = float(position.stop_loss) if position.stop_loss is not None else entry_price
    risk_per_unit = abs(entry_price - stop)
    risk_amount = risk_per_unit * quantity
    net_pnl = float(position.realized_pnl or 0.0)
    r_multiple = net_pnl / risk_amount if risk_amount > 0 else 0.0

    tp1 = float(position.tp1) if position.tp1 is not None else 0.0
    tp2 = float(position.tp2) if position.tp2 is not None else 0.0
    tp3 = float(position.tp3) if position.tp3 is not None else 0.0
    planned_rr = 0.0
    if signal is not None and signal.rr is not None:
        planned_rr = float(signal.rr)
    elif tp1 > 0 and risk_per_unit > 0:
        planned_rr = abs(tp1 - entry_price) / risk_per_unit

    direction = Direction(str(position.direction).lower())
    entry_time = _as_utc(position.opened_at) or datetime.now(timezone.utc)
    exit_time = _as_utc(position.closed_at) or entry_time
    bars_held = 0
    if signal is not None:
        tf_seconds = _timeframe_seconds(signal.timeframe)
        if tf_seconds:
            bars_held = max(0, int((exit_time - entry_time).total_seconds() // tf_seconds))
    timeframe = signal.timeframe if signal is not None else None
    rationale = signal.rationale if (signal is not None and isinstance(signal.rationale, dict)) else {}

    return TradeRecord(
        symbol=str(position.symbol),
        strategy_id=strategy_name,
        strategy_version=str(strategy_version),
        direction=direction,
        entry_index=int(entry_index),
        entry_time=entry_time,
        entry_price=entry_price,
        initial_stop=stop,
        final_stop=stop,
        take_profit_1=tp1,
        take_profit_2=tp2,
        take_profit_3=tp3,
        planned_rr=planned_rr,
        quantity=quantity,
        risk_per_unit=risk_per_unit,
        risk_amount=risk_amount,
        notional=entry_price * quantity,
        exit_index=int(exit_index),
        exit_time=exit_time,
        exits=(),
        entry_fee=fees / 2.0,
        exit_fees=fees / 2.0,
        fees=fees,
        gross_pnl=net_pnl + fees,
        net_pnl=net_pnl,
        r_multiple=r_multiple,
        mae=0.0,
        mfe=0.0,
        mae_r=0.0,
        mfe_r=0.0,
        bars_held=bars_held,
        exit_reason=exit_reason,
        rationale={
            "signal_id": int(position.signal_id) if position.signal_id is not None else None,
            "position_id": int(position.id) if position.id is not None else None,
            "timeframe": timeframe,
            "regime": rationale.get("regime") if isinstance(rationale, dict) else None,
            "setup_bucket": rationale.get("setup_bucket") if isinstance(rationale, dict) else None,
        },
    )


def positions_to_trades(
    session: Session,
    rows: Iterable[tuple[Position, SignalRow | None, str, int | None]],
) -> list[TradeRecord]:
    """Convert loaded closed-position rows into TradeRecords (ordered)."""
    rows = list(rows)
    exit_reasons = _load_exit_reasons(session, [int(p.id) for p, *_ in rows if p.id is not None])
    fee_map = _position_fees(
        session, [int(p.signal_id) for p, *_ in rows if p.signal_id is not None]
    )
    trades: list[TradeRecord] = []
    for idx, (pos, signal, strategy_name, strategy_version) in enumerate(rows):
        pid = int(pos.id) if pos.id is not None else -1
        fees = fee_map.get(int(pos.signal_id), 0.0) if pos.signal_id is not None else 0.0
        trades.append(
            trade_from_position(
                pos,
                signal=signal,
                strategy_name=strategy_name,
                strategy_version=str(strategy_version) if strategy_version is not None else "0",
                entry_index=idx,
                exit_index=idx + 1,
                exit_reason=exit_reasons.get(pid, "closed"),
                fees=fees,
            )
        )
    return trades


def load_trades(
    session: Session,
    *,
    strategy_name: str | None = None,
    symbol: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[TradeRecord]:
    """Closed positions in the window as TradeRecords, ordered by close time."""
    rows = load_closed_positions(
        session, strategy_name=strategy_name, symbol=symbol, since=since, until=until
    )
    return positions_to_trades(session, rows)


# ---------------------------------------------------------------------------
# Exposure and periods
# ---------------------------------------------------------------------------

def compute_exposure(
    snapshot_times: Sequence[datetime],
    positions: Sequence[Position],
) -> tuple[int, int, float | None]:
    """Count snapshots with an open position; returns (in_market, total, fraction).

    A position counts at a snapshot timestamp ``t`` when
    ``opened_at <= t`` and (it is still open, or ``t < closed_at``).
    """
    total = len(snapshot_times)
    if total == 0:
        return 0, 0, None
    intervals = []
    for pos in positions:
        opened = _as_utc(pos.opened_at)
        if opened is None:
            continue
        closed = _as_utc(pos.closed_at)
        intervals.append((opened, closed))
    in_market = 0
    for ts in snapshot_times:
        t = _as_utc(ts)
        assert t is not None
        if any(opened <= t and (closed is None or t < closed) for opened, closed in intervals):
            in_market += 1
    return in_market, total, in_market / total


def periods_per_year_from_times(times: Sequence[datetime], default: float = 252.0) -> float:
    """Bars per year implied by the snapshot spacing; default when too few points."""
    stamps = sorted(_as_utc(t) for t in times if t is not None)
    if len(stamps) < 2:
        return default
    span = (stamps[-1] - stamps[0]).total_seconds()  # type: ignore[operator]
    if span <= 0:
        return default
    avg_step = span / (len(stamps) - 1)
    if avg_step <= 0:
        return default
    return 365.0 * 24.0 * 3600.0 / avg_step


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LiveEvaluation:
    """Computed live performance report plus sample sizes and data counts."""

    report_type: str
    strategy_name: str | None
    symbol: str | None
    window_start: datetime | None
    window_end: datetime | None
    trade_count: int
    sample_size: int
    min_sample: int
    insufficient_data: bool
    metrics: dict[str, Any]
    counts: dict[str, int]
    equity_points: int
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_type": self.report_type,
            "strategy_name": self.strategy_name,
            "symbol": self.symbol,
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "trade_count": self.trade_count,
            "sample_size": self.sample_size,
            "min_sample": self.min_sample,
            "insufficient_data": self.insufficient_data,
            "metrics": self.metrics,
            "counts": self.counts,
            "equity_points": self.equity_points,
            "notes": list(self.notes),
        }


def _count_rows(
    session: Session,
    *,
    strategy_name: str | None,
    symbol: str | None,
    since: datetime | None,
    until: datetime | None,
) -> dict[str, int]:
    signals = list(session.scalars(select(SignalRow).order_by(SignalRow.id.asc())).all())
    if symbol:
        signals = [s for s in signals if s.symbol == symbol]
    signals = [s for s in signals if _in_window(s.created_at, since, until)]
    if strategy_name:
        strategy_ids = {
            int(r.id)
            for r in session.scalars(
                select(StrategyRow).where(StrategyRow.name == strategy_name)
            ).all()
        }
        signals = [s for s in signals if int(s.strategy_id) in strategy_ids]
    signal_ids = {int(s.id) for s in signals if s.id is not None}

    orders = list(session.scalars(select(Order).order_by(Order.id.asc())).all())
    if symbol:
        orders = [o for o in orders if o.symbol == symbol]
    orders = [o for o in orders if _in_window(o.created_at, since, until)]
    if strategy_name:
        orders = [
            o for o in orders if o.signal_id is not None and int(o.signal_id) in signal_ids
        ]
    order_ids = {int(o.id) for o in orders if o.id is not None}

    fills = list(session.scalars(select(Fill).order_by(Fill.id.asc())).all())
    fills = [
        f for f in fills
        if int(f.order_id) in order_ids and _in_window(f.filled_at, since, until)
    ]

    positions = list(session.scalars(select(Position).order_by(Position.id.asc())).all())
    if symbol:
        positions = [p for p in positions if p.symbol == symbol]
    if strategy_name:
        positions = [
            p for p in positions if p.signal_id is not None and int(p.signal_id) in signal_ids
        ]
    closed = [
        p for p in positions
        if p.status == PositionStatus.CLOSED.value and _in_window(p.closed_at, since, until)
    ]
    open_positions = [p for p in positions if p.status == PositionStatus.OPEN.value]
    outcome_signals = [
        s for s in signals
        if isinstance(s.rationale, dict) and s.rationale.get("outcome") in ("win", "loss", "expired")
    ]
    return {
        "signals": len(signals),
        "signals_with_outcome": len(outcome_signals),
        "orders": len(orders),
        "fills": len(fills),
        "positions": len(positions),
        "closed_positions": len(closed),
        "open_positions": len(open_positions),
    }


def evaluate_live(
    session: Session,
    *,
    strategy_name: str | None = None,
    symbol: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    min_trades: int = DEFAULT_MIN_TRADES,
    initial_equity: float | None = None,
    equity_source: str | None = None,
) -> LiveEvaluation:
    """Compute the live performance report from recorded rows.

    Trades come from closed positions, the equity curve from
    ``equity_snapshots``, and exposure from the fraction of snapshot times with
    an open position. Below ``min_trades`` closed trades the report is marked
    ``insufficient_data`` with an explicit note; the sample size is always shown.
    """
    if min_trades < 1:
        raise ValueError("min_trades must be at least 1")
    rows = load_closed_positions(
        session, strategy_name=strategy_name, symbol=symbol, since=since, until=until
    )
    trades = positions_to_trades(session, rows)
    snapshots = load_equity_snapshots(
        session, since=since, until=until, source=equity_source
    )
    equity = [float(s.equity) for s in snapshots]
    counts = _count_rows(
        session, strategy_name=strategy_name, symbol=symbol, since=since, until=until
    )

    # all positions overlapping the window for exposure
    all_positions = list(session.scalars(select(Position).order_by(Position.id.asc())).all())
    if symbol:
        all_positions = [p for p in all_positions if p.symbol == symbol]
    if strategy_name:
        allowed_signal_ids = {
            int(row.id)
            for row in session.scalars(select(SignalRow)).all()
            if int(row.strategy_id) in {
                int(r.id)
                for r in session.scalars(
                    select(StrategyRow).where(StrategyRow.name == strategy_name)
                ).all()
            }
        }
        all_positions = [
            p for p in all_positions
            if p.signal_id is not None and int(p.signal_id) in allowed_signal_ids
        ]
    snap_times = [_as_utc(s.ts) for s in snapshots]
    in_market, total_bars, _ = compute_exposure(
        [t for t in snap_times if t is not None], all_positions
    )
    periods = periods_per_year_from_times([t for t in snap_times if t is not None])

    performance = summarize(
        trades,
        equity,
        initial_equity=initial_equity,
        bars=total_bars if total_bars else None,
        in_market_bars=in_market if total_bars else None,
        periods_per_year=periods,
    )
    metrics = performance.to_dict()
    trade_count = len(trades)
    insufficient = trade_count < min_trades
    notes: list[str] = []
    if insufficient:
        notes.append(
            f"insufficient data: {trade_count} closed trade(s), minimum {min_trades}; "
            "metrics are shown for the sample size above and are not significant"
        )
    if total_bars == 0:
        notes.append("no equity snapshots in window: drawdown, Sharpe and exposure are undefined")
    if trade_count and total_bars == 0:
        notes.append("equity curve missing; final equity and total return not computed")

    return LiveEvaluation(
        report_type="live",
        strategy_name=strategy_name,
        symbol=symbol,
        window_start=_as_utc(since),
        window_end=_as_utc(until),
        trade_count=trade_count,
        sample_size=trade_count,
        min_sample=min_trades,
        insufficient_data=insufficient,
        metrics=metrics,
        counts=counts,
        equity_points=len(snapshots),
        notes=tuple(notes),
    )


def persist_evaluation(
    session: Session,
    evaluation: LiveEvaluation,
    *,
    report_type: str | None = None,
    payload: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> EvalReport:
    """Persist an evaluation as an ``eval_reports`` row and flush."""
    row = EvalReport(
        report_type=report_type or evaluation.report_type,
        strategy_name=evaluation.strategy_name,
        symbol=evaluation.symbol,
        window_start=evaluation.window_start,
        window_end=evaluation.window_end,
        trade_count=evaluation.trade_count,
        sample_size=evaluation.sample_size,
        insufficient_data=evaluation.insufficient_data,
        metrics=dict(evaluation.metrics),
        payload=dict(payload) if payload is not None else evaluation.to_dict(),
        created_at=_as_utc(created_at) or datetime.now(timezone.utc),
    )
    session.add(row)
    session.flush()
    return row


__all__ = [
    "DEFAULT_MIN_TRADES",
    "LiveEvaluation",
    "compute_exposure",
    "evaluate_live",
    "load_closed_positions",
    "load_equity_snapshots",
    "load_trades",
    "periods_per_year_from_times",
    "persist_evaluation",
    "positions_to_trades",
    "trade_from_position",
]
