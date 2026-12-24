"""Signal engine and risk-gated order-intent path (Phase 4).

Modules:
- ``models.py``       ConfidenceEstimate, OutcomeRecord, ingest/lifecycle results
- ``confidence.py``   pure win-rate estimation per strategy + setup bucket
- ``lifecycle.py``    status transitions, dedupe/conflict guards, expiry,
                      invalidation and entry-zone trigger
- ``evaluation.py``   evaluate a strategy at a bar close from stored candles
                      and stored feature snapshots (same path for backtest/live)
- ``engine.py``       SignalEngine: StrategyDecision -> persisted Signal row
- ``order_intent.py`` the single risk-gated entry from a triggered signal to
                      an order intent, persisted with an idempotency key
"""

from .confidence import (
    DEFAULT_MIN_SAMPLE,
    confidence_from_session,
    estimate_confidence,
    outcomes_from_signals,
    record_signal_outcome,
    setup_bucket,
)
from .engine import SignalEngine, get_or_create_strategy, strategy_version_int
from .evaluation import (
    BarCloseEvaluation,
    MissingFeatureSnapshotError,
    StoredFeatureView,
    build_stored_snapshot,
    evaluate_bar_close,
    feature_inputs_hash,
    hash_feature_inputs,
)
from .lifecycle import (
    ALLOWED_TRANSITIONS,
    InvalidSignalTransition,
    LIVE_STATUSES,
    activate_signal,
    apply_bar,
    apply_price,
    can_transition,
    find_conflicting_active,
    find_duplicate_active,
    live_signals,
    process_bar,
    sweep_expired,
    transition_signal,
)
from .models import (
    BarCloseResult,
    ConfidenceEstimate,
    LifecycleChange,
    Outcome,
    OutcomeRecord,
    SignalIngestResult,
)
from .order_intent import (
    OrderIntentDecision,
    create_order_intent,
    idempotency_key_for_signal,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "BarCloseEvaluation",
    "BarCloseResult",
    "ConfidenceEstimate",
    "DEFAULT_MIN_SAMPLE",
    "InvalidSignalTransition",
    "LIVE_STATUSES",
    "LifecycleChange",
    "MissingFeatureSnapshotError",
    "OrderIntentDecision",
    "Outcome",
    "OutcomeRecord",
    "SignalEngine",
    "SignalIngestResult",
    "StoredFeatureView",
    "activate_signal",
    "apply_bar",
    "apply_price",
    "build_stored_snapshot",
    "can_transition",
    "confidence_from_session",
    "create_order_intent",
    "estimate_confidence",
    "evaluate_bar_close",
    "feature_inputs_hash",
    "find_conflicting_active",
    "find_duplicate_active",
    "get_or_create_strategy",
    "hash_feature_inputs",
    "idempotency_key_for_signal",
    "live_signals",
    "outcomes_from_signals",
    "process_bar",
    "record_signal_outcome",
    "setup_bucket",
    "strategy_version_int",
    "sweep_expired",
    "transition_signal",
]
