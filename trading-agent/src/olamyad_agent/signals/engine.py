"""Signal engine: StrategyDecision -> persisted Signal row (Phase 4).

Turns a strategy's :class:`SignalCandidate` into the existing ``signals`` table
with the full trade plan, computed RR, confidence (or an explicit
``insufficient_data`` flag), structured rationale tied to the feature snapshot
(version + inputs hash), lifecycle status and dedupe/conflict guards.

Live path::

    evaluate_bar_close(session, venue, symbol, timeframe, strategy, ...)
        -> SignalEngine.on_bar_close(...)
        -> Signal row (status active) + audit_log entry

Direct path (backtest/tests)::

    decision = strategy.evaluate(candles, snapshot, filters)
    SignalEngine().ingest_decision(session, decision, ...)

Both end in :meth:`SignalEngine.ingest_decision`, so a backtest and the live
worker share the same signal-creation code.
"""

from __future__ import annotations

import copy
import hashlib
from datetime import datetime, timezone
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..data.schemas import Timeframe
from ..db.models import Signal as SignalRow, SignalStatus, Strategy as StrategyRow
from ..risk.engine import compute_rr
from ..strategies.base import Strategy
from ..strategies.models import FilterContext, SignalCandidate, StrategyDecision
from .confidence import DEFAULT_MIN_SAMPLE, estimate_confidence, setup_bucket
from .evaluation import evaluate_bar_close
from .lifecycle import activate_signal, as_utc, find_conflicting_active, find_duplicate_active
from .models import (
    BarCloseResult,
    ConfidenceEstimate,
    OutcomeRecord,
    SignalIngestResult,
)

_VERSION_MAJOR_BASE = 1_000_000
_VERSION_MINOR_BASE = 1_000


def strategy_version_int(version: str) -> int:
    """Deterministic positive integer for a strategy version label.

    Dotted numeric versions are encoded as ``major*1e6 + minor*1e3 + patch``
    (so 1.0.0 -> 1000000, 1.1.0 -> 1001000). Non-numeric labels are hashed
    into a stable positive 32-bit integer. The full label is always kept in
    the signal rationale.
    """
    text = str(version).strip()
    if not text:
        raise ValueError("strategy version label is required")
    parts = text.split(".")
    if 1 <= len(parts) <= 3 and all(p.isdigit() for p in parts):
        nums = [int(p) for p in parts] + [0] * (3 - len(parts))
        major, minor, patch = nums
        if minor < _VERSION_MINOR_BASE and patch < _VERSION_MINOR_BASE:
            encoded = major * _VERSION_MAJOR_BASE + minor * _VERSION_MINOR_BASE + patch
            if encoded > 0:
                return encoded
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 2_000_000_000 + 1


def get_or_create_strategy(
    session: Session,
    *,
    name: str,
    version: str,
    timeframe: str,
    symbol: str,
    params: dict[str, Any] | None = None,
) -> StrategyRow:
    """Find the Strategy row for (name, version int) or create it."""
    version_int = strategy_version_int(version)
    row = session.scalars(
        select(StrategyRow).where(
            StrategyRow.name == name, StrategyRow.version == version_int
        )
    ).first()
    if row is not None:
        symbols = list(row.symbols or [])
        if symbol and symbol not in symbols:
            row.symbols = symbols + [symbol]
        return row
    row = StrategyRow(
        name=name,
        version=version_int,
        description=f"{name} {version}",
        timeframe=timeframe,
        symbols=[symbol] if symbol else [],
        params=dict(params or {}),
        is_active=True,
    )
    session.add(row)
    session.flush()
    return row


