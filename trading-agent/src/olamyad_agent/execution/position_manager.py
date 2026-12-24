"""Position manager (Phase 5a).

Monitors open positions against incoming bars for exits the broker cannot see
by itself (signal invalidation and signal expiry), and turns a closed position
into records:

- updates the ``positions`` row (status, exit price, realized PnL);
- writes an ``equity_snapshots`` row (balance, equity, unrealized, realized
  PnL for the day, source ``paper``);
- records the signal outcome (``win`` / ``loss`` / ``expired``) through the
  Phase 4 confidence path, which feeds the win-rate sample;
- writes audit entries and emits a ``position_closed`` notification.

Stop-loss, take-profit and trailing exits are handled by the broker; the OMS
calls :meth:`PositionManager.record_close` for those once the broker reports
the position closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..data.schemas import Candle
from ..db.models import (
    AuditLog,
    EquitySnapshot,
    Position,
    PositionStatus,
    Signal as SignalRow,
)
from ..notifications.base import NotificationEvent, NotificationKind, Notifier
from ..signals.confidence import record_signal_outcome
from ..signals.models import Outcome


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ExitCheck:
    should_close: bool
    reason: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class ClosedPositionResult:
    position_id: int
    symbol: str
    realized_pnl: float
    outcome: Outcome | None
    reason: str
    exit_price: float
    ts: datetime
    equity: float
    balance: float


class PositionManager:
    """Bar-level exit rules and close accounting for open positions."""

    def __init__(
        self,
        session: Session,
        *,
        notifier: Notifier | None = None,
        source: str = "paper",
    ) -> None:
        self.session = session
        self.notifier = notifier
        self.source = source

    # -- bar monitoring -----------------------------------------------------
    def check_bar_exit(
        self,
        position: Position,
        signal: SignalRow | None,
        candle: Candle,
        *,
        bar_close_time: datetime,
    ) -> ExitCheck:
        """Invalidation first (conservative bar extreme), then expiry."""
        if signal is None:
            return ExitCheck(should_close=False)
        invalidation = signal.invalidation
        if invalidation is not None:
            level = float(invalidation)
            direction = str(position.direction).lower()
            if direction == "long" and candle.low <= level:
                return ExitCheck(
                    True,
                    "invalidated",
                    f"bar low {candle.low} crossed invalidation {level}",
                )
            if direction == "short" and candle.high >= level:
                return ExitCheck(
                    True,
                    "invalidated",
                    f"bar high {candle.high} crossed invalidation {level}",
                )
        expires_at = signal.expires_at
        if expires_at is not None and _as_utc(bar_close_time) >= _as_utc(expires_at):
            return ExitCheck(
                True,
                "expired",
                f"bar close {_as_utc(bar_close_time).isoformat()} at/after expiry {_as_utc(expires_at).isoformat()}",
            )
        return ExitCheck(should_close=False)

    # -- close accounting ---------------------------------------------------
    def record_close(
        self,
        position: Position,
        *,
        ts: datetime,
        exit_price: float,
        realized_pnl: float,
        reason: str,
        balance: float,
        equity: float,
        unrealized_pnl: float | None = None,
        broker_position_id: str | None = None,
        detail: str | None = None,
    ) -> ClosedPositionResult:
        ts = _as_utc(ts)
        position.status = PositionStatus.CLOSED.value
        position.closed_at = ts
        position.exit_price = float(exit_price)
        position.realized_pnl = float(realized_pnl)
        position.updated_at = ts
        self.session.add(position)
        self.session.flush()

        realized_day = self._realized_pnl_for_day(ts)
        if unrealized_pnl is None:
            unrealized_pnl = float(equity) - float(balance)
        snapshot = self._upsert_equity_snapshot(
            ts=ts,
            equity=float(equity),
            balance=float(balance),
            unrealized_pnl=float(unrealized_pnl),
            realized_pnl_day=realized_day,
        )

        signal_row = self.session.get(SignalRow, position.signal_id) if position.signal_id else None
        outcome: Outcome | None = None
        outcome_detail = detail or f"closed at {exit_price} reason={reason} pnl={realized_pnl:.8f}"
        if signal_row is not None:
            mapped = self._outcome_for(reason, float(realized_pnl))
            outcome = record_signal_outcome(
                self.session, signal_row, mapped, ts=ts, detail=outcome_detail
            )

        payload = {
            "position_id": int(position.id),
            "symbol": position.symbol,
            "direction": position.direction,
            "entry_price": float(position.entry_price) if position.entry_price is not None else None,
            "exit_price": float(exit_price),
            "realized_pnl": float(realized_pnl),
            "reason": reason,
            "outcome": outcome.value if outcome is not None else None,
            "broker_position_id": broker_position_id,
            "equity": float(equity),
            "balance": float(balance),
            "equity_snapshot_id": int(snapshot.id),
        }
        self.session.add(
            AuditLog(
                ts=ts,
                category="order_event",
                actor="position_manager",
                action="position_closed",
                entity_type="position",
                entity_id=str(position.id),
                payload=payload,
                reason=reason,
            )
        )
        self.session.flush()

        if self.notifier is not None:
            self.notifier.notify(
                NotificationEvent(
                    kind=NotificationKind.POSITION_CLOSED,
                    message=(
                        f"{position.symbol} {position.direction} closed ({reason}) "
                        f"pnl {realized_pnl:+.4f}"
                    ),
                    payload=payload,
                    ts=ts,
                    severity="info",
                )
            )

        return ClosedPositionResult(
            position_id=int(position.id),
            symbol=position.symbol,
            realized_pnl=float(realized_pnl),
            outcome=outcome,
            reason=reason,
            exit_price=float(exit_price),
            ts=ts,
            equity=float(equity),
            balance=float(balance),
        )

    @staticmethod
    def _outcome_for(reason: str, realized_pnl: float) -> Outcome:
        if reason == "expired":
            return Outcome.EXPIRED
        if realized_pnl > 0:
            return Outcome.WIN
        if realized_pnl < 0:
            return Outcome.LOSS
        return Outcome.EXPIRED

    def _realized_pnl_for_day(self, ts: datetime) -> float:
        day = _as_utc(ts).date()
        rows = self.session.scalars(
            select(Position).where(
                Position.status == PositionStatus.CLOSED.value,
                Position.closed_at.is_not(None),
            )
        ).all()
        total = 0.0
        for row in rows:
            closed_at = _as_utc(row.closed_at)
            if closed_at.date() == day and row.realized_pnl is not None:
                total += float(row.realized_pnl)
        return total

    def _upsert_equity_snapshot(
        self,
        *,
        ts: datetime,
        equity: float,
        balance: float,
        unrealized_pnl: float,
        realized_pnl_day: float,
    ) -> EquitySnapshot:
        existing: EquitySnapshot | None = None
        for row in self.session.scalars(
            select(EquitySnapshot).where(EquitySnapshot.source == self.source)
        ).all():
            if _as_utc(row.ts) == ts:
                existing = row
                break
        if existing is not None:
            existing.equity = equity
            existing.balance = balance
            existing.unrealized_pnl = unrealized_pnl
            existing.realized_pnl_day = realized_pnl_day
            self.session.add(existing)
            self.session.flush()
            return existing
        snapshot = EquitySnapshot(
            ts=ts,
            equity=equity,
            balance=balance,
            unrealized_pnl=unrealized_pnl,
            realized_pnl_day=realized_pnl_day,
            source=self.source,
        )
        self.session.add(snapshot)
        self.session.flush()
        return snapshot


__all__ = [
    "ClosedPositionResult",
    "ExitCheck",
    "PositionManager",
]
