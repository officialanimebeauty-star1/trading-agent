"""Strategy parameter review queue: the only gate to live parameter changes (Phase 6).

Flow::

    propose_change()          status = proposed
        -> validate_review_item()   backtest + walk-forward + out-of-sample report
                                    status = awaiting_approval
        -> approve_review_item()    status = approved  (creates a new Strategy row
                                    version and logs the change to audit_log)
        -> reject_review_item()     status = rejected  (nothing changes)

Gate rules, enforced in code and covered by tests:

- proposing or validating a change never alters live strategy parameters;
- ``approve_review_item`` refuses any item that is not in ``awaiting_approval``
  (so an unvalidated proposal can never change live params);
- by default approval also refuses an item whose out-of-sample validation did
  not pass; an explicit ``allow_failed_validation=True`` override is recorded in
  the audit trail;
- live parameters are read from the latest **approved** review item only
  (:func:`live_strategy_params`, :func:`get_live_strategy`,
  :func:`load_live_strategies`), never from an unapproved proposal;
- every transition writes an ``audit_log`` row.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..backtest.engine import run_backtest
from ..backtest.models import BacktestConfig
from ..backtest.walkforward import (
    ParameterGrid,
    WalkForwardConfig,
    periods_per_year_for,
    run_walk_forward,
)
from ..data.schemas import Candle, Timeframe
from ..db.models import AuditLog, Strategy as StrategyRow, StrategyReviewItem
from ..strategies import STRATEGY_REGISTRY
from ..strategies.base import BaseStrategy
from ..strategies.models import FilterContext

STATUS_PROPOSED = "proposed"
STATUS_AWAITING_APPROVAL = "awaiting_approval"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"

SYSTEM_ACTOR = "system"
AUDIT_CATEGORY = "config"
AUDIT_ENTITY = "strategy_review"


class ReviewQueueError(ValueError):
    """Invalid review queue operation."""


class ReviewGateError(ReviewQueueError):
    """An approval or transition was attempted that violates the gate."""


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _registry(registry: Mapping[str, type[BaseStrategy]] | None) -> Mapping[str, type[BaseStrategy]]:
    return registry if registry is not None else STRATEGY_REGISTRY


def _strategy_class(
    strategy_name: str, registry: Mapping[str, type[BaseStrategy]] | None = None
) -> type[BaseStrategy]:
    reg = _registry(registry)
    if strategy_name not in reg:
        raise ReviewQueueError(
            f"unknown strategy {strategy_name!r}; known: {sorted(reg)}"
        )
    return reg[strategy_name]


def _default_params(
    strategy_name: str, registry: Mapping[str, type[BaseStrategy]] | None = None
) -> dict[str, Any]:
    cls = _strategy_class(strategy_name, registry)
    return dict(cls().params.to_dict())


def _build_strategy(
    strategy_name: str,
    params: Mapping[str, Any],
    registry: Mapping[str, type[BaseStrategy]] | None = None,
) -> BaseStrategy:
    cls = _strategy_class(strategy_name, registry)
    try:
        strategy = cls().with_params(**dict(params))
    except (TypeError, ValueError) as exc:
        raise ReviewQueueError(f"invalid parameters for {strategy_name}: {exc}") from exc
    return strategy


def _audit(
    session: Session,
    *,
    action: str,
    item_id: int | None,
    actor: str,
    payload: Mapping[str, Any],
    reason: str | None = None,
    ts: datetime | None = None,
    entity_type: str = AUDIT_ENTITY,
    entity_id: str | None = None,
) -> AuditLog:
    row = AuditLog(
        ts=_as_utc(ts),
        category=AUDIT_CATEGORY,
        actor=actor,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id if entity_id is not None else (str(item_id) if item_id is not None else None),
        payload=dict(payload),
        reason=reason,
    )
    session.add(row)
    session.flush()
    return row


# ---------------------------------------------------------------------------
# Live parameters (read from the latest approved review item only)
# ---------------------------------------------------------------------------

def _latest_approved_item(session: Session, strategy_name: str) -> StrategyReviewItem | None:
    rows = list(
        session.scalars(
            select(StrategyReviewItem)
            .where(
                StrategyReviewItem.strategy_name == strategy_name,
                StrategyReviewItem.status == STATUS_APPROVED,
            )
            .order_by(StrategyReviewItem.id.asc())
        ).all()
    )
    if not rows:
        return None
    rows.sort(key=lambda r: (_as_utc(r.decided_at), int(r.id or 0)))
    return rows[-1]


def live_strategy_params(
    session: Session,
    strategy_name: str,
    *,
    registry: Mapping[str, type[BaseStrategy]] | None = None,
) -> dict[str, Any]:
    """Effective live parameters: code defaults overlaid with the latest approved item."""
    params = _default_params(strategy_name, registry)
    item = _latest_approved_item(session, strategy_name)
    if item is not None and isinstance(item.proposed_params, dict):
        known = set(params)
        params.update({k: v for k, v in item.proposed_params.items() if k in known})
    return params


def get_live_strategy(
    session: Session,
    strategy_name: str,
    *,
    registry: Mapping[str, type[BaseStrategy]] | None = None,
) -> BaseStrategy:
    """Strategy instance configured with the approved live parameters."""
    params = live_strategy_params(session, strategy_name, registry=registry)
    return _build_strategy(strategy_name, params, registry)


def load_live_strategies(
    session: Session,
    strategy_names: Sequence[str] | None = None,
    *,
    registry: Mapping[str, type[BaseStrategy]] | None = None,
) -> list[BaseStrategy]:
    """All (or named) strategies with their approved live parameters."""
    reg = _registry(registry)
    names = list(strategy_names) if strategy_names is not None else sorted(reg)
    return [get_live_strategy(session, name, registry=registry) for name in names]


# ---------------------------------------------------------------------------
# Queue operations
# ---------------------------------------------------------------------------

def propose_change(
    session: Session,
    *,
    strategy_name: str,
    changes: Mapping[str, Any],
    rationale: str = "",
    source: str = "manual",
    proposed_by: str = SYSTEM_ACTOR,
    registry: Mapping[str, type[BaseStrategy]] | None = None,
    now: datetime | None = None,
) -> StrategyReviewItem:
    """Queue a proposed parameter change. Live parameters are untouched."""
    if not changes:
        raise ReviewQueueError("changes must name at least one parameter")
    current = live_strategy_params(session, strategy_name, registry=registry)
    unknown = sorted(set(changes) - set(current))
    if unknown:
        raise ReviewQueueError(
            f"unknown parameter(s) for {strategy_name}: {unknown}; known: {sorted(current)}"
        )
    merged = {**current, **dict(changes)}
    strategy = _build_strategy(strategy_name, merged, registry)
    proposed = dict(strategy.params.to_dict())
    ts = _as_utc(now)
    item = StrategyReviewItem(
        strategy_name=strategy_name,
        status=STATUS_PROPOSED,
        source=source or "manual",
        rationale=rationale or "",
        proposed_by=proposed_by or SYSTEM_ACTOR,
        current_params=current,
        requested_changes=dict(changes),
        proposed_params=proposed,
        validation={},
        backtest_report={},
        walk_forward_report={},
        oos_report={},
        created_at=ts,
        updated_at=ts,
    )
    session.add(item)
    session.flush()
    _audit(
        session,
        action="review_proposed",
        item_id=int(item.id),
        actor=proposed_by or SYSTEM_ACTOR,
        payload={
            "strategy_name": strategy_name,
            "current_params": current,
            "requested_changes": dict(changes),
            "proposed_params": proposed,
            "source": source,
        },
        reason=rationale or None,
        ts=ts,
    )
    return item


def get_review_item(session: Session, item_id: int) -> StrategyReviewItem:
    item = session.get(StrategyReviewItem, int(item_id))
    if item is None:
        raise ReviewQueueError(f"review item {item_id} not found")
    return item


def list_review_items(
    session: Session,
    *,
    status: str | None = None,
    strategy_name: str | None = None,
) -> list[StrategyReviewItem]:
    stmt = select(StrategyReviewItem).order_by(StrategyReviewItem.id.asc())
    if status is not None:
        stmt = stmt.where(StrategyReviewItem.status == status)
    if strategy_name is not None:
        stmt = stmt.where(StrategyReviewItem.strategy_name == strategy_name)
    return list(session.scalars(stmt).all())


def _backtest_report(
    result: Any,
    *,
    symbol: str,
    timeframe: Timeframe,
    periods_per_year: float,
    min_trades: int,
) -> dict[str, Any]:
    perf = result.performance(periods_per_year=periods_per_year).to_dict()
    count = len(result.trades)
    return {
        "symbol": symbol,
        "timeframe": timeframe.value,
        "strategy_id": result.strategy_id,
        "strategy_version": result.strategy_version,
        "params": dict(result.params),
        "bars": result.bars,
        "trade_count": count,
        "sample_size": count,
        "min_sample": min_trades,
        "insufficient_data": count < min_trades,
        "candidates": len(result.candidates),
        "rejections": len(result.rejections),
        "filter_blocks": len(result.filter_blocks),
        "initial_equity": result.initial_equity,
        "final_equity": result.final_equity,
        "metrics": perf,
    }


def _oos_report(
    wf_report: Any,
    *,
    min_trades: int,
) -> dict[str, Any]:
    oos_metrics = dict(wf_report.oos_metrics)
    oos_count = len(wf_report.oos_trades)
    folds = list(wf_report.folds)
    positive_folds = 0
    for fold in folds:
        test_metrics = fold.test_metrics or {}
        net = test_metrics.get("net_pnl")
        if net is not None and float(net) > 0:
            positive_folds += 1
    sufficient = oos_count >= min_trades
    expectancy_r = oos_metrics.get("expectancy_r")
    positive_expectancy = expectancy_r is not None and float(expectancy_r) > 0
    majority_positive = bool(folds) and positive_folds * 2 > len(folds)
    checks = {
        "sample_size_ok": sufficient,
        "positive_expectancy": positive_expectancy,
        "majority_windows_positive": majority_positive,
    }
    failures = [name for name, ok in checks.items() if not ok]
    passed = not failures
    if not sufficient:
        note = (
            f"insufficient data: {oos_count} out-of-sample trade(s), "
            f"minimum {min_trades}; the change is not validated"
        )
    elif passed:
        note = (
            f"{oos_count} out-of-sample trade(s) across {len(folds)} fold(s); "
            f"{positive_folds} positive window(s); expectancy_r "
            f"{float(expectancy_r):.4f} after modelled costs"
        )
    else:
        note = (
            f"out-of-sample validation failed ({', '.join(failures)}): "
            f"{oos_count} trade(s), {positive_folds}/{len(folds)} positive windows, "
            f"expectancy_r {expectancy_r}"
        )
    return {
        "symbol": wf_report.symbol,
        "timeframe": wf_report.timeframe.value,
        "strategy_id": wf_report.strategy_id,
        "strategy_version": wf_report.strategy_version,
        "folds": len(folds),
        "positive_folds": positive_folds,
        "trade_count": oos_count,
        "sample_size": oos_count,
        "min_sample": min_trades,
        "insufficient_data": not sufficient,
        "metrics": oos_metrics,
        "multiple_testing": dict(wf_report.multiple_testing),
        "checks": checks,
        "failures": failures,
        "passed": passed,
        "note": note,
    }


def validate_review_item(
    session: Session,
    item_id: int,
    candles: Sequence[Candle],
    *,
    walkforward: WalkForwardConfig,
    symbol: str | None = None,
    timeframe: str | Timeframe | None = None,
    filters: FilterContext | None = None,
    min_trades: int = 20,
    registry: Mapping[str, type[BaseStrategy]] | None = None,
    now: datetime | None = None,
) -> StrategyReviewItem:
    """Run backtest + walk-forward + out-of-sample report for a proposed change.

    On success the item moves to ``awaiting_approval``. Live parameters are not
    touched at any point here.
    """
    if min_trades < 1:
        raise ValueError("min_trades must be at least 1")
    item = get_review_item(session, item_id)
    if item.status not in (STATUS_PROPOSED, STATUS_AWAITING_APPROVAL):
        raise ReviewGateError(
            f"review item {item.id} is {item.status!r}; only proposed or "
            f"{STATUS_AWAITING_APPROVAL!r} items can be validated"
        )
    if not candles:
        raise ReviewQueueError("candles must not be empty")
    params = dict(item.proposed_params or {})
    strategy = _build_strategy(item.strategy_name, params, registry)
    bt_config = walkforward.backtest
    resolved_symbol = symbol or bt_config.symbol
    tf = (
        timeframe
        if isinstance(timeframe, Timeframe)
        else Timeframe.parse(str(timeframe)) if timeframe is not None else bt_config.timeframe
    )
    periods = walkforward.periods_per_year or periods_per_year_for(tf)
    bt_result = run_backtest(candles, strategy, bt_config, filters=filters)
    backtest_report = _backtest_report(
        bt_result,
        symbol=resolved_symbol,
        timeframe=tf,
        periods_per_year=periods,
        min_trades=min_trades,
    )
    grid = ParameterGrid({key: [value] for key, value in sorted(params.items())})
    wf_result = run_walk_forward(candles, strategy, grid, walkforward, filters=filters)
    wf_report = wf_result.to_dict(include_trades=False, include_equity=False)
    oos = _oos_report(wf_result, min_trades=min_trades)
    validation = {
        "passed": bool(oos["passed"]),
        "insufficient_data": bool(oos["insufficient_data"]),
        "failures": list(oos["failures"]),
        "checks": dict(oos["checks"]),
        "backtest_trade_count": int(backtest_report["trade_count"]),
        "backtest_insufficient_data": bool(backtest_report["insufficient_data"]),
        "oos_trade_count": int(oos["trade_count"]),
        "min_trades": min_trades,
        "note": oos["note"],
    }
    ts = _as_utc(now)
    item.backtest_report = backtest_report
    item.walk_forward_report = wf_report
    item.oos_report = oos
    item.validation = validation
    item.status = STATUS_AWAITING_APPROVAL
    item.validated_at = ts
    item.updated_at = ts
    session.add(item)
    session.flush()
    _audit(
        session,
        action="review_validated",
        item_id=int(item.id),
        actor=SYSTEM_ACTOR,
        payload={
            "strategy_name": item.strategy_name,
            "passed": validation["passed"],
            "failures": validation["failures"],
            "backtest_trade_count": validation["backtest_trade_count"],
            "oos_trade_count": validation["oos_trade_count"],
            "min_trades": min_trades,
        },
        reason=validation["note"],
        ts=ts,
    )
    return item


def approve_review_item(
    session: Session,
    item_id: int,
    *,
    actor: str = "user",
    note: str | None = None,
    allow_failed_validation: bool = False,
    registry: Mapping[str, type[BaseStrategy]] | None = None,
    now: datetime | None = None,
) -> StrategyReviewItem:
    """Approve a validated item: this is the only path that changes live params."""
    item = get_review_item(session, item_id)
    if item.status != STATUS_AWAITING_APPROVAL:
        raise ReviewGateError(
            f"review item {item.id} is {item.status!r}; only {STATUS_AWAITING_APPROVAL!r} "
            "items can be approved (validate the proposal first)"
        )
    validation = item.validation if isinstance(item.validation, dict) else {}
    if not validation.get("passed", False) and not allow_failed_validation:
        failures = ", ".join(validation.get("failures") or []) or "validation not passed"
        raise ReviewGateError(
            f"review item {item.id} did not pass validation ({failures}); "
            "reject it or pass allow_failed_validation=True to override explicitly"
        )
    params = dict(item.proposed_params or {})
    # validate the final params before applying
    _build_strategy(item.strategy_name, params, registry)

    existing = list(
        session.scalars(
            select(StrategyRow)
            .where(StrategyRow.name == item.strategy_name)
            .order_by(StrategyRow.version.asc(), StrategyRow.id.asc())
        ).all()
    )
    previous_active = None
    for row in existing:
        if row.is_active and (previous_active is None or int(row.version) > int(previous_active.version)):
            previous_active = row
    max_version = max([int(r.version) for r in existing] or [0])
    new_version = max_version + 1
    for row in existing:
        if row.is_active:
            row.is_active = False
    new_row = StrategyRow(
        name=item.strategy_name,
        version=new_version,
        description=f"approved from review item {item.id}",
        timeframe=previous_active.timeframe if previous_active is not None else "1h",
        symbols=list(previous_active.symbols or []) if previous_active is not None else [],
        params=params,
        is_active=True,
    )
    session.add(new_row)
    session.flush()

    ts = _as_utc(now)
    item.status = STATUS_APPROVED
    item.decided_at = ts
    item.decided_by = actor
    item.decision_note = note
    item.applied_strategy_version = new_version
    item.updated_at = ts
    session.add(item)
    session.flush()
    _audit(
        session,
        action="review_approved",
        item_id=int(item.id),
        actor=actor,
        payload={
            "strategy_name": item.strategy_name,
            "previous_params": dict(item.current_params or {}),
            "new_params": params,
            "new_strategy_version": new_version,
            "strategy_row_id": int(new_row.id),
            "validation_passed": bool(validation.get("passed", False)),
            "override_used": bool(allow_failed_validation and not validation.get("passed", False)),
        },
        reason=note,
        ts=ts,
    )
    _audit(
        session,
        action="strategy_params_applied",
        item_id=int(item.id),
        actor=actor,
        payload={
            "strategy_name": item.strategy_name,
            "version": new_version,
            "params": params,
            "review_item_id": int(item.id),
        },
        reason=note,
        ts=ts,
        entity_type="strategy",
        entity_id=str(new_row.id),
    )
    return item


def reject_review_item(
    session: Session,
    item_id: int,
    *,
    actor: str = "user",
    note: str | None = None,
    registry: Mapping[str, type[BaseStrategy]] | None = None,
    now: datetime | None = None,
) -> StrategyReviewItem:
    """Reject a proposed or awaiting-approval item; live params stay unchanged."""
    item = get_review_item(session, item_id)
    if item.status not in (STATUS_PROPOSED, STATUS_AWAITING_APPROVAL):
        raise ReviewGateError(
            f"review item {item.id} is {item.status!r}; only proposed or "
            f"{STATUS_AWAITING_APPROVAL!r} items can be rejected"
        )
    ts = _as_utc(now)
    item.status = STATUS_REJECTED
    item.decided_at = ts
    item.decided_by = actor
    item.decision_note = note
    item.updated_at = ts
    session.add(item)
    session.flush()
    _audit(
        session,
        action="review_rejected",
        item_id=int(item.id),
        actor=actor,
        payload={
            "strategy_name": item.strategy_name,
            "requested_changes": dict(item.requested_changes or {}),
        },
        reason=note,
        ts=ts,
    )
    return item


__all__ = [
    "ReviewGateError",
    "ReviewQueueError",
    "STATUS_APPROVED",
    "STATUS_AWAITING_APPROVAL",
    "STATUS_PROPOSED",
    "STATUS_REJECTED",
    "approve_review_item",
    "get_live_strategy",
    "get_review_item",
    "list_review_items",
    "live_strategy_params",
    "load_live_strategies",
    "propose_change",
    "reject_review_item",
    "validate_review_item",
]