class SignalEngine:
    """Creates and manages persisted signals from strategy decisions."""

    def __init__(
        self,
        *,
        min_sample: int = DEFAULT_MIN_SAMPLE,
        venue: str = "olymptrade",
    ) -> None:
        if min_sample < 1:
            raise ValueError("min_sample must be at least 1")
        self.min_sample = min_sample
        self.venue = venue

    # -- rationale ---------------------------------------------------------
    def build_rationale(
        self,
        candidate: SignalCandidate,
        *,
        regime: str | None,
        feature_snapshot_version: str | None,
        feature_inputs_hash: str | None,
        confidence: ConfidenceEstimate,
        rr: float,
        strategy_version_db: int,
    ) -> dict[str, Any]:
        rationale = copy.deepcopy(candidate.rationale or {})
        bucket = setup_bucket(
            candidate.strategy_id,
            candidate.direction.value,
            candidate.timeframe.value,
            regime,
        )
        rationale.update(
            {
                "strategy_id": candidate.strategy_id,
                "strategy_version": candidate.strategy_version,
                "strategy_version_db": strategy_version_db,
                "timeframe": candidate.timeframe.value,
                "direction": candidate.direction.value,
                "regime": regime,
                "setup_bucket": bucket,
                "conditions": copy.deepcopy(candidate.rationale.get("conditions", {})),
                "values": copy.deepcopy(candidate.rationale.get("values", {})),
                "params": copy.deepcopy(candidate.params or candidate.rationale.get("params", {})),
                "feature_snapshot_version": feature_snapshot_version,
                "feature_inputs_hash": feature_inputs_hash,
                "confidence": confidence.to_dict(),
                "insufficient_data": not confidence.sufficient,
                "entry_reference": candidate.reference_price,
                "entry_zone": [candidate.entry_low, candidate.entry_high],
                "stop_loss": candidate.stop_loss,
                "take_profit_1": candidate.take_profit_1,
                "take_profit_2": candidate.take_profit_2,
                "take_profit_3": candidate.take_profit_3,
                "rr": rr,
                "rr_tp2": candidate.rr_tp2,
                "rr_tp3": candidate.rr_tp3,
                "invalidation_price": candidate.invalidation_price,
                "expires_at": candidate.expires_at.isoformat(),
                "bar_index": candidate.bar_index,
                "decision_time": candidate.decision_time.isoformat(),
            }
        )
        return rationale

    # -- ingest ------------------------------------------------------------
    def ingest_decision(
        self,
        session: Session,
        decision: StrategyDecision,
        *,
        feature_snapshot_version: str | None = None,
        feature_inputs_hash: str | None = None,
        regime: str | None = None,
        confidence: ConfidenceEstimate | None = None,
    ) -> SignalIngestResult:
        """Persist a strategy decision as a Signal (deduped, conflict-guarded)."""
        candidate = decision.candidate
        if candidate is None:
            reason = decision.reasons[0] if decision.reasons else None
            return SignalIngestResult(status="no_signal", reason=reason)
        decision_time = as_utc(candidate.decision_time)
        expires_at = as_utc(candidate.expires_at)
        if expires_at is None or expires_at <= decision_time:
            return SignalIngestResult(status="skipped_expired", reason="expires_at_not_after_decision")

        bucket = setup_bucket(
            candidate.strategy_id,
            candidate.direction.value,
            candidate.timeframe.value,
            regime,
        )
        if confidence is None:
            confidence = ConfidenceEstimate.insufficient(bucket, self.min_sample)

        strategy_row = get_or_create_strategy(
            session,
            name=candidate.strategy_id,
            version=candidate.strategy_version,
            timeframe=candidate.timeframe.value,
            symbol=candidate.symbol,
            params=candidate.params,
        )

        duplicate = find_duplicate_active(
            session,
            candidate.symbol,
            int(strategy_row.id),
            candidate.direction.value,
        )
        if duplicate is not None:
            return SignalIngestResult(
                status="duplicate",
                signal=duplicate,
                reason="duplicate_active_signal",
                existing_signal_id=int(duplicate.id),
                confidence=confidence,
            )
        conflict = find_conflicting_active(session, candidate.symbol, candidate.direction.value)
        if conflict is not None:
            return SignalIngestResult(
                status="conflict",
                signal=None,
                reason="opposite_active_signal",
                existing_signal_id=int(conflict.id),
                confidence=confidence,
            )

        rr = compute_rr(
            candidate.reference_price,
            candidate.stop_loss,
            candidate.take_profit_1,
            candidate.direction,
        )
        rationale = self.build_rationale(
            candidate,
            regime=regime,
            feature_snapshot_version=feature_snapshot_version,
            feature_inputs_hash=feature_inputs_hash,
            confidence=confidence,
            rr=rr,
            strategy_version_db=int(strategy_row.version),
        )
        row = SignalRow(
            strategy_id=int(strategy_row.id),
            strategy_version=int(strategy_row.version),
            symbol=candidate.symbol,
            timeframe=candidate.timeframe.value,
            direction=candidate.direction.value,
            status=SignalStatus.NEW.value,
            entry_zone_low=candidate.entry_low,
            entry_zone_high=candidate.entry_high,
            entry_price=None,
            stop_loss=candidate.stop_loss,
            tp1=candidate.take_profit_1,
            tp2=candidate.take_profit_2,
            tp3=candidate.take_profit_3,
            rr=rr,
            confidence=confidence.confidence,
            confidence_sample_size=confidence.sample_size,
            rationale=rationale,
            invalidation=candidate.invalidation_price,
            expires_at=expires_at,
            created_at=decision_time,
            updated_at=decision_time,
        )
        session.add(row)
        session.flush()
        activate_signal(session, row, ts=decision_time)
        return SignalIngestResult(
            status="created",
            signal=row,
            confidence=confidence,
        )

    # -- stored-data bar-close path ---------------------------------------
    def on_bar_close(
        self,
        session: Session,
        venue: str,
        symbol: str,
        timeframe: Timeframe | str,
        strategy: Strategy,
        *,
        bar_index: int | None = None,
        filters: FilterContext | None = None,
        feature_set_version: str | None = None,
        outcomes: Sequence[OutcomeRecord] | None = None,
    ) -> BarCloseResult:
        """Evaluate stored candles + features at a bar close and ingest the signal."""
        kwargs: dict[str, Any] = {"bar_index": bar_index, "filters": filters}
        if feature_set_version is not None:
            kwargs["feature_set_version"] = feature_set_version
        evaluation = evaluate_bar_close(
            session,
            venue,
            symbol,
            timeframe,
            strategy,
            **kwargs,
        )
        decision = evaluation.decision
        if decision.candidate is None:
            reason = decision.reasons[0] if decision.reasons else None
            return BarCloseResult(
                evaluation=evaluation,
                ingest=SignalIngestResult(status="no_signal", reason=reason),
            )
        candidate = decision.candidate
        regime = (
            evaluation.snapshot.structure.regime.value
            if evaluation.snapshot.structure is not None
            else None
        )
        bucket = setup_bucket(
            candidate.strategy_id,
            candidate.direction.value,
            candidate.timeframe.value,
            regime,
        )
        if outcomes is not None:
            confidence = estimate_confidence(
                outcomes, candidate.strategy_id, bucket, min_sample=self.min_sample
            )
        else:
            confidence = ConfidenceEstimate.insufficient(bucket, self.min_sample)
        ingest = self.ingest_decision(
            session,
            decision,
            feature_snapshot_version=evaluation.feature_snapshot.feature_set_version,
            feature_inputs_hash=evaluation.feature_inputs_hash,
            regime=regime,
            confidence=confidence,
        )
        return BarCloseResult(evaluation=evaluation, ingest=ingest)


__all__ = [
    "SignalEngine",
    "get_or_create_strategy",
    "strategy_version_int",
]
