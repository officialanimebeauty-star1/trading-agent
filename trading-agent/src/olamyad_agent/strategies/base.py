"""Shared strategy machinery: versioned params, the Strategy protocol, filter gate.

Every concrete strategy implements ``_setup`` (pure rule logic returning a
:class:`Setup` with the stop, entry zone and the conditions that fired) and
inherits ``evaluate`` which:

1. turns the setup into a validated :class:`SignalCandidate` (TP1-3 placed at
   fixed R multiples of the stop distance, RR computed from the plan);
2. runs the hard filters from ``market/filters.py`` on the direction and
   decision time, rejecting the signal when any filter fires.

No I/O, no randomness, no state between calls: the same ``candles`` +
``snapshot`` + ``filters`` always produce the same decision.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields, replace
from datetime import timedelta
from typing import Any, ClassVar, Mapping, Protocol, Sequence, runtime_checkable

from ..data.schemas import Candle
from ..market.filters import FilterResult, OrderIntent, evaluate_hard_filters
from ..risk.models import Direction
from .context import MarketSnapshot
from .models import FilterContext, SignalCandidate, StrategyDecision


@dataclass(frozen=True)
class StrategyParams:
    """Parameters every strategy shares (take-profit ladder, entry zone, expiry)."""

    tp1_rr: float = 1.8
    tp2_rr: float = 3.0
    tp3_rr: float = 4.5
    entry_zone_atr: float = 0.25
    valid_bars: int = 1

    def __post_init__(self) -> None:
        if self.tp1_rr <= 0:
            raise ValueError("tp1_rr must be positive")
        if not (self.tp1_rr < self.tp2_rr < self.tp3_rr):
            raise ValueError("take-profit ladder must satisfy tp1_rr < tp2_rr < tp3_rr")
        if self.entry_zone_atr < 0:
            raise ValueError("entry_zone_atr must be non-negative")
        if self.valid_bars < 1:
            raise ValueError("valid_bars must be at least 1")

    def to_dict(self) -> dict[str, Any]:
        return _clean_dict(asdict(self))


def _clean_dict(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, tuple):
            out[key] = [_clean_value(v) for v in value]
        else:
            out[key] = _clean_value(value)
    return out


def _clean_value(value: Any) -> Any:
    if isinstance(value, tuple):
        return [_clean_value(v) for v in value]
    return value


@dataclass(frozen=True)
class Setup:
    """Rule-level outcome before TP placement and hard filters."""

    direction: Direction
    reference_price: float
    entry_low: float
    entry_high: float
    stop_loss: float
    invalidation: str
    invalidation_price: float
    conditions: dict[str, Any]
    values: dict[str, float | None]


@runtime_checkable
class Strategy(Protocol):
    """What the signal engine and the backtester call."""

    strategy_id: str
    version: str
    params: StrategyParams

    def evaluate(
        self,
        candles: Sequence[Candle],
        snapshot: MarketSnapshot,
        filters: FilterContext | None = None,
    ) -> StrategyDecision: ...


class BaseStrategy:
    """Common evaluate path shared by the rule strategies."""

    strategy_id: ClassVar[str] = ""
    version: ClassVar[str] = ""
    PARAMS_CLS: ClassVar[type[StrategyParams]] = StrategyParams

    def __init__(self, params: StrategyParams | None = None) -> None:
        if params is None:
            params = self.PARAMS_CLS()
        if not isinstance(params, self.PARAMS_CLS):
            raise TypeError(
                f"{type(self).__name__} needs {self.PARAMS_CLS.__name__}, got {type(params).__name__}"
            )
        self.params: StrategyParams = params

    def with_params(self, **overrides: Any) -> "BaseStrategy":
        """Validated copy with parameters replaced (used by the grid search)."""
        known = {f.name for f in fields(self.params)}
        unknown = sorted(set(overrides) - known)
        if unknown:
            raise ValueError(f"unknown parameter(s) for {self.strategy_id}: {unknown}")
        return type(self)(replace(self.params, **overrides))

    def describe(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "version": self.version,
            "params": self.params.to_dict(),
        }

    def _setup(
        self, candles: Sequence[Candle], snapshot: MarketSnapshot
    ) -> tuple[Setup | None, tuple[str, ...]]:
        raise NotImplementedError

    def evaluate(
        self,
        candles: Sequence[Candle],
        snapshot: MarketSnapshot,
        filters: FilterContext | None = None,
    ) -> StrategyDecision:
        if snapshot.structure is None:
            raise ValueError("snapshot.structure is required for strategy evaluation")
        setup, reasons = self._setup(candles, snapshot)
        if setup is None:
            return StrategyDecision(
                strategy_id=self.strategy_id,
                strategy_version=self.version,
                index=snapshot.index,
                decision_time=snapshot.decision_time,
                reasons=reasons or ("no_setup",),
            )
        params = self.params
        ref = setup.reference_price
        stop = setup.stop_loss
        risk = abs(ref - stop)
        sign = 1.0 if setup.direction is Direction.LONG else -1.0
        tp1 = ref + sign * params.tp1_rr * risk
        tp2 = ref + sign * params.tp2_rr * risk
        tp3 = ref + sign * params.tp3_rr * risk
        rr = abs(tp1 - ref) / risk
        rr_tp2 = abs(tp2 - ref) / risk
        rr_tp3 = abs(tp3 - ref) / risk
        expires_at = snapshot.decision_time + timedelta(seconds=params.valid_bars * snapshot.timeframe.seconds)
        rationale = {
            "strategy_id": self.strategy_id,
            "strategy_version": self.version,
            "timeframe": snapshot.timeframe.value,
            "conditions": setup.conditions,
            "values": setup.values,
            "params": params.to_dict(),
        }
        candidate = SignalCandidate(
            symbol=snapshot.symbol,
            strategy_id=self.strategy_id,
            strategy_version=self.version,
            timeframe=snapshot.timeframe,
            direction=setup.direction,
            decision_time=snapshot.decision_time,
            bar_index=snapshot.index,
            entry_low=setup.entry_low,
            entry_high=setup.entry_high,
            reference_price=ref,
            stop_loss=stop,
            take_profit_1=tp1,
            take_profit_2=tp2,
            take_profit_3=tp3,
            rr=rr,
            rr_tp2=rr_tp2,
            rr_tp3=rr_tp3,
            invalidation=setup.invalidation,
            invalidation_price=setup.invalidation_price,
            expires_at=expires_at,
            rationale=rationale,
            params=params.to_dict(),
        )
        filter_result = apply_hard_filters(candidate, filters or FilterContext())
        if not filter_result.allowed:
            blocked_reasons = tuple(f"filter:{reason.value}" for reason in filter_result.reasons)
            return StrategyDecision(
                strategy_id=self.strategy_id,
                strategy_version=self.version,
                index=snapshot.index,
                decision_time=snapshot.decision_time,
                candidate=None,
                reasons=blocked_reasons + tuple(filter_result.details),
                filter_result=filter_result,
                setup_found=True,
            )
        return StrategyDecision(
            strategy_id=self.strategy_id,
            strategy_version=self.version,
            index=snapshot.index,
            decision_time=snapshot.decision_time,
            candidate=candidate,
            reasons=(),
            filter_result=filter_result,
            setup_found=True,
        )


def apply_hard_filters(candidate: SignalCandidate, filters: FilterContext) -> FilterResult:
    """Run the Phase 2 hard filters for a candidate at its decision time."""
    intent = OrderIntent(
        symbol=candidate.symbol,
        side=candidate.side,
        ts=candidate.decision_time,
        strategy_kind="directional",
    )
    return evaluate_hard_filters(
        intent,
        events=filters.events,
        open_positions=filters.open_positions,
        correlations=filters.correlations,
        quotes=filters.quotes,
        config=filters.filter_config,
        fee_bps=filters.fee_bps,
    )


def feature(features: Mapping[str, Any], key: str) -> Any:
    """Reading a feature key that may be missing (returns None instead of KeyError)."""
    try:
        return features[key]
    except KeyError:
        return None


def make_entry_zone(reference: float, atr: float | None, half_width_atr: float) -> tuple[float, float]:
    """Entry zone around the decision price, half-width in ATRs."""
    half = 0.0 if atr is None else half_width_atr * atr
    return reference - half, reference + half


__all__ = [
    "BaseStrategy",
    "Setup",
    "Strategy",
    "StrategyParams",
    "apply_hard_filters",
    "feature",
    "make_entry_zone",
]
