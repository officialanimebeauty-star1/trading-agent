"""Strategy-layer data models (Phase 3).

A strategy turns a closed-bar ``MarketSnapshot`` (causal feature view +
structure) into a :class:`StrategyDecision`. When every rule holds and the hard
filters allow it, the decision carries a :class:`SignalCandidate` with the full
trade plan (entry zone, stop, TP1-3, RR, invalidation, structured rationale).
When rules do not hold the decision is "no setup", never a guess.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..data.schemas import Timeframe
from ..market.filters import FilterConfig, FilterResult, NewsEvent, OpenExposure, Quote
from ..risk.models import Direction


@dataclass(frozen=True)
class FilterContext:
    """External inputs the hard filters (``market/filters.py``) need for one decision.

    Empty by default: no news, no other exposure, no quotes -> the directional
    strategy passes. The backtester or the live signal engine fills it in.
    """

    events: tuple[NewsEvent, ...] = ()
    open_positions: tuple[OpenExposure, ...] = ()
    correlations: Any = None  # mapping of symbol pairs -> coefficient, as filters.py accepts
    quotes: tuple[Quote, ...] = ()
    filter_config: FilterConfig = field(default_factory=FilterConfig)
    fee_bps: float = 0.0


def _finite(value: float, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class SignalCandidate:
    """A fully specified trade plan emitted by a strategy at a bar close."""

    symbol: str
    strategy_id: str
    strategy_version: str
    timeframe: Timeframe
    direction: Direction
    decision_time: datetime
    bar_index: int
    entry_low: float
    entry_high: float
    reference_price: float
    stop_loss: float
    take_profit_1: float
    take_profit_2: float
    take_profit_3: float
    rr: float
    rr_tp2: float
    rr_tp3: float
    invalidation: str
    invalidation_price: float
    expires_at: datetime
    rationale: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.decision_time.tzinfo is None:
            raise ValueError("decision_time must be timezone-aware")
        if self.expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")
        if self.entry_low > self.entry_high:
            raise ValueError("entry_low must not exceed entry_high")
        for name in (
            "entry_low",
            "entry_high",
            "reference_price",
            "stop_loss",
            "take_profit_1",
            "take_profit_2",
            "take_profit_3",
            "invalidation_price",
        ):
            if _finite(getattr(self, name), name) <= 0:
                raise ValueError(f"{name} must be positive")
        ref = self.reference_price
        if self.direction is Direction.LONG:
            if not (self.stop_loss < ref < self.take_profit_1 < self.take_profit_2 < self.take_profit_3):
                raise ValueError("long plan must satisfy stop < reference < tp1 < tp2 < tp3")
        else:
            if not (self.stop_loss > ref > self.take_profit_1 > self.take_profit_2 > self.take_profit_3):
                raise ValueError("short plan must satisfy stop > reference > tp1 > tp2 > tp3")
        risk = abs(ref - self.stop_loss)
        expected_rr = abs(self.take_profit_1 - ref) / risk
        if abs(expected_rr - self.rr) > 1e-6 * max(1.0, expected_rr):
            raise ValueError(f"rr {self.rr} does not match plan rr {expected_rr}")
        if self.rr_tp2 < self.rr or self.rr_tp3 < self.rr_tp2:
            raise ValueError("rr must increase from tp1 to tp2 to tp3")

    @property
    def side(self) -> str:
        """Order side for the filters layer: 'buy' for long, 'sell' for short."""
        return "buy" if self.direction is Direction.LONG else "sell"

    @property
    def entry_mid(self) -> float:
        return (self.entry_low + self.entry_high) / 2.0

    @property
    def risk_per_unit(self) -> float:
        return abs(self.reference_price - self.stop_loss)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "timeframe": self.timeframe.value,
            "direction": self.direction.value,
            "side": self.side,
            "decision_time": self.decision_time.isoformat(),
            "bar_index": self.bar_index,
            "entry_low": self.entry_low,
            "entry_high": self.entry_high,
            "reference_price": self.reference_price,
            "stop_loss": self.stop_loss,
            "take_profit_1": self.take_profit_1,
            "take_profit_2": self.take_profit_2,
            "take_profit_3": self.take_profit_3,
            "rr": self.rr,
            "rr_tp2": self.rr_tp2,
            "rr_tp3": self.rr_tp3,
            "invalidation": self.invalidation,
            "invalidation_price": self.invalidation_price,
            "expires_at": self.expires_at.isoformat(),
            "rationale": self.rationale,
            "params": self.params,
        }


@dataclass(frozen=True)
class StrategyDecision:
    """Outcome of one strategy evaluation at one bar close."""

    strategy_id: str
    strategy_version: str
    index: int
    decision_time: datetime
    candidate: SignalCandidate | None = None
    reasons: tuple[str, ...] = ()
    filter_result: FilterResult | None = None
    setup_found: bool = False

    @property
    def has_signal(self) -> bool:
        return self.candidate is not None

    @property
    def blocked_by_filter(self) -> bool:
        return (
            self.setup_found
            and self.candidate is None
            and self.filter_result is not None
            and not self.filter_result.allowed
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "index": self.index,
            "decision_time": self.decision_time.isoformat(),
            "setup_found": self.setup_found,
            "has_signal": self.has_signal,
            "reasons": list(self.reasons),
            "filter_allowed": None if self.filter_result is None else self.filter_result.allowed,
            "candidate": None if self.candidate is None else self.candidate.to_dict(),
        }


__all__ = [
    "FilterContext",
    "SignalCandidate",
    "StrategyDecision",
]
