"""Confidence estimation from recorded signal outcomes (Phase 4).

Confidence is a pure function of recorded outcomes in one strategy + setup
bucket. It is never fabricated:

- outcomes are ``win``, ``loss`` or ``expired``;
- expiries carry no win/loss information and are excluded from the win rate
  and from the sample threshold (they are still reported separately);
- below ``min_sample`` decisive outcomes (wins + losses) the estimate is
  ``insufficient_data`` with ``confidence = None``;
- at or above the threshold confidence is the empirical win rate
  ``wins / (wins + losses)`` with the sample size attached.
"""

from __future__ import annotations

from datetime import timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import AuditLog, Signal as SignalRow
from .models import ConfidenceEstimate, Outcome, OutcomeRecord

DEFAULT_MIN_SAMPLE = 20


def _as_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def setup_bucket(
    strategy_id: str,
    direction: str,
    timeframe: str,
    regime: str | None = None,
) -> str:
    """Stable bucket key: strategy + direction + timeframe + regime.

    Regime distinguishes a pullback in a trend from one in a range, which is
    the "setup type and regime" grouping the architecture asks for.
    """
    if not strategy_id:
        raise ValueError("strategy_id is required")
    direction_text = direction.value if hasattr(direction, "value") else str(direction)
    timeframe_text = timeframe.value if hasattr(timeframe, "value") else str(timeframe)
    regime_text = "any" if regime in (None, "") else str(regime)
    return f"{strategy_id}|{direction_text.lower()}|{timeframe_text}|{regime_text}"


def _normalize_outcome(outcome: Outcome | str) -> Outcome:
    if isinstance(outcome, Outcome):
        return outcome
    try:
        return Outcome(str(outcome).strip().lower())
    except ValueError as exc:
        raise ValueError(f"unknown signal outcome {outcome!r}; expected win, loss or expired") from exc


def estimate_confidence(
    outcomes: Iterable[OutcomeRecord],
    strategy_id: str,
    setup_bucket_key: str,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> ConfidenceEstimate:
    """Pure confidence estimate for one strategy + setup bucket.

    Only records matching both ``strategy_id`` and ``setup_bucket_key`` count.
    ``sample_size`` is the number of decisive outcomes (wins + losses).
    """
    if min_sample < 1:
        raise ValueError("min_sample must be at least 1")
    wins = losses = expired = 0
    for record in outcomes:
        outcome = _normalize_outcome(record.outcome)
        if record.strategy_id != strategy_id:
            continue
        if record.setup_bucket != setup_bucket_key:
            continue
        if outcome is Outcome.WIN:
            wins += 1
        elif outcome is Outcome.LOSS:
            losses += 1
        else:
            expired += 1
    decisive = wins + losses
    if decisive < min_sample:
        return ConfidenceEstimate.insufficient(
            setup_bucket_key,
            min_sample,
            sample_size=decisive,
            wins=wins,
            losses=losses,
            expired=expired,
        )
    return ConfidenceEstimate(
        bucket=setup_bucket_key,
        sufficient=True,
        sample_size=decisive,
        min_sample=min_sample,
        wins=wins,
        losses=losses,
        expired=expired,
        win_rate=wins / decisive,
    )


def outcomes_from_signals(session: Session, *, strategy_id: str | None = None) -> list[OutcomeRecord]:
    """Read recorded outcomes from persisted signals.

    A signal counts as an outcome when its rationale carries ``outcome`` in
    ``{"win", "loss", "expired"}`` (written by :func:`record_signal_outcome` or
    a backtest evaluation). The bucket comes from ``rationale["setup_bucket"]``
    and falls back to rebuilding it from the signal's fields.
    """
    stmt = select(SignalRow).order_by(SignalRow.id.asc())
    if strategy_id is not None:
        stmt = stmt.join(SignalRow.strategy).where(
            SignalRow.strategy.has(name=strategy_id)
        )
    records: list[OutcomeRecord] = []
    for row in session.scalars(stmt).all():
        rationale = row.rationale if isinstance(row.rationale, dict) else {}
        raw_outcome = rationale.get("outcome")
        if raw_outcome is None:
            continue
        try:
            outcome = _normalize_outcome(raw_outcome)
        except ValueError:
            continue
        bucket = rationale.get("setup_bucket")
        if not bucket:
            strategy_name = rationale.get("strategy_id") or (
                row.strategy.name if row.strategy is not None else ""
            )
            regime = rationale.get("regime")
            if regime is None and isinstance(rationale.get("values"), dict):
                regime = rationale["values"].get("regime")
            bucket = setup_bucket(
                str(strategy_name), str(row.direction), str(row.timeframe), regime
            )
        records.append(
            OutcomeRecord(
                strategy_id=str(rationale.get("strategy_id") or (
                    row.strategy.name if row.strategy is not None else ""
                )),
                setup_bucket=str(bucket),
                outcome=outcome,
            )
        )
    return records


def confidence_from_session(
    session: Session,
    strategy_id: str,
    setup_bucket_key: str,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> ConfidenceEstimate:
    """Estimate confidence from outcomes recorded on persisted signals."""
    return estimate_confidence(
        outcomes_from_signals(session),
        strategy_id,
        setup_bucket_key,
        min_sample=min_sample,
    )


def record_signal_outcome(
    session: Session,
    signal: SignalRow,
    outcome: Outcome | str,
    *,
    ts=None,
    detail: str | None = None,
) -> Outcome:
    """Attach a recorded outcome to a persisted signal (audited)."""
    normalized = _normalize_outcome(outcome)
    rationale = dict(signal.rationale or {})
    rationale["outcome"] = normalized.value
    signal.rationale = rationale  # reassign so SQLAlchemy marks JSON dirty
    session.add(
        AuditLog(
            ts=ts,
            category="decision",
            actor="signal_engine",
            action="signal_outcome_recorded",
            entity_type="signal",
            entity_id=str(signal.id),
            payload={
                "signal_id": signal.id,
                "outcome": normalized.value,
                "setup_bucket": rationale.get("setup_bucket"),
                "detail": detail,
            },
            reason=detail,
        )
    )
    session.flush()
    return normalized


__all__ = [
    "DEFAULT_MIN_SAMPLE",
    "confidence_from_session",
    "estimate_confidence",
    "outcomes_from_signals",
    "record_signal_outcome",
    "setup_bucket",
]
