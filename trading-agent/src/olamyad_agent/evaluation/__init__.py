"""Evaluation and continuous learning loop (Phase 6).

- ``evaluator.py``      live performance report from recorded positions + equity
- ``drift.py``          rolling live-vs-backtest drift monitor (pure functions)
- ``review_queue.py``   human-approved strategy parameter change gate
- ``weakness.py``       per-strategy per-regime weakness breakdown
- ``weekly_review.py``  weekly review job entry point (evaluator + drift + weakness)

Every number is computed from recorded rows or supplied trade logs; no LLM and
no network. Nothing here changes strategy parameters without an approved review
queue item.
"""

from .drift import (
    DriftFinding,
    DriftReport,
    ExpectationBand,
    band_from_backtest_metrics,
    drift_from_backtest_metrics,
    evaluate_drift,
    expectancy_band,
    rolling_window,
)
from .evaluator import (
    DEFAULT_MIN_TRADES,
    LiveEvaluation,
    evaluate_live,
    load_closed_positions,
    load_equity_snapshots,
    load_trades,
    persist_evaluation,
    positions_to_trades,
)
from .review_queue import (
    ReviewGateError,
    ReviewQueueError,
    approve_review_item,
    get_live_strategy,
    get_review_item,
    list_review_items,
    live_strategy_params,
    load_live_strategies,
    propose_change,
    reject_review_item,
    validate_review_item,
)
from .weakness import (
    BucketBreakdown,
    StrategyWeakness,
    WeaknessReport,
    analyze_weakness,
    regime_for_trade,
)
from .weekly_review import run_weekly_review, weekly_review_to_json

__all__ = [
    "BucketBreakdown",
    "DEFAULT_MIN_TRADES",
    "DriftFinding",
    "DriftReport",
    "ExpectationBand",
    "LiveEvaluation",
    "ReviewGateError",
    "ReviewQueueError",
    "StrategyWeakness",
    "WeaknessReport",
    "analyze_weakness",
    "approve_review_item",
    "band_from_backtest_metrics",
    "drift_from_backtest_metrics",
    "evaluate_drift",
    "evaluate_live",
    "expectancy_band",
    "get_live_strategy",
    "get_review_item",
    "list_review_items",
    "live_strategy_params",
    "load_closed_positions",
    "load_equity_snapshots",
    "load_trades",
    "load_live_strategies",
    "persist_evaluation",
    "positions_to_trades",
    "propose_change",
    "regime_for_trade",
    "reject_review_item",
    "rolling_window",
    "run_weekly_review",
    "validate_review_item",
    "weekly_review_to_json",
]
