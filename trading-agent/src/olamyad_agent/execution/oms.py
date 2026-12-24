"""Order Management System (Phase 5a).

Consumes approved :class:`OrderIntentDecision` objects (pending ``orders`` rows
created by ``signals.order_intent.create_order_intent``), applies the operating
mode, duplicate/conflict guard, kill switch and reconciliation halt, sends the
order to a :class:`Broker`, and records everything:

- ``orders`` status transitions (pending -> submitted -> filled/rejected),
  using the existing ``idempotency_key`` as the broker client order id;
- ``fills`` (entry fills and each TP/SL exit fill, with unique venue fill ids);
- ``positions`` opened on fill and closed when the broker reports the position
  closed or the position manager closes it (invalidation / expiry);
- ``equity_snapshots`` and signal outcome updates through the position manager;
- ``audit_log`` entries for every decision and event;
- notifications through the injected :class:`Notifier`.

Reconciliation compares internal DB state with broker state; any mismatch
halts new entries and raises an :class:`OMSAlert` (also sent as a
``reconciliation_mismatch`` notification).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..data.schemas import Candle, Timeframe
from ..db.models import (
    AuditLog,
    Fill,
    Order,
    OrderSide,
    OrderStatus,
    Position,
    PositionStatus,
    Signal as SignalRow,
)
from ..notifications.base import NotificationEvent, NotificationKind, Notifier
from ..risk.kill_switch import engage_kill_switch, is_kill_switch_engaged
from ..signals.lifecycle import can_transition, transition_signal
from ..signals.order_intent import OrderIntentDecision
from .broker import (
    Broker,
    BrokerError,
    BrokerOrder,
    BrokerOrderRequest,
    BrokerPosition,
    TrailingSpec,
)
from .modes import (
    ExecutionMode,
    get_execution_mode,
)
from .position_manager import ClosedPositionResult, PositionManager

ACTIVE_ORDER_STATUSES = (
    OrderStatus.PENDING.value,
    OrderStatus.SUBMITTED.value,
    OrderStatus.PARTIALLY_FILLED.value,
)
TERMINAL_ORDER_STATUSES = (
    OrderStatus.FILLED.value,
    OrderStatus.CANCELLED.value,
    OrderStatus.REJECTED.value,
)

STATUS_AWAITING_APPROVAL = "awaiting_approval"
STATUS_FILLED = "filled"
STATUS_SUBMITTED = "submitted"
STATUS_DUPLICATE = "duplicate"
STATUS_BLOCKED = "blocked"
STATUS_REJECTED = "rejected"
STATUS_CANCELLED = "cancelled"
STATUS_ALREADY_TERMINAL = "already_terminal"
STATUS_CLOSED = "closed"
STATUS_OVERRIDE_EXPIRED = "override_expired"
STATUS_OVERRIDE_UNAVAILABLE = "override_unavailable"


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class OMSAlert:
    kind: str
    message: str
    details: tuple[str, ...] = ()
    ts: datetime | None = None


@dataclass(frozen=True)
class ReconciliationReport:
    ok: bool
    mismatches: tuple[str, ...]
    alert: OMSAlert | None
    halted: bool


@dataclass(frozen=True)
class ExecutionResult:
    status: str
    order_id: int | None = None
    broker_order_id: str | None = None
    position_id: int | None = None
    fill_ids: tuple[str, ...] = ()
    reason: str | None = None
    order_status: str | None = None
    alert: OMSAlert | None = None
    override_deadline: datetime | None = None


class OMS:
    """Order management with modes, guards, audit trail and reconciliation."""

    def __init__(
        self,
        session: Session,
        broker: Broker,
        *,
        notifier: Notifier | None = None,
        venue: str = "paper",
        source: str = "paper",
        allocations: tuple[float, float, float] = (0.4, 0.3, 0.3),
        trailing: TrailingSpec | None = None,
        breakeven_after_tp1: bool = False,
        override_window_seconds: int = 60,
        one_position_per_symbol: bool = True,
    ) -> None:
        self.session = session
        self.broker = broker
        self.notifier = notifier
        self.venue = venue
        self.source = source
        self.allocations = allocations
        self.trailing = trailing
        self.breakeven_after_tp1 = breakeven_after_tp1
        self.override_window_seconds = int(override_window_seconds)
        self.one_position_per_symbol = one_position_per_symbol
        self.position_manager = PositionManager(session, notifier=notifier, source=source)
        self.reconciliation_halted = False
        self.alerts: list[OMSAlert] = []
        self.last_alert: OMSAlert | None = None
        self._position_links: dict[int, str] = {}
        self._order_positions: dict[int, int] = {}
        self._override_deadlines: dict[int, datetime] = {}
        self.last_close: ClosedPositionResult | None = None

    # -- low-level audit / notify -------------------------------------------
    def _audit(
        self,
        action: str,
        *,
        category: str = "order_event",
        entity_type: str | None = "order",
        entity_id: object | None = None,
        payload: dict | None = None,
        reason: str | None = None,
        ts: datetime | None = None,
        actor: str = "oms",
    ) -> None:
        self.session.add(
            AuditLog(
                ts=_as_utc(ts),
                category=category,
                actor=actor,
                action=action,
                entity_type=entity_type,
                entity_id=None if entity_id is None else str(entity_id),
                payload=dict(payload or {}),
                reason=reason,
            )
        )
        self.session.flush()

    def _notify(
        self,
        kind: NotificationKind,
        message: str,
        payload: dict | None = None,
        *,
        ts: datetime | None = None,
        severity: str = "info",
    ) -> NotificationEvent | None:
        if self.notifier is None:
            return None
        event = NotificationEvent(
            kind=kind,
            message=message,
            payload=dict(payload or {}),
            ts=_as_utc(ts),
            severity=severity,
        )
        self.notifier.notify(event)
        return event

    def _halt_broker_error(
        self,
        *,
        stage: str,
        exc: Exception,
        ts: datetime,
        order: Order | None = None,
    ) -> ExecutionResult | None:
        """Broker call raised unexpectedly: engage kill switch, audit, reject order.

        A broker outage (connection error, timeout, unexpected exception) is
        not an ordinary validation rejection. The order is marked rejected so
        no pending row becomes a ghost order on retry, the persistent kill
        switch stops all new entries, and both the broker error and the kill
        switch engage are audited and notified.
        """
        detail = f"{type(exc).__name__}: {exc}"
        engage_kill_switch(self.session, f"broker error ({stage}): {detail}", actor="oms")
        payload: dict[str, object] = {"stage": stage, "error": detail}
        if order is not None:
            payload.update(
                {
                    "order_id": int(order.id),
                    "signal_id": order.signal_id,
                    "symbol": order.symbol,
                    "side": order.side,
                }
            )
        self._audit(
            "broker_error",
            category="order_event",
            entity_type="order" if order is not None else "system_state",
            entity_id=order.id if order is not None else 1,
            payload=payload,
            reason="broker_unavailable",
            ts=ts,
        )
        self._notify(
            NotificationKind.KILL_SWITCH,
            f"kill switch engaged: broker error during {stage}",
            payload,
            ts=ts,
            severity="critical",
        )
        if order is None:
            return None
        return self._reject_order(
            order,
            ts,
            reason="broker_unavailable",
            detail=detail,
            notify_kind=NotificationKind.ORDER_REJECTED,
        )

    def _reconcile_broker_error(self, exc: Exception, ts: datetime) -> ReconciliationReport:
        detail = f"{type(exc).__name__}: {exc}"
        message = f"broker unavailable during reconciliation: {detail}"
        self.reconciliation_halted = True
        alert = OMSAlert(
            kind="reconciliation_mismatch",
            message=f"reconciliation failed: {message}; new entries halted",
            details=(message,),
            ts=ts,
        )
        self.alerts.append(alert)
        self.last_alert = alert
        self._audit(
            "reconciliation_mismatch",
            entity_type="system_state",
            entity_id="1",
            payload={"mismatches": [message], "halted": True, "error": detail},
            reason="broker_unavailable",
            ts=ts,
        )
        self._notify(
            NotificationKind.RECONCILIATION_MISMATCH,
            alert.message,
            {"mismatches": [message]},
            ts=ts,
            severity="critical",
        )
        return ReconciliationReport(ok=False, mismatches=(message,), alert=alert, halted=True)

    # -- notifications from outside the order path --------------------------
    def announce_new_signal(self, signal: SignalRow, *, ts: datetime | None = None) -> NotificationEvent | None:
        payload = {
            "signal_id": int(signal.id) if signal.id is not None else None,
            "symbol": signal.symbol,
            "direction": signal.direction,
            "timeframe": signal.timeframe,
            "entry_zone_low": signal.entry_zone_low,
            "entry_zone_high": signal.entry_zone_high,
            "stop_loss": signal.stop_loss,
            "tp1": signal.tp1,
            "tp2": signal.tp2,
            "tp3": signal.tp3,
            "rr": signal.rr,
            "status": signal.status,
        }
        rationale = signal.rationale if isinstance(signal.rationale, dict) else {}
        if rationale.get("setup_bucket"):
            payload["setup_bucket"] = rationale.get("setup_bucket")
        return self._notify(
            NotificationKind.NEW_SIGNAL,
            f"new {signal.direction} signal on {signal.symbol} ({signal.timeframe})",
            payload,
            ts=ts or _as_utc(signal.created_at),
        )

    def record_risk_rejection(self, decision: OrderIntentDecision, *, ts: datetime | None = None) -> NotificationEvent | None:
        if decision.approved:
            raise ValueError("decision is approved; only rejected intents raise a risk alert")
        payload = {
            "signal_id": decision.signal_id,
            "idempotency_key": decision.idempotency_key,
            "symbol": decision.symbol,
            "side": decision.side,
            "rejection_codes": list(decision.rejection_codes),
            "primary_code": decision.primary_code,
        }
        when = _as_utc(ts)
        self._audit(
            "risk_limit_reached",
            category="decision",
            entity_type="signal",
            entity_id=decision.signal_id,
            payload=payload,
            reason=decision.primary_code,
            ts=when,
        )
        return self._notify(
            NotificationKind.RISK_LIMIT_REACHED,
            f"order intent rejected: {decision.primary_code or 'risk_limit'}",
            payload,
            ts=when,
            severity="warning",
        )

    # -- approval helpers ---------------------------------------------------
    def _has_approval(self, order_id: int) -> bool:
        row = self.session.scalars(
            select(AuditLog).where(
                AuditLog.action == "order_approved",
                AuditLog.entity_type == "order",
                AuditLog.entity_id == str(order_id),
            )
        ).first()
        return row is not None

    def _load_order(self, order_id: int) -> Order:
        order = self.session.get(Order, int(order_id))
        if order is None:
            raise ValueError(f"unknown order {order_id}")
        return order

    def _duplicate_result(self, order: Order) -> ExecutionResult:
        position_id = self._order_positions.get(int(order.id))
        return ExecutionResult(
            status=STATUS_DUPLICATE,
            order_id=int(order.id),
            broker_order_id=order.broker_order_id,
            position_id=position_id,
            order_status=order.status,
            reason="already_submitted",
        )

    # -- submission ---------------------------------------------------------
    def submit_intent(self, decision: OrderIntentDecision, *, now: datetime | None = None) -> ExecutionResult:
        """Handle one approved (or duplicate) order intent from the risk gate."""
        if not getattr(decision, "approved", False) or getattr(decision, "order_id", None) is None:
            raise ValueError("OMS accepts only approved order intents with a persisted order id")
        order = self._load_order(int(decision.order_id))
        ts = _as_utc(now)

        if order.broker_order_id is not None or order.status in (
            OrderStatus.SUBMITTED.value,
            OrderStatus.PARTIALLY_FILLED.value,
            OrderStatus.FILLED.value,
        ):
            return self._duplicate_result(order)
        if order.status in (OrderStatus.REJECTED.value, OrderStatus.CANCELLED.value):
            return ExecutionResult(
                status=STATUS_ALREADY_TERMINAL,
                order_id=int(order.id),
                order_status=order.status,
                reason=f"order already {order.status}",
            )

        if is_kill_switch_engaged(self.session):
            return self._reject_order(
                order, ts, reason="kill_switch", detail="kill switch engaged; new entries halted", notify_kind=NotificationKind.KILL_SWITCH
            )
        if self.reconciliation_halted:
            return self._reject_order(
                order,
                ts,
                reason="reconciliation_halt",
                detail="reconciliation mismatch; new entries halted until cleared",
                notify_kind=NotificationKind.RISK_LIMIT_REACHED,
            )

        mode = get_execution_mode(self.session)
        if mode is ExecutionMode.MANUAL_APPROVAL and not self._has_approval(int(order.id)):
            self._audit(
                "order_awaiting_approval",
                category="decision",
                entity_type="order",
                entity_id=order.id,
                payload={
                    "order_id": int(order.id),
                    "signal_id": order.signal_id,
                    "symbol": order.symbol,
                    "side": order.side,
                    "quantity": float(order.quantity),
                    "mode": mode.value,
                },
                ts=ts,
            )
            return ExecutionResult(
                status=STATUS_AWAITING_APPROVAL,
                order_id=int(order.id),
                order_status=order.status,
                reason="manual_approval_required",
            )
        return self._execute(order, ts, mode)

    def approve(self, order_id: int, *, now: datetime | None = None) -> ExecutionResult:
        """Explicit approval for a pending order intent (manual approval mode)."""
        order = self._load_order(order_id)
        ts = _as_utc(now)
        if order.broker_order_id is not None or order.status in (
            OrderStatus.SUBMITTED.value,
            OrderStatus.PARTIALLY_FILLED.value,
            OrderStatus.FILLED.value,
        ):
            return self._duplicate_result(order)
        if order.status in (OrderStatus.REJECTED.value, OrderStatus.CANCELLED.value):
            return ExecutionResult(
                status=STATUS_ALREADY_TERMINAL,
                order_id=int(order.id),
                order_status=order.status,
                reason=f"order already {order.status}",
            )
        if is_kill_switch_engaged(self.session):
            return self._reject_order(
                order, ts, reason="kill_switch", detail="kill switch engaged; approval blocked", notify_kind=NotificationKind.KILL_SWITCH
            )
        if self.reconciliation_halted:
            return self._reject_order(
                order,
                ts,
                reason="reconciliation_halt",
                detail="reconciliation mismatch; new entries halted until cleared",
                notify_kind=NotificationKind.RISK_LIMIT_REACHED,
            )
        if not self._has_approval(int(order.id)):
            self._audit(
                "order_approved",
                category="decision",
                entity_type="order",
                entity_id=order.id,
                payload={"order_id": int(order.id), "signal_id": order.signal_id, "symbol": order.symbol},
                ts=ts,
                actor="user",
            )
        return self._execute(order, ts, get_execution_mode(self.session))

    def _execute(self, order: Order, ts: datetime, mode: ExecutionMode) -> ExecutionResult:
        # Duplicate / conflict guard.
        if self.one_position_per_symbol:
            open_db = self.session.scalars(
                select(Position).where(
                    Position.symbol == order.symbol,
                    Position.status == PositionStatus.OPEN.value,
                )
            ).first()
            if open_db is not None:
                return self._reject_order(
                    order,
                    ts,
                    reason="duplicate_position",
                    detail=f"open position {open_db.id} already exists on {order.symbol}",
                )
            try:
                open_broker = [
                    p for p in self.broker.get_positions(open_only=True) if p.symbol == order.symbol
                ]
            except Exception as exc:  # noqa: BLE001 - broker outage must halt cleanly
                return self._halt_broker_error(
                    stage="get_positions", exc=exc, ts=ts, order=order
                )
            if open_broker:
                return self._reject_order(
                    order,
                    ts,
                    reason="duplicate_position",
                    detail=f"broker already holds an open position on {order.symbol}",
                )
        conflicting = self.session.scalars(
            select(Order).where(
                Order.symbol == order.symbol,
                Order.id != order.id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
        ).first()
        if conflicting is not None:
            return self._reject_order(
                order,
                ts,
                reason="conflicting_active_order",
                detail=f"order {conflicting.id} on {order.symbol} is still active ({conflicting.status})",
            )

        signal_row = self.session.get(SignalRow, order.signal_id) if order.signal_id else None
        tp1 = order.take_profit
        tp2 = signal_row.tp2 if signal_row is not None and tp1 is not None else None
        tp3 = signal_row.tp3 if signal_row is not None and tp2 is not None else None
        try:
            request = BrokerOrderRequest(
                symbol=order.symbol,
                side=OrderSide(str(order.side).lower()),
                quantity=float(order.quantity),
                order_type=str(order.order_type or "market"),
                limit_price=order.limit_price,
                stop_loss=order.stop_loss,
                take_profit=tp1,
                take_profit_2=tp2,
                take_profit_3=tp3,
                client_order_id=order.idempotency_key,
                allocations=self.allocations,
                trailing=self.trailing,
                breakeven_after_tp1=self.breakeven_after_tp1,
                ts=ts,
            )
        except BrokerError as exc:
            return self._reject_order(order, ts, reason="invalid_order", detail=str(exc))

        try:
            broker_order = self.broker.submit_order(request)
        except BrokerError as exc:
            return self._reject_order(
                order,
                ts,
                reason="broker_rejected",
                detail=str(exc),
                notify_kind=NotificationKind.ORDER_REJECTED,
            )
        except Exception as exc:  # noqa: BLE001 - connection error / timeout / outage
            return self._halt_broker_error(
                stage="submit_order", exc=exc, ts=ts, order=order
            )

        order.broker_order_id = broker_order.broker_order_id
        order.submitted_at = ts
        order.updated_at = ts
        order.mode = mode.value
        self.session.add(order)
        self._audit(
            "order_submitted",
            category="order",
            entity_type="order",
            entity_id=order.id,
            payload={
                "order_id": int(order.id),
                "broker_order_id": broker_order.broker_order_id,
                "client_order_id": order.idempotency_key,
                "symbol": order.symbol,
                "side": order.side,
                "quantity": float(order.quantity),
                "order_type": order.order_type,
                "mode": mode.value,
            },
            ts=ts,
        )
        if mode is ExecutionMode.SEMI_AUTO:
            self._open_override_window(order, ts)

        if broker_order.status is OrderStatus.FILLED:
            position_row = self._record_entry(order, broker_order, ts)
            return ExecutionResult(
                status=STATUS_FILLED,
                order_id=int(order.id),
                broker_order_id=broker_order.broker_order_id,
                position_id=int(position_row.id) if position_row is not None else None,
                fill_ids=tuple(f.fill_id for f in broker_order.fills),
                order_status=order.status,
                override_deadline=self._override_deadlines.get(int(order.id)),
            )
        if broker_order.status is OrderStatus.REJECTED:
            order.status = OrderStatus.REJECTED.value
            order.updated_at = ts
            self.session.flush()
            self._audit(
                "order_rejected",
                entity_type="order",
                entity_id=order.id,
                payload={"order_id": int(order.id), "reason": "broker_rejected", "detail": broker_order.reject_reason},
                reason="broker_rejected",
                ts=ts,
            )
            self._notify(
                NotificationKind.ORDER_REJECTED,
                f"order {order.id} rejected by broker",
                {"order_id": int(order.id), "reason": "broker_rejected"},
                ts=ts,
                severity="warning",
            )
            return ExecutionResult(
                status=STATUS_REJECTED,
                order_id=int(order.id),
                broker_order_id=broker_order.broker_order_id,
                reason="broker_rejected",
                order_status=order.status,
            )
        order.status = OrderStatus.SUBMITTED.value
        self.session.add(order)
        self.session.flush()
        return ExecutionResult(
            status=STATUS_SUBMITTED,
            order_id=int(order.id),
            broker_order_id=broker_order.broker_order_id,
            order_status=order.status,
            override_deadline=self._override_deadlines.get(int(order.id)),
        )

    def _open_override_window(self, order: Order, ts: datetime) -> None:
        deadline = ts + timedelta(seconds=self.override_window_seconds)
        self._override_deadlines[int(order.id)] = deadline
        self._audit(
            "override_window_opened",
            entity_type="order",
            entity_id=order.id,
            payload={
                "order_id": int(order.id),
                "window_seconds": self.override_window_seconds,
                "deadline": deadline.isoformat(),
            },
            ts=ts,
        )

    def _override_deadline_for(self, order_id: int) -> datetime | None:
        deadline = self._override_deadlines.get(int(order_id))
        if deadline is not None:
            return deadline
        # Survive restarts: recover the last opened window from the audit trail.
        rows = self.session.scalars(
            select(AuditLog)
            .where(
                AuditLog.action == "override_window_opened",
                AuditLog.entity_type == "order",
                AuditLog.entity_id == str(order_id),
            )
            .order_by(AuditLog.id.asc())
        ).all()
        for row in rows:
            raw = (row.payload or {}).get("deadline")
            if raw:
                try:
                    deadline = _as_utc(datetime.fromisoformat(str(raw)))
                except ValueError:
                    continue
        if deadline is not None:
            self._override_deadlines[int(order_id)] = deadline
        return deadline

    def _reject_order(
        self,
        order: Order,
        ts: datetime,
        *,
        reason: str,
        detail: str = "",
        notify_kind: NotificationKind = NotificationKind.RISK_LIMIT_REACHED,
    ) -> ExecutionResult:
        order.status = OrderStatus.REJECTED.value
        order.updated_at = ts
        self.session.add(order)
        self.session.flush()
        payload = {
            "order_id": int(order.id),
            "signal_id": order.signal_id,
            "symbol": order.symbol,
            "side": order.side,
            "reason": reason,
            "detail": detail,
        }
        self._audit(
            "order_rejected",
            entity_type="order",
            entity_id=order.id,
            payload=payload,
            reason=reason,
            ts=ts,
        )
        self._notify(
            notify_kind,
            f"order blocked: {reason} ({order.symbol})",
            payload,
            ts=ts,
            severity="warning",
        )
        status = STATUS_BLOCKED if reason in ("kill_switch", "reconciliation_halt") else STATUS_REJECTED
        return ExecutionResult(
            status=status,
            order_id=int(order.id),
            order_status=order.status,
            reason=reason,
        )

    # -- recording fills and positions --------------------------------------
    def _record_entry(self, order: Order, broker_order: BrokerOrder, ts: datetime) -> Position | None:
        signal_row = self.session.get(SignalRow, order.signal_id) if order.signal_id else None
        existing = None
        if order.signal_id is not None:
            existing = self.session.scalars(
                select(Position).where(Position.signal_id == order.signal_id)
            ).first()
        direction = "long" if str(order.side).lower() == OrderSide.BUY.value else "short"
        entry_price = float(broker_order.avg_fill_price) if broker_order.avg_fill_price is not None else 0.0
        qty = float(broker_order.filled_quantity or order.quantity)
        if existing is None:
            position = Position(
                venue=self.venue,
                symbol=order.symbol,
                direction=direction,
                quantity=qty,
                entry_price=entry_price,
                stop_loss=order.stop_loss,
                tp1=order.take_profit,
                tp2=signal_row.tp2 if signal_row is not None else None,
                tp3=signal_row.tp3 if signal_row is not None else None,
                status=PositionStatus.OPEN.value,
                signal_id=order.signal_id,
                opened_at=ts,
                created_at=ts,
                updated_at=ts,
            )
            self.session.add(position)
            self.session.flush()
        else:
            position = existing
        if broker_order.position_id:
            self._position_links[int(position.id)] = broker_order.position_id
        self._order_positions[int(order.id)] = int(position.id)

        existing_fill_ids = set(
            self.session.scalars(
                select(Fill.venue_fill_id).where(
                    Fill.venue_fill_id.in_([f.fill_id for f in broker_order.fills])
                )
            ).all()
        ) if broker_order.fills else set()
        for fill in broker_order.fills:
            if fill.fill_id in existing_fill_ids:
                continue
            self.session.add(
                Fill(
                    order_id=int(order.id),
                    venue_fill_id=fill.fill_id,
                    quantity=fill.quantity,
                    price=fill.price,
                    fee=fill.fee,
                    fee_currency=fill.fee_currency,
                    filled_at=_as_utc(fill.ts),
                    created_at=ts,
                )
            )
        order.status = OrderStatus.FILLED.value
        order.filled_at = ts
        order.updated_at = ts
        self.session.add(order)
        self.session.flush()

        self._audit(
            "order_filled",
            entity_type="order",
            entity_id=order.id,
            payload={
                "order_id": int(order.id),
                "broker_order_id": broker_order.broker_order_id,
                "signal_id": order.signal_id,
                "symbol": order.symbol,
                "side": order.side,
                "quantity": qty,
                "price": entry_price,
                "fee": float(broker_order.fee),
                "broker_position_id": broker_order.position_id,
                "position_id": int(position.id),
                "fill_ids": [f.fill_id for f in broker_order.fills],
            },
            ts=ts,
        )
        self._audit(
            "position_opened",
            entity_type="position",
            entity_id=position.id,
            payload={
                "position_id": int(position.id),
                "order_id": int(order.id),
                "signal_id": position.signal_id,
                "symbol": position.symbol,
                "direction": position.direction,
                "quantity": qty,
                "entry_price": entry_price,
                "stop_loss": position.stop_loss,
                "tp1": position.tp1,
                "tp2": position.tp2,
                "tp3": position.tp3,
                "broker_position_id": broker_order.position_id,
            },
            ts=ts,
        )
        if signal_row is not None and can_transition(signal_row.status, "executed"):
            transition_signal(
                self.session,
                signal_row,
                "executed",
                ts=ts,
                reason="order filled",
                actor="oms",
                extra={"order_id": int(order.id), "broker_order_id": broker_order.broker_order_id},
            )
        self._notify(
            NotificationKind.ORDER_FILLED,
            f"{order.symbol} {order.side} {qty:g} filled at {entry_price:.8g}",
            {
                "order_id": int(order.id),
                "broker_order_id": broker_order.broker_order_id,
                "signal_id": order.signal_id,
                "symbol": order.symbol,
                "side": order.side,
                "quantity": qty,
                "price": entry_price,
                "fee": float(broker_order.fee),
                "position_id": int(position.id),
                "broker_position_id": broker_order.position_id,
                "mode": order.mode,
            },
            ts=ts,
        )
        return position

    def _sync_order(self, order: Order, ts: datetime) -> None:
        if not order.broker_order_id:
            return
        try:
            broker_order = self.broker.get_order(order.broker_order_id)
        except BrokerError:
            return
        if broker_order.status is OrderStatus.FILLED and order.status != OrderStatus.FILLED.value:
            self._record_entry(order, broker_order, ts)
            if order.mode == ExecutionMode.SEMI_AUTO.value and int(order.id) not in self._override_deadlines:
                self._open_override_window(order, ts)
        elif order.status == OrderStatus.SUBMITTED.value and broker_order.status in (
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
        ):
            order.status = broker_order.status.value
            order.updated_at = ts
            self.session.add(order)
            self.session.flush()
            self._audit(
                "order_cancelled" if broker_order.status is OrderStatus.CANCELLED else "order_rejected",
                entity_type="order",
                entity_id=order.id,
                payload={"order_id": int(order.id), "broker_order_id": order.broker_order_id},
                ts=ts,
            )

    def _broker_position_for(self, position: Position) -> BrokerPosition | None:
        try:
            all_positions = self.broker.get_positions(open_only=False)
        except TypeError:  # pragma: no cover - simpler broker implementations
            all_positions = self.broker.get_positions()
        linked_id = self._position_links.get(int(position.id))
        if linked_id is not None:
            for bp in all_positions:
                if bp.position_id == linked_id:
                    return bp
            return None
        claimed = {v for k, v in self._position_links.items() if k != int(position.id)}
        direction = str(position.direction).lower()
        for bp in all_positions:
            if (
                bp.symbol == position.symbol
                and bp.direction.value == direction
                and bp.status is PositionStatus.OPEN
                and bp.position_id not in claimed
            ):
                self._position_links[int(position.id)] = bp.position_id
                return bp
        return None

    def _sync_exits(
        self,
        position: Position,
        broker_position: BrokerPosition,
        ts: datetime,
        *,
        reason_override: str | None = None,
        detail: str | None = None,
    ) -> ClosedPositionResult | None:
        fill_ids = [f.fill_id for f in broker_position.fills]
        existing_fill_ids: set[str] = set()
        if fill_ids:
            existing_fill_ids = {
                fid
                for fid in self.session.scalars(
                    select(Fill.venue_fill_id).where(Fill.venue_fill_id.in_(fill_ids))
                ).all()
                if fid is not None
            }
        mode = get_execution_mode(self.session).value
        for fill in broker_position.fills:
            if fill.fill_id in existing_fill_ids:
                continue
            exit_order = self.session.scalars(
                select(Order).where(Order.idempotency_key == f"exit-{int(position.id)}-{fill.fill_id}"[:80])
            ).first()
            if exit_order is None:
                exit_order = Order(
                    signal_id=position.signal_id,
                    idempotency_key=f"exit-{int(position.id)}-{fill.fill_id}"[:80],
                    venue=self.venue,
                    symbol=position.symbol,
                    side=fill.side.value,
                    order_type="market",
                    mode=mode,
                    quantity=fill.quantity,
                    status=OrderStatus.FILLED.value,
                    broker_order_id=fill.broker_order_id,
                    submitted_at=_as_utc(fill.ts),
                    filled_at=_as_utc(fill.ts),
                    created_at=_as_utc(fill.ts),
                    updated_at=_as_utc(fill.ts),
                )
                self.session.add(exit_order)
                self.session.flush()
            self.session.add(
                Fill(
                    order_id=int(exit_order.id),
                    venue_fill_id=fill.fill_id,
                    quantity=fill.quantity,
                    price=fill.price,
                    fee=fill.fee,
                    fee_currency=fill.fee_currency,
                    filled_at=_as_utc(fill.ts),
                    created_at=ts,
                )
            )
            self.session.flush()
            self._audit(
                "position_exit_fill",
                entity_type="position",
                entity_id=position.id,
                payload={
                    "position_id": int(position.id),
                    "exit_order_id": int(exit_order.id),
                    "fill_id": fill.fill_id,
                    "reason": fill.reason,
                    "quantity": fill.quantity,
                    "price": fill.price,
                    "fee": fill.fee,
                    "gross_pnl": fill.gross_pnl,
                },
                ts=ts,
            )

        if broker_position.status is PositionStatus.CLOSED and position.status == PositionStatus.OPEN.value:
            balance = self.broker.get_balance()
            reason = reason_override or broker_position.close_reason or "closed"
            exit_price = broker_position.exit_price
            if exit_price is None:
                exit_price = float(position.entry_price)
            close_ts = _as_utc(broker_position.closed_at or ts)
            result = self.position_manager.record_close(
                position,
                ts=close_ts,
                exit_price=exit_price,
                realized_pnl=broker_position.realized_pnl,
                reason=reason,
                balance=balance.balance,
                equity=balance.equity,
                unrealized_pnl=balance.equity - balance.balance,
                broker_position_id=broker_position.position_id,
                detail=detail,
            )
            self.last_close = result
            return result
        return None

    # -- bar processing -----------------------------------------------------
    def on_candle(
        self,
        symbol: str,
        timeframe: Timeframe | str,
        candle: Candle,
        *,
        now: datetime | None = None,
    ) -> list[ClosedPositionResult]:
        """Apply one closed bar: broker SL/TP/trailing, sync, then invalidation/expiry."""
        tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
        bar_close = _as_utc(candle.ts) + timedelta(seconds=tf.seconds)
        ts = _as_utc(now) if now is not None else bar_close
        closed: list[ClosedPositionResult] = []

        try:
            self.broker.on_candle(symbol, candle)  # type: ignore[attr-defined]
        except SQLAlchemyError:
            raise
        except Exception as exc:  # noqa: BLE001 - broker outage halts cleanly
            self._halt_broker_error(stage="on_candle", exc=exc, ts=ts)
            return closed

        try:
            submitted = self.session.scalars(
                select(Order).where(
                    Order.symbol == symbol,
                    Order.status.in_([OrderStatus.SUBMITTED.value, OrderStatus.PARTIALLY_FILLED.value]),
                    Order.broker_order_id.is_not(None),
                )
            ).all()
            for order in submitted:
                self._sync_order(order, ts)

            open_positions = self.session.scalars(
                select(Position).where(
                    Position.symbol == symbol,
                    Position.status == PositionStatus.OPEN.value,
                )
            ).all()
            for position in open_positions:
                bpos = self._broker_position_for(position)
                if bpos is None:
                    continue
                result = self._sync_exits(position, bpos, ts)
                if result is not None:
                    closed.append(result)

            still_open = self.session.scalars(
                select(Position).where(
                    Position.symbol == symbol,
                    Position.status == PositionStatus.OPEN.value,
                )
            ).all()
            for position in still_open:
                bpos = self._broker_position_for(position)
                if bpos is None or bpos.status is not PositionStatus.OPEN:
                    continue
                signal_row = self.session.get(SignalRow, position.signal_id) if position.signal_id else None
                check = self.position_manager.check_bar_exit(
                    position, signal_row, candle, bar_close_time=ts
                )
                if not check.should_close or check.reason is None:
                    continue
                bpos_after = self.broker.close_position(  # type: ignore[attr-defined]
                    bpos.position_id,
                    ts=ts,
                    price=candle.close,
                    reason=check.reason,
                )
                result = self._sync_exits(
                    position, bpos_after, ts, reason_override=check.reason, detail=check.detail
                )
                if result is not None:
                    closed.append(result)
        except SQLAlchemyError:
            raise
        except Exception as exc:  # noqa: BLE001 - broker outage halts cleanly
            self._halt_broker_error(stage="on_candle", exc=exc, ts=ts)
        return closed

    # -- manual override (semi-auto) ----------------------------------------
    def override_order(self, order_id: int, *, now: datetime | None = None) -> ExecutionResult:
        """Cancel a fresh order or close its position inside the semi-auto window."""
        order = self._load_order(order_id)
        ts = _as_utc(now)
        deadline = self._override_deadline_for(int(order.id))
        if deadline is None:
            return ExecutionResult(
                status=STATUS_OVERRIDE_UNAVAILABLE,
                order_id=int(order.id),
                order_status=order.status,
                reason="no_override_window",
            )
        if ts > deadline:
            self._audit(
                "manual_override_refused",
                entity_type="order",
                entity_id=order.id,
                payload={"order_id": int(order.id), "reason": "override_window_closed", "deadline": deadline.isoformat()},
                ts=ts,
            )
            return ExecutionResult(
                status=STATUS_OVERRIDE_EXPIRED,
                order_id=int(order.id),
                order_status=order.status,
                reason="override_window_closed",
            )

        db_position_id = self._order_positions.get(int(order.id))
        position = self.session.get(Position, db_position_id) if db_position_id else None
        if position is None and order.signal_id is not None:
            position = self.session.scalars(
                select(Position).where(
                    Position.signal_id == order.signal_id,
                    Position.status == PositionStatus.OPEN.value,
                )
            ).first()
        if position is not None and position.status == PositionStatus.OPEN.value:
            bpos = self._broker_position_for(position)
            if bpos is not None and bpos.status is PositionStatus.OPEN:
                bpos_after = self.broker.close_position(  # type: ignore[attr-defined]
                    bpos.position_id, ts=ts, reason="manual_override"
                )
                self._sync_exits(position, bpos_after, ts, reason_override="manual_override")
                self._audit(
                    "manual_override",
                    entity_type="order",
                    entity_id=order.id,
                    payload={
                        "order_id": int(order.id),
                        "position_id": int(position.id),
                        "action": "close_position",
                    },
                    ts=ts,
                    actor="user",
                )
                return ExecutionResult(
                    status=STATUS_CLOSED,
                    order_id=int(order.id),
                    broker_order_id=order.broker_order_id,
                    position_id=int(position.id),
                    order_status=order.status,
                    reason="manual_override",
                )
        if order.broker_order_id and order.status == OrderStatus.SUBMITTED.value:
            self.broker.cancel_order(order.broker_order_id)
            order.status = OrderStatus.CANCELLED.value
            order.updated_at = ts
            self.session.add(order)
            self.session.flush()
            self._audit(
                "manual_override",
                entity_type="order",
                entity_id=order.id,
                payload={"order_id": int(order.id), "action": "cancel_order"},
                ts=ts,
                actor="user",
            )
            return ExecutionResult(
                status=STATUS_CANCELLED,
                order_id=int(order.id),
                broker_order_id=order.broker_order_id,
                order_status=order.status,
                reason="manual_override",
            )
        return ExecutionResult(
            status=STATUS_OVERRIDE_UNAVAILABLE,
            order_id=int(order.id),
            order_status=order.status,
            reason="nothing_to_override",
        )

    # -- kill switch --------------------------------------------------------
    def emergency_stop(self, reason: str, *, actor: str = "user", now: datetime | None = None) -> list[int]:
        """Engage the kill switch and cancel every not-yet-filled order."""
        ts = _as_utc(now)
        engage_kill_switch(self.session, reason, actor=actor)
        cancelled: list[int] = []
        orders = self.session.scalars(
            select(Order).where(
                Order.status.in_([OrderStatus.PENDING.value, OrderStatus.SUBMITTED.value])
            )
        ).all()
        for order in orders:
            if order.status == OrderStatus.SUBMITTED.value and order.broker_order_id:
                try:
                    broker_order = self.broker.cancel_order(order.broker_order_id)
                except BrokerError:
                    broker_order = None
                if broker_order is not None and broker_order.status is OrderStatus.FILLED:
                    self._sync_order(order, ts)
                    continue
            order.status = OrderStatus.CANCELLED.value
            order.updated_at = ts
            self.session.add(order)
            self.session.flush()
            cancelled.append(int(order.id))
            self._audit(
                "order_cancelled",
                entity_type="order",
                entity_id=order.id,
                payload={"order_id": int(order.id), "reason": "kill_switch"},
                reason=reason,
                ts=ts,
                actor=actor,
            )
        payload = {"reason": reason, "actor": actor, "cancelled_orders": cancelled}
        self._notify(
            NotificationKind.KILL_SWITCH,
            f"kill switch engaged: {reason}",
            payload,
            ts=ts,
            severity="critical",
        )
        return cancelled

    # -- reconciliation -----------------------------------------------------
    def _db_remaining_for(self, position: Position) -> float | None:
        if position.signal_id is None:
            return None
        orders = self.session.scalars(
            select(Order).where(Order.signal_id == position.signal_id, Order.status == OrderStatus.FILLED.value)
        ).all()
        if not orders:
            return None
        order_ids = [int(o.id) for o in orders]
        fills = self.session.scalars(select(Fill).where(Fill.order_id.in_(order_ids))).all()
        if not fills:
            return None
        bought = sum(float(f.quantity) for f in fills if self._fill_side(f, order_ids) == OrderSide.BUY.value)
        sold = sum(float(f.quantity) for f in fills if self._fill_side(f, order_ids) == OrderSide.SELL.value)
        if str(position.direction).lower() == "long":
            return bought - sold
        return sold - bought

    def _fill_side(self, fill: Fill, order_ids: list[int]) -> str:
        order = self.session.get(Order, fill.order_id)
        return str(order.side).lower() if order is not None else ""

    def reconcile(self, *, now: datetime | None = None) -> ReconciliationReport:
        ts = _as_utc(now)
        mismatches: list[str] = []
        try:
            broker_positions = self.broker.get_positions(open_only=False)
        except TypeError:  # pragma: no cover
            try:
                broker_positions = self.broker.get_positions()
            except Exception as exc:  # noqa: BLE001
                return self._reconcile_broker_error(exc, ts)
        except Exception as exc:  # noqa: BLE001 - broker outage during reconciliation
            return self._reconcile_broker_error(exc, ts)
        broker_open = [p for p in broker_positions if p.status is PositionStatus.OPEN]
        broker_by_id = {p.position_id: p for p in broker_positions}

        db_open = self.session.scalars(
            select(Position).where(Position.status == PositionStatus.OPEN.value)
        ).all()
        matched: set[str] = set()
        for position in db_open:
            bpos = self._broker_position_for(position)
            if bpos is None:
                mismatches.append(
                    f"internal position {position.id} {position.symbol} {position.direction} missing at broker"
                )
                continue
            if bpos.status is not PositionStatus.OPEN:
                mismatches.append(
                    f"internal position {position.id} {position.symbol} is {bpos.status.value} at broker"
                )
                continue
            matched.add(bpos.position_id)
            if bpos.symbol != position.symbol:
                mismatches.append(f"position {position.id} symbol mismatch {position.symbol} vs {bpos.symbol}")
            if bpos.direction.value != str(position.direction).lower():
                mismatches.append(
                    f"position {position.id} direction mismatch {position.direction} vs {bpos.direction.value}"
                )
            if abs(float(bpos.entry_price) - float(position.entry_price)) > 1e-6:
                mismatches.append(
                    f"position {position.id} entry price mismatch {position.entry_price} vs {bpos.entry_price}"
                )
            expected = self._db_remaining_for(position)
            if expected is not None and abs(expected - bpos.remaining) > 1e-8:
                mismatches.append(
                    f"position {position.id} quantity mismatch internal {expected} vs broker {bpos.remaining}"
                )

        for bpos in broker_open:
            if bpos.position_id not in matched:
                mismatches.append(
                    f"broker position {bpos.position_id} {bpos.symbol} {bpos.direction.value} not tracked internally"
                )

        for order in self.session.scalars(
            select(Order).where(Order.broker_order_id.is_not(None))
        ).all():
            try:
                broker_order = self.broker.get_order(order.broker_order_id)
            except BrokerError:
                mismatches.append(f"order {order.id} ({order.broker_order_id}) missing at broker")
                continue
            except Exception as exc:  # noqa: BLE001 - broker outage during reconciliation
                mismatches.append(
                    f"order {order.id} ({order.broker_order_id}) unavailable at broker: "
                    f"{type(exc).__name__}: {exc}"
                )
                continue
            if broker_order.status.value != order.status:
                mismatches.append(
                    f"order {order.id} status mismatch internal {order.status} vs broker {broker_order.status.value}"
                )
            if broker_order.broker_order_id not in broker_by_id and broker_order.position_id not in broker_by_id:
                # filled order with position already closed is expected; only open positions matter here
                pass

        if mismatches:
            self.reconciliation_halted = True
            alert = OMSAlert(
                kind="reconciliation_mismatch",
                message=f"reconciliation mismatch: {len(mismatches)} issue(s); new entries halted",
                details=tuple(mismatches),
                ts=ts,
            )
            self.alerts.append(alert)
            self.last_alert = alert
            self._audit(
                "reconciliation_mismatch",
                entity_type="system_state",
                entity_id="1",
                payload={"mismatches": mismatches, "halted": True},
                reason="reconciliation_mismatch",
                ts=ts,
            )
            self._notify(
                NotificationKind.RECONCILIATION_MISMATCH,
                alert.message,
                {"mismatches": mismatches},
                ts=ts,
                severity="critical",
            )
            return ReconciliationReport(
                ok=False, mismatches=tuple(mismatches), alert=alert, halted=True
            )
        return ReconciliationReport(ok=True, mismatches=(), alert=None, halted=self.reconciliation_halted)

    def clear_reconciliation_halt(self, *, actor: str = "user", reason: str = "", now: datetime | None = None) -> None:
        if not self.reconciliation_halted:
            return
        ts = _as_utc(now)
        self.reconciliation_halted = False
        self._audit(
            "reconciliation_halt_cleared",
            entity_type="system_state",
            entity_id="1",
            payload={"cleared": True},
            reason=reason or None,
            ts=ts,
            actor=actor,
        )


__all__ = [
    "ACTIVE_ORDER_STATUSES",
    "ExecutionResult",
    "OMS",
    "OMSAlert",
    "ReconciliationReport",
    "STATUS_ALREADY_TERMINAL",
    "STATUS_AWAITING_APPROVAL",
    "STATUS_BLOCKED",
    "STATUS_CANCELLED",
    "STATUS_CLOSED",
    "STATUS_DUPLICATE",
    "STATUS_FILLED",
    "STATUS_OVERRIDE_EXPIRED",
    "STATUS_OVERRIDE_UNAVAILABLE",
    "STATUS_REJECTED",
    "STATUS_SUBMITTED",
]
