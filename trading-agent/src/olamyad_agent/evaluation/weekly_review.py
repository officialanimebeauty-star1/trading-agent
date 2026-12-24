"""Weekly review job entry point (Phase 6).

One call, :func:`run_weekly_review`, runs the three Phase 6 checks over the
recorded rows for a window (default: the last 7 days ending ``now``):

1. evaluator: live performance report from closed positions + equity snapshots;
2. drift monitor: rolling live expectancy against each strategy's recorded
   backtest baseline (latest persisted ``backtest``/``oos`` ``eval_reports`` row
   or an explicit baseline mapping);
3. weakness analysis: per-strategy per-regime bucket breakdown.

It writes a summary report (dict, JSON-serialisable) with explicit sample sizes
and "insufficient data" wording whenever a sample is below the minimum, and
persists it as an ``eval_reports`` row with ``report_type = weekly_review``.

The job never changes strategy parameters: proposed changes still go through
:mod:`olamyad_agent.evaluation.review_queue` and human approval.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import EvalReport
from .drift import drift_from_backtest_metrics, evaluate_drift
from .evaluator import DEFAULT_MIN_TRADES, evaluate_live, load_trades, persist_evaluation
from .weakness import analyze_weakness

BASELINE_REPORT_TYPES = ("backtest", "oos")


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def latest_baseline_metrics(session: Session, strategy_name: str) -> dict[str, Any] | None:
    """Metrics dict of the latest persisted backtest/OOS report for a strategy."""
    rows = list(
        session.scalars(
            select(EvalReport).where(
                EvalReport.strategy_name == strategy_name,
                EvalReport.report_type.in_(BASELINE_REPORT_TYPES),
            )
        ).all()
    )
    rows = [r for r in rows if isinstance(r.metrics, dict) and r.metrics]
    if not rows:
        return None
    rows.sort(key=lambda r: (_as_utc(r.created_at), int(r.id or 0)))
    return dict(rows[-1].metrics)


def run_weekly_review(
    session: Session,
    *,
    now: datetime | None = None,
    period_days: int = 7,
    since: datetime | None = None,
    min_trades: int = DEFAULT_MIN_TRADES,
    rolling_window: int = 50,
    expected_by_strategy: Mapping[str, Mapping[str, Any]] | None = None,
    persist: bool = True,
    commit: bool = False,
) -> dict[str, Any]:
    """Run evaluator + drift + weakness and return the weekly summary dict."""
    if min_trades < 1:
        raise ValueError("min_trades must be at least 1")
    if period_days < 1:
        raise ValueError("period_days must be at least 1")
    end = _as_utc(now)
    start = _as_utc(since) if since is not None else end - timedelta(days=period_days)

    evaluation = evaluate_live(
        session, since=start, until=end, min_trades=min_trades
    )
    trades = load_trades(session, since=start, until=end)
    trades_by_strategy: dict[str, list[Any]] = {}
    for trade in trades:
        trades_by_strategy.setdefault(str(trade.strategy_id), []).append(trade)

    baselines = dict(expected_by_strategy or {})
    strategy_names = sorted(
        set(trades_by_strategy) | set(baselines) | set(
            row.strategy_name
            for row in session.scalars(
                select(EvalReport).where(EvalReport.report_type.in_(BASELINE_REPORT_TYPES))
            ).all()
            if row.strategy_name
        )
    )

    notes: list[str] = list(evaluation.notes)
    by_strategy: dict[str, dict[str, Any]] = {}
    drift_by_strategy: dict[str, dict[str, Any]] = {}
    drift_alerts: list[dict[str, Any]] = []
    for name in strategy_names:
        strategy_eval = evaluate_live(
            session,
            strategy_name=name,
            since=start,
            until=end,
            min_trades=min_trades,
        )
        by_strategy[name] = strategy_eval.to_dict()
        strategy_trades = trades_by_strategy.get(name, [])
        baseline = baselines.get(name) or latest_baseline_metrics(session, name)
        if baseline:
            drift = drift_from_backtest_metrics(
                strategy_trades,
                baseline,
                window=rolling_window,
                min_sample=min_trades,
            )
        else:
            drift = evaluate_drift(
                strategy_trades,
                window=rolling_window,
                min_sample=min_trades,
            )
        drift_by_strategy[name] = drift.to_dict()
        for finding in drift.alerts:
            drift_alerts.append({"strategy_id": name, **finding.to_dict()})

    weakness = analyze_weakness(trades, min_sample=min_trades)
    weak_buckets = [b.to_dict() for b in weakness.flagged_buckets]
    weak_strategies = [s.to_dict() for s in weakness.flagged_strategies]

    actions: list[str] = []
    for alert in drift_alerts:
        actions.append(
            f"drift alert on {alert['strategy_id']} ({alert['metric']}): {alert['message']}"
        )
    for bucket in weak_buckets:
        actions.append(
            f"weakness: {bucket['strategy_id']} in regime {bucket['regime']} "
            f"({bucket['trade_count']} trades, reasons: {', '.join(bucket['reasons'])}); "
            "propose a parameter change through the review queue"
        )
    if evaluation.insufficient_data:
        notes.append(
            f"weekly sample below minimum: {evaluation.trade_count} closed trade(s), "
            f"minimum {min_trades}; treat all weekly numbers as insufficient data"
        )

    summary: dict[str, Any] = {
        "report_type": "weekly_review",
        "generated_at": end.isoformat(),
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": period_days,
        },
        "min_sample": min_trades,
        "sample_sizes": {
            "trades": evaluation.trade_count,
            "signals": evaluation.counts.get("signals", 0),
            "signals_with_outcome": evaluation.counts.get("signals_with_outcome", 0),
            "orders": evaluation.counts.get("orders", 0),
            "fills": evaluation.counts.get("fills", 0),
            "positions": evaluation.counts.get("positions", 0),
            "closed_positions": evaluation.counts.get("closed_positions", 0),
            "equity_points": evaluation.equity_points,
        },
        "insufficient_data": evaluation.insufficient_data,
        "evaluation": evaluation.to_dict(),
        "by_strategy": by_strategy,
        "drift": drift_by_strategy,
        "weakness": weakness.to_dict(),
        "flagged": {
            "drift_alerts": drift_alerts,
            "weak_buckets": weak_buckets,
            "weak_strategies": weak_strategies,
            "insufficient_buckets": [b.to_dict() for b in weakness.insufficient_buckets],
        },
        "notes": notes,
        "actions": actions,
    }

    if persist:
        row = persist_evaluation(
            session,
            evaluation,
            report_type="weekly_review",
            payload=summary,
            created_at=end,
        )
        summary["report_id"] = int(row.id) if row.id is not None else None

    if commit:
        session.commit()
    return summary


def weekly_review_to_json(summary: Mapping[str, Any]) -> str:
    """Serialise a weekly review summary as deterministic JSON text."""
    return json.dumps(summary, sort_keys=True, indent=2, default=str)


__all__ = [
    "BASELINE_REPORT_TYPES",
    "latest_baseline_metrics",
    "run_weekly_review",
    "weekly_review_to_json",
]
