"""Signal-engine data models (Phase 4).

The signal engine turns a strategy's :class:`SignalCandidate` into a persisted
``signals`` row with a confidence estimate, a structured rationale that ties it
back to the feature snapshot, and a lifecycle status. These dataclasses hold
the pure outcomes of the engine so the persistence layer and tests can inspect
them without re-querying the database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Outcome(str, Enum):
    """Recorded outcome of one closed signal, used for confidence estimation."""

    WIN = "win"
    LOSS = "loss"
    EXPIRED = "expired"


@dataclass(frozen=True)
class OutcomeRecord:
    """One recorded signal outcome in a strategy + setup bucket."""

    strategy_id: str
    setup_bucket: str
    outcome: Outcome

    def __post_init__(self) -> None:
        if not self.strategy_id:
            raise ValueError("strategy_id is required")
        if not self.setup_bucket:
            raise ValueError("setup_bucket is required")
        if not isinstance(self.outcome, Outcome):
            object.__setattr__(self, "outcome", Outcome(str(self.outcome).lower()))


@dataclass(frozen=True)
class ConfidenceEstimate:
    """Win-rate estimate for one strategy + setup bucket.

    ``confidence`` is only populated when the number of decisive outcomes
    (wins + losses; expiries carry no win/loss information) reaches
    ``min_sample``. Below that threshold the estimate is labelled
    ``insufficient_data`` and no number is shown.
    """

    bucket: str
    sufficient: bool
    sample_size: int
    min_sample: int
    wins: int = 0
    losses: int = 0
    expired: int = 0
    win_rate: float | None = None

    @property
    def confidence(self) -> float | None:
        """The displayed confidence (win rate), or None when insufficient."""
        return self.win_rate if self.sufficient else None

    @property
    def total_outcomes(self) -> int:
        return self.wins + self.losses + self.expired

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "status": "sufficient" if self.sufficient else "insufficient_data",
            "insufficient_data": not self.sufficient,
            "confidence": self.confidence,
            "win_rate": self.win_rate,
            "sample_size": self.sample_size,
            "min_sample": self.min_sample,
            "wins": self.wins,
            "losses": self.losses,
            "expired": self.expired,
            "total_outcomes": self.total_outcomes,
        }

    @classmethod
    def insufficient(
        cls,
        bucket: str,
        min_sample: int,
        *,
        sample_size: int = 0,
        wins: int = 0,
        losses: int = 0,
        expired: int = 0,
    ) -> "ConfidenceEstimate":
        return cls(
            bucket=bucket,
            sufficient=False,
            sample_size=sample_size,
            min_sample=min_sample,
            wins=wins,
            losses=losses,
            expired=expired,
            win_rate=None,
        )


@dataclass(frozen=True)
class SignalIngestResult:
    """Outcome of feeding one StrategyDecision into the signal engine."""

    status: str  # created | duplicate | conflict | no_signal | skipped_expired
    signal: Any = None
    reason: str | None = None
    existing_signal_id: int | None = None
    confidence: ConfidenceEstimate | None = None

    @property
    def is_new(self) -> bool:
        return self.status == "created"

    @property
    def signal_id(self) -> int | None:
        if self.signal is not None and getattr(self.signal, "id", None) is not None:
            return int(self.signal.id)
        return self.existing_signal_id


@dataclass(frozen=True)
class LifecycleChange:
    """One signal status transition performed by a sweep or price update."""

    signal_id: int
    from_status: str
    to_status: str
    reason: str
    ts: Any = None


@dataclass(frozen=True)
class BarCloseResult:
    """Result of evaluating stored data at one bar close and ingesting it."""

    evaluation: Any = None
    ingest: SignalIngestResult | None = None


__all__ = [
    "BarCloseResult",
    "ConfidenceEstimate",
    "LifecycleChange",
    "Outcome",
    "OutcomeRecord",
    "SignalIngestResult",
]
