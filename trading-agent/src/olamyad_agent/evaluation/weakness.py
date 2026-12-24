"""Strategy weakness analysis per strategy and regime bucket (Phase 6).

Pure functions over trade logs (``TradeRecord`` objects produced by the
evaluator or the backtester). Trades are grouped by ``(strategy_id, regime)``;
the regime comes from the trade's stored rationale (``rationale["regime"]``,
written by the signal engine), falling back to ``"unknown"``.

A bucket is flagged as underperforming only when its sample reaches
``min_sample`` trades and at least one deterministic rule fires:

- ``expectancy_r < min_expectancy_r`` (default 0: live expectancy negative);
- ``profit_factor < min_profit_factor`` (default 1: losing money overall);
- ``win_rate < min_win_rate`` when a threshold is given.

Below the minimum sample the bucket is labelled ``insufficient_data`` and is
never flagged. Output ordering is sorted, so two runs on the same trades always
produce the same report.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..backtest import metrics as m
from ..backtest.models import TradeRecord

DEFAULT_MIN_SAMPLE = 20
DEFAULT_MIN_EXPECTANCY_R = 0.0
DEFAULT_MIN_PROFIT_FACTOR = 1.0


def regime_for_trade(trade: TradeRecord) -> str:
    """Regime bucket recorded on the trade rationale, else ``unknown``."""
    rationale = trade.rationale if isinstance(trade.rationale, Mapping) else {}
    regime = rationale.get("regime")
    if regime in (None, ""):
        return "unknown"
    return str(regime)


def _bucket_metrics(trades: Sequence[TradeRecord]) -> dict[str, Any]:
    return {
        "trade_count": len(trades),
        "net_pnl": m.net_pnl(trades),
        "win_rate": m.win_rate(trades),
        "expectancy": m.expectancy(trades),
        "expectancy_r": m.expectancy_r(trades),
        "profit_factor": (
            None if m.profit_factor(trades) is None or m.profit_factor(trades) == float("inf")
            else m.profit_factor(trades)
        ),
        "profit_factor_infinite": m.profit_factor(trades) == float("inf"),
    }


def _flag_reasons(
    trades: Sequence[TradeRecord],
    *,
    min_expectancy_r: float,
    min_profit_factor: float,
    min_win_rate: float | None,
) -> tuple[str, ...]:
    reasons: list[str] = []
    exp_r = m.expectancy_r(trades)
    if exp_r is not None and exp_r < min_expectancy_r:
        reasons.append("expectancy_r_below_threshold")
    pf = m.profit_factor(trades)
    if pf is not None and pf < min_profit_factor:
        reasons.append("profit_factor_below_threshold")
    wr = m.win_rate(trades)
    if min_win_rate is not None and wr is not None and wr < min_win_rate:
        reasons.append("win_rate_below_threshold")
    return tuple(reasons)


@dataclass(frozen=True)
class BucketBreakdown:
    """One (strategy, regime) bucket with its metrics and flag."""

    strategy_id: str
    regime: str
    trade_count: int
    insufficient_data: bool
    underperforming: bool
    reasons: tuple[str, ...]
    metrics: dict[str, Any]
    min_sample: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "regime": self.regime,
            "trade_count": self.trade_count,
            "sample_size": self.trade_count,
            "min_sample": self.min_sample,
            "insufficient_data": self.insufficient_data,
            "underperforming": self.underperforming,
            "reasons": list(self.reasons),
            "metrics": dict(self.metrics),
            "note": (
                f"insufficient data: {self.trade_count} trade(s), minimum {self.min_sample}"
                if self.insufficient_data
                else ""
            ),
        }


@dataclass(frozen=True)
class StrategyWeakness:
    """Strategy-level rollup across its regime buckets."""

    strategy_id: str
    trade_count: int
    insufficient_data: bool
    underperforming: bool
    flagged_regimes: tuple[str, ...]
    reasons: tuple[str, ...]
    metrics: dict[str, Any]
    min_sample: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "trade_count": self.trade_count,
            "sample_size": self.trade_count,
            "min_sample": self.min_sample,
            "insufficient_data": self.insufficient_data,
            "underperforming": self.underperforming,
            "flagged_regimes": list(self.flagged_regimes),
            "reasons": list(self.reasons),
            "metrics": dict(self.metrics),
        }


@dataclass(frozen=True)
class WeaknessReport:
    """All bucket breakdowns plus strategy rollups and flagged lists."""

    buckets: tuple[BucketBreakdown, ...]
    strategies: tuple[StrategyWeakness, ...]
    min_sample: int

    @property
    def flagged_buckets(self) -> tuple[BucketBreakdown, ...]:
        return tuple(b for b in self.buckets if b.underperforming)

    @property
    def flagged_strategies(self) -> tuple[StrategyWeakness, ...]:
        return tuple(s for s in self.strategies if s.underperforming)

    @property
    def insufficient_buckets(self) -> tuple[BucketBreakdown, ...]:
        return tuple(b for b in self.buckets if b.insufficient_data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_sample": self.min_sample,
            "buckets": [b.to_dict() for b in self.buckets],
            "strategies": [s.to_dict() for s in self.strategies],
            "flagged_buckets": [b.to_dict() for b in self.flagged_buckets],
            "flagged_strategies": [s.to_dict() for s in self.flagged_strategies],
        }


def analyze_weakness(
    trades: Sequence[TradeRecord],
    *,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    min_expectancy_r: float = DEFAULT_MIN_EXPECTANCY_R,
    min_profit_factor: float = DEFAULT_MIN_PROFIT_FACTOR,
    min_win_rate: float | None = None,
) -> WeaknessReport:
    """Group trades by (strategy, regime), compute metrics and flag weaknesses."""
    if min_sample < 1:
        raise ValueError("min_sample must be at least 1")
    groups: dict[tuple[str, str], list[TradeRecord]] = {}
    for trade in trades:
        key = (str(trade.strategy_id), regime_for_trade(trade))
        groups.setdefault(key, []).append(trade)

    buckets: list[BucketBreakdown] = []
    for (strategy_id, regime) in sorted(groups):
        bucket_trades = groups[(strategy_id, regime)]
        count = len(bucket_trades)
        insufficient = count < min_sample
        if insufficient:
            reasons: tuple[str, ...] = ("insufficient_data",)
            underperforming = False
        else:
            reasons = _flag_reasons(
                bucket_trades,
                min_expectancy_r=min_expectancy_r,
                min_profit_factor=min_profit_factor,
                min_win_rate=min_win_rate,
            )
            underperforming = bool(reasons)
        buckets.append(
            BucketBreakdown(
                strategy_id=strategy_id,
                regime=regime,
                trade_count=count,
                insufficient_data=insufficient,
                underperforming=underperforming,
                reasons=reasons,
                metrics=_bucket_metrics(bucket_trades),
                min_sample=min_sample,
            )
        )

    by_strategy: dict[str, list[TradeRecord]] = {}
    for trade in trades:
        by_strategy.setdefault(str(trade.strategy_id), []).append(trade)
    strategies: list[StrategyWeakness] = []
    for strategy_id in sorted(by_strategy):
        strategy_trades = by_strategy[strategy_id]
        count = len(strategy_trades)
        insufficient = count < min_sample
        flagged_regimes = tuple(
            b.regime for b in buckets if b.strategy_id == strategy_id and b.underperforming
        )
        if insufficient:
            reasons = ("insufficient_data",)
        else:
            reasons = _flag_reasons(
                strategy_trades,
                min_expectancy_r=min_expectancy_r,
                min_profit_factor=min_profit_factor,
                min_win_rate=min_win_rate,
            )
        underperforming = (not insufficient) and (bool(reasons) or bool(flagged_regimes))
        strategies.append(
            StrategyWeakness(
                strategy_id=strategy_id,
                trade_count=count,
                insufficient_data=insufficient,
                underperforming=underperforming,
                flagged_regimes=flagged_regimes,
                reasons=reasons,
                metrics=_bucket_metrics(strategy_trades),
                min_sample=min_sample,
            )
        )

    return WeaknessReport(
        buckets=tuple(buckets),
        strategies=tuple(strategies),
        min_sample=min_sample,
    )


__all__ = [
    "BucketBreakdown",
    "DEFAULT_MIN_EXPECTANCY_R",
    "DEFAULT_MIN_PROFIT_FACTOR",
    "DEFAULT_MIN_SAMPLE",
    "StrategyWeakness",
    "WeaknessReport",
    "analyze_weakness",
    "regime_for_trade",
]
