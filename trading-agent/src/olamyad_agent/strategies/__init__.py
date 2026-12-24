"""Strategy layer (Phase 3): versioned, transparent rule strategies.

- ``context.py``  causal market view: indicator series + structure per bar
- ``base.py``     Strategy protocol, versioned params, TP placement, hard filters
- ``trend_pullback.py`` / ``range_fade.py`` / ``breakout.py`` the three rule strategies
- ``models.py``   SignalCandidate, StrategyDecision, FilterContext

Each strategy emits a SignalCandidate only when every documented rule holds and
the Phase 2 hard filters allow the direction at the decision time; otherwise the
decision is "no setup" with the failed conditions named. Specs: docs/STRATEGIES.md.
"""

from .base import (
    BaseStrategy,
    Setup,
    Strategy,
    StrategyParams,
    apply_hard_filters,
    make_entry_zone,
)
from .breakout import BreakoutParams, BreakoutVolumeStrategy
from .context import FeatureView, MarketSeries, MarketSnapshot, StructureSnapshot
from .models import FilterContext, SignalCandidate, StrategyDecision
from .range_fade import RangeFadeParams, RangeFadeStrategy
from .trend_pullback import TrendPullbackParams, TrendPullbackStrategy

STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    TrendPullbackStrategy.strategy_id: TrendPullbackStrategy,
    RangeFadeStrategy.strategy_id: RangeFadeStrategy,
    BreakoutVolumeStrategy.strategy_id: BreakoutVolumeStrategy,
}


def get_strategy(strategy_id: str, **params: object) -> BaseStrategy:
    """Instantiate a registered strategy by id with optional parameter overrides."""
    if strategy_id not in STRATEGY_REGISTRY:
        raise KeyError(f"unknown strategy id {strategy_id!r}; known: {sorted(STRATEGY_REGISTRY)}")
    cls = STRATEGY_REGISTRY[strategy_id]
    if not params:
        return cls()
    return cls().with_params(**params)


__all__ = [
    "BaseStrategy",
    "BreakoutParams",
    "BreakoutVolumeStrategy",
    "FeatureView",
    "FilterContext",
    "MarketSeries",
    "MarketSnapshot",
    "RangeFadeParams",
    "RangeFadeStrategy",
    "STRATEGY_REGISTRY",
    "Setup",
    "SignalCandidate",
    "Strategy",
    "StrategyDecision",
    "StrategyParams",
    "StructureSnapshot",
    "TrendPullbackParams",
    "TrendPullbackStrategy",
    "apply_hard_filters",
    "get_strategy",
    "make_entry_zone",
]
