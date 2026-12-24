"""Walk-forward validation runner (Phase 3, ARCHITECTURE.md Part A:G).

Rolling train/test windows over one candle series:

    [---- train window ----)[-- test window --)
        [---- train window ----)[-- test window --)   (step = test length by default)

For every fold the parameter grid is evaluated on the **train window only**;
the parameter set with the best train score (subject to a minimum trade count)
is then run once on the unseen test window. Out-of-sample trades from all test
windows are concatenated into one report, together with:

- a **parameter sensitivity grid**: every grid combination's test-window
  result per fold, plus how the chosen set's immediate grid neighbours fared
  (a parameter set that only works at one lucky point is flagged);
- a **multiple-testing note** with the number of configurations and folds
  searched and the deflated Sharpe ratio of the out-of-sample returns.

Warm-up bars before each window start are prepended as history only (they are
never traded): the decision window begins at ``start`` and the backtester only
evaluates decisions from ``start_index`` onwards. Test windows do not overlap
when ``step_bars >= test_bars`` (enforced) so out-of-sample trades are never
counted twice.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..data.schemas import Candle, Timeframe
from ..strategies.base import BaseStrategy, Strategy
from ..strategies.models import FilterContext
from .engine import run_backtest
from .metrics import (
    deflated_sharpe_ratio,
    equity_returns,
    expectancy_r,
    net_pnl,
    profit_factor,
    summarize,
    win_rate,
)
from .models import BacktestConfig, BacktestResult, TradeRecord

SELECTION_METRICS = ("net_pnl", "expectancy_r", "profit_factor", "win_rate", "return_pct")

# metric fields kept for each grid combination in the sensitivity grid
SENSITIVITY_FIELDS = (
    "trade_count",
    "net_pnl",
    "expectancy_r",
    "win_rate",
    "profit_factor",
    "max_drawdown_pct",
    "total_return_pct",
)


def periods_per_year_for(timeframe: Timeframe) -> float:
    """Bars per year for a 24/7 market at this timeframe (365 days)."""
    return 365.0 * 24.0 * 3600.0 / timeframe.seconds


class ParameterGrid:
    """Cartesian product of parameter overrides, expanded deterministically."""

    def __init__(self, space: Mapping[str, Sequence[Any]]) -> None:
        if not space:
            raise ValueError("parameter space must not be empty")
        self.space: dict[str, tuple[Any, ...]] = {}
        for key, values in space.items():
            values_tuple = tuple(values)
            if not values_tuple:
                raise ValueError(f"parameter {key!r} has no values")
            self.space[str(key)] = values_tuple

    def expand(self) -> list[dict[str, Any]]:
        keys = list(self.space)
        return [
            dict(zip(keys, combo))
            for combo in itertools.product(*(self.space[k] for k in keys))
        ]

    def labels(self) -> list[str]:
        return [label_for(overrides) for overrides in self.expand()]

    def neighbours(self, overrides: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Grid points one step away in exactly one parameter dimension."""
        result: list[dict[str, Any]] = []
        for key, values in self.space.items():
            try:
                position = values.index(overrides[key])
            except ValueError:
                continue
            for neighbour_pos in (position - 1, position + 1):
                if 0 <= neighbour_pos < len(values):
                    neighbour = dict(overrides)
                    neighbour[key] = values[neighbour_pos]
                    result.append(neighbour)
        return result

    def __len__(self) -> int:
        size = 1
        for values in self.space.values():
            size *= len(values)
        return size


def label_for(overrides: Mapping[str, Any]) -> str:
    return ",".join(f"{key}={overrides[key]}" for key in sorted(overrides))


@dataclass(frozen=True)
class Fold:
    """Index ranges of one walk-forward fold."""

    index: int
    train_start: int
    train_end: int
    test_start: int
    test_end: int


def make_folds(n_bars: int, config: "WalkForwardConfig") -> list[Fold]:
    step = config.step_bars if config.step_bars is not None else config.test_bars
    folds: list[Fold] = []
    start = 0
    while start + config.train_bars + config.test_bars <= n_bars:
        train_start = start
        train_end = start + config.train_bars
        test_start = train_end
        test_end = test_start + config.test_bars
        folds.append(Fold(len(folds), train_start, train_end, test_start, test_end))
        start += step
    return folds


@dataclass(frozen=True)
class WalkForwardConfig:
    """Window sizes and selection policy for the walk-forward runner."""

    train_bars: int
    test_bars: int
    step_bars: int | None = None
    warmup_bars: int = 0
    selection_metric: str = "net_pnl"
    min_train_trades: int = 1
    backtest: BacktestConfig = field(default_factory=BacktestConfig)
    periods_per_year: float | None = None

    def __post_init__(self) -> None:
        if self.train_bars < 1 or self.test_bars < 1:
            raise ValueError("train_bars and test_bars must be at least 1")
        step = self.step_bars if self.step_bars is not None else self.test_bars
        if step < self.test_bars:
            raise ValueError("step_bars must be >= test_bars so test windows never overlap")
        if self.warmup_bars < 0:
            raise ValueError("warmup_bars must be non-negative")
        if self.selection_metric not in SELECTION_METRICS:
            raise ValueError(
                f"selection_metric must be one of {SELECTION_METRICS}, got {self.selection_metric!r}"
            )
        if self.min_train_trades < 0:
            raise ValueError("min_train_trades must be non-negative")

    @property
    def effective_step(self) -> int:
        return self.step_bars if self.step_bars is not None else self.test_bars


def _selection_score(result: BacktestResult, metric: str) -> float | None:
    trades = result.trades
    if not trades:
        return None
    if metric == "net_pnl":
        return net_pnl(trades)
    if metric == "expectancy_r":
        return expectancy_r(trades)
    if metric == "profit_factor":
        return profit_factor(trades)
    if metric == "win_rate":
        return win_rate(trades)
    if metric == "return_pct":
        if result.initial_equity <= 0:
            return None
        return (result.final_equity / result.initial_equity - 1.0) * 100.0
    raise ValueError(f"unknown selection metric {metric!r}")


def _safe_number(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _metric_subset(result: BacktestResult, periods_per_year: float) -> dict[str, Any]:
    report = result.performance(periods_per_year=periods_per_year).to_dict()
    subset = {name: report.get(name) for name in SENSITIVITY_FIELDS}
    subset["trade_count"] = len(result.trades)
    subset["net_pnl"] = _safe_number(report.get("net_pnl")) or 0.0
    subset["expectancy_r"] = _safe_number(report.get("expectancy_r"))
    subset["win_rate"] = _safe_number(report.get("win_rate"))
    subset["profit_factor"] = _safe_number(report.get("profit_factor"))
    subset["max_drawdown_pct"] = report.get("max_drawdown_pct", 0.0)
    subset["total_return_pct"] = _safe_number(report.get("total_return_pct"))
    return subset


@dataclass
class FoldResult:
    """Everything that happened in one fold."""

    index: int
    train_range: tuple[int, int]
    test_range: tuple[int, int]
    chosen_label: str
    chosen_params: dict[str, Any]
    eligible: bool
    fallback_used: bool
    train_metrics: dict[str, Any]
    test_metrics: dict[str, Any]
    train_scores: dict[str, float | None]
    sensitivity: dict[str, dict[str, Any]]
    neighbor_labels: list[str]
    neighbor_positive_ratio: float | None
    test_trades: list[TradeRecord] = field(default_factory=list)
    test_equity: list[float] = field(default_factory=list)
    bars_in_market: int = 0
    test_bars: int = 0

    def to_dict(self, include_trades: bool = False) -> dict[str, Any]:
        out = {
            "index": self.index,
            "train_range": list(self.train_range),
            "test_range": list(self.test_range),
            "chosen_label": self.chosen_label,
            "chosen_params": self.chosen_params,
            "eligible": self.eligible,
            "fallback_used": self.fallback_used,
            "train_metrics": self.train_metrics,
            "test_metrics": self.test_metrics,
            "train_scores": self.train_scores,
            "sensitivity": self.sensitivity,
            "neighbor_labels": self.neighbor_labels,
            "neighbor_positive_ratio": self.neighbor_positive_ratio,
        }
        if include_trades:
            out["test_trades"] = [t.to_dict() for t in self.test_trades]
        return out


def multiple_testing_note(
    grid_size: int,
    folds: int,
    oos_trades: int,
    dsr: float | None,
) -> dict[str, Any]:
    """Numbers and plain-language note on selection bias in a walk-forward report."""
    evaluations = grid_size * folds
    if dsr is None:
        dsr_text = (
            "deflated Sharpe is undefined here (too few out-of-sample returns or "
            "no variance), so no significance claim is made"
        )
    elif dsr >= 0.95:
        dsr_text = (
            f"deflated Sharpe ratio with {grid_size} trials = {dsr:.3f}: at or above 0.95, "
            "the out-of-sample Sharpe survives the multiple-testing haircut"
        )
    else:
        dsr_text = (
            f"deflated Sharpe ratio with {grid_size} trials = {dsr:.3f}: below 0.95, so the "
            f"out-of-sample Sharpe is not distinguishable from the best of {grid_size} "
            "zero-skill trials"
        )
    note = (
        f"Each of {folds} fold(s) searched {grid_size} parameter set(s) on its train window "
        f"({evaluations} in-sample evaluations in total); the chosen set is the argmax of a "
        "noisy train score, so train metrics are optimistically biased and are not evidence. "
        f"Only the {oos_trades} out-of-sample test trade(s) are evidence. A neighbour "
        "sensitivity ratio near 0 means the chosen parameters only work at one grid point "
        "(overfitting); " + dsr_text + "."
    )
    return {
        "grid_size": grid_size,
        "folds": folds,
        "train_evaluations": evaluations,
        "oos_trades": oos_trades,
        "deflated_sharpe": dsr,
        "note": note,
    }


@dataclass
class WalkForwardReport:
    """Aggregated out-of-sample report over every fold."""

    strategy_id: str
    strategy_version: str
    symbol: str
    timeframe: Timeframe
    config: WalkForwardConfig
    grid_size: int
    grid_labels: list[str]
    folds: list[FoldResult]
    oos_trades: list[TradeRecord]
    oos_equity: list[float]
    oos_metrics: dict[str, Any]
    sensitivity_summary: dict[str, dict[str, Any]]
    multiple_testing: dict[str, Any]
    periods_per_year: float

    def to_dict(self, include_trades: bool = False, include_equity: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "symbol": self.symbol,
            "timeframe": self.timeframe.value,
            "grid_size": self.grid_size,
            "grid_labels": self.grid_labels,
            "folds": [f.to_dict(include_trades=include_trades) for f in self.folds],
            "oos_metrics": self.oos_metrics,
            "sensitivity_summary": self.sensitivity_summary,
            "multiple_testing": self.multiple_testing,
            "periods_per_year": self.periods_per_year,
        }
        if include_trades:
            out["oos_trades"] = [t.to_dict() for t in self.oos_trades]
        if include_equity:
            out["oos_equity"] = list(self.oos_equity)
        return out


def _run_window(
    candles: Sequence[Candle],
    strategy: Strategy,
    backtest_config: BacktestConfig,
    *,
    start: int,
    end: int,
    warmup: int,
    filters: FilterContext | None,
) -> BacktestResult:
    slice_start = max(0, start - warmup)
    window = list(candles[slice_start:end])
    return run_backtest(
        window,
        strategy,
        backtest_config,
        start_index=start - slice_start,
        end_index=len(window),
        filters=filters,
    )


def run_walk_forward(
    candles: Sequence[Candle],
    strategy: BaseStrategy,
    grid: ParameterGrid,
    config: WalkForwardConfig,
    *,
    filters: FilterContext | None = None,
) -> WalkForwardReport:
    """Run rolling walk-forward validation and return the out-of-sample report."""
    folds = make_folds(len(candles), config)
    if not folds:
        raise ValueError(
            f"not enough candles ({len(candles)}) for train_bars={config.train_bars} + "
            f"test_bars={config.test_bars}"
        )
    periods = config.periods_per_year or periods_per_year_for(config.backtest.timeframe)
    combos = grid.expand()
    labels = [label_for(c) for c in combos]
    strategies = [strategy.with_params(**combo) for combo in combos]

    fold_results: list[FoldResult] = []
    oos_trades: list[TradeRecord] = []
    oos_equity: list[float] = []
    running_equity = config.backtest.initial_equity
    total_test_bars = 0
    total_in_market = 0

    for fold in folds:
        train_results: list[BacktestResult] = []
        train_scores: dict[str, float | None] = {}
        for combo_label, strat in zip(labels, strategies):
            result = _run_window(
                candles,
                strat,
                config.backtest,
                start=fold.train_start,
                end=fold.train_end,
                warmup=config.warmup_bars,
                filters=filters,
            )
            train_results.append(result)
            score = _selection_score(result, config.selection_metric)
            if len(result.trades) < config.min_train_trades:
                score = None
            train_scores[combo_label] = score

        # pick the best train score; ties keep the earlier grid order
        best_pos: int | None = None
        best_score: float | None = None
        for pos, combo_label in enumerate(labels):
            score = train_scores[combo_label]
            if score is None:
                continue
            if best_pos is None or score > best_score:  # type: ignore[operator]
                best_pos = pos
                best_score = score
        eligible = best_pos is not None
        fallback = False
        if best_pos is None:
            # no combination met the trade-count floor: still report the best raw score
            fallback = True
            raw_scores = [
                _selection_score(r, config.selection_metric) for r in train_results
            ]
            numeric = [s for s in raw_scores if s is not None]
            if numeric:
                target = max(numeric)
                best_pos = raw_scores.index(target)
            else:
                best_pos = 0
        chosen = combos[best_pos]
        chosen_label = labels[best_pos]
        chosen_strategy = strategies[best_pos]
        train_result = train_results[best_pos]
        train_metrics = train_result.performance(periods_per_year=periods).to_dict()

        # out-of-sample evaluation of the chosen params
        test_result = _run_window(
            candles,
            chosen_strategy,
            config.backtest,
            start=fold.test_start,
            end=fold.test_end,
            warmup=config.warmup_bars,
            filters=filters,
        )
        test_metrics = test_result.performance(periods_per_year=periods).to_dict()

        # parameter sensitivity grid: every combo on this fold's test window
        sensitivity: dict[str, dict[str, Any]] = {}
        for combo_label, strat in zip(labels, strategies):
            if combo_label == chosen_label:
                sens_result = test_result
            else:
                sens_result = _run_window(
                    candles,
                    strat,
                    config.backtest,
                    start=fold.test_start,
                    end=fold.test_end,
                    warmup=config.warmup_bars,
                    filters=filters,
                )
            sensitivity[combo_label] = _metric_subset(sens_result, periods)

        neighbour_labels = [
            label_for(n) for n in grid.neighbours(chosen) if label_for(n) in sensitivity
        ]
        if neighbour_labels:
            positive = sum(
                1 for lab in neighbour_labels if (sensitivity[lab]["net_pnl"] or 0.0) > 0
            )
            neighbour_ratio: float | None = positive / len(neighbour_labels)
        else:
            neighbour_ratio = None

        fold_results.append(
            FoldResult(
                index=fold.index,
                train_range=(fold.train_start, fold.train_end),
                test_range=(fold.test_start, fold.test_end),
                chosen_label=chosen_label,
                chosen_params=dict(chosen),
                eligible=eligible,
                fallback_used=fallback,
                train_metrics=train_metrics,
                test_metrics=test_metrics,
                train_scores=train_scores,
                sensitivity=sensitivity,
                neighbor_labels=neighbour_labels,
                neighbor_positive_ratio=neighbour_ratio,
                test_trades=list(test_result.trades),
                test_equity=[p.equity for p in test_result.equity_curve],
                bars_in_market=test_result.bars_in_market,
                test_bars=test_result.bars,
            )
        )

        # stitch out-of-sample equity: each fold's curve is scaled to continue
        # from the running out-of-sample equity.
        fold_equity = [p.equity for p in test_result.equity_curve]
        if fold_equity:
            scale = running_equity / config.backtest.initial_equity
            oos_equity.extend(value * scale for value in fold_equity)
            running_equity = fold_equity[-1] * scale
        oos_trades.extend(test_result.trades)
        total_test_bars += test_result.bars
        total_in_market += test_result.bars_in_market

    oos_report = summarize(
        oos_trades,
        oos_equity,
        initial_equity=config.backtest.initial_equity,
        bars=total_test_bars,
        in_market_bars=total_in_market,
        periods_per_year=periods,
    ).to_dict()

    # aggregate sensitivity across folds per combo
    sensitivity_summary: dict[str, dict[str, Any]] = {}
    for combo_label in labels:
        rows = [f.sensitivity[combo_label] for f in fold_results if combo_label in f.sensitivity]
        trades = sum(int(r["trade_count"] or 0) for r in rows)
        total_net = sum(float(r["net_pnl"] or 0.0) for r in rows)
        positive_folds = sum(1 for r in rows if (r["net_pnl"] or 0.0) > 0)
        r_values = [r["expectancy_r"] for r in rows if r["expectancy_r"] is not None]
        sensitivity_summary[combo_label] = {
            "folds": len(rows),
            "test_trades": trades,
            "total_test_net_pnl": total_net,
            "positive_test_folds": positive_folds,
            "mean_test_expectancy_r": (sum(r_values) / len(r_values)) if r_values else None,
        }

    grid_size = len(combos)
    dsr = deflated_sharpe_ratio(equity_returns(oos_equity), trials=grid_size)
    mt = multiple_testing_note(
        grid_size=grid_size,
        folds=len(fold_results),
        oos_trades=len(oos_trades),
        dsr=dsr,
    )

    return WalkForwardReport(
        strategy_id=strategy.strategy_id,
        strategy_version=strategy.version,
        symbol=config.backtest.symbol,
        timeframe=config.backtest.timeframe,
        config=config,
        grid_size=grid_size,
        grid_labels=labels,
        folds=fold_results,
        oos_trades=oos_trades,
        oos_equity=oos_equity,
        oos_metrics=oos_report,
        sensitivity_summary=sensitivity_summary,
        multiple_testing=mt,
        periods_per_year=periods,
    )


__all__ = [
    "Fold",
    "FoldResult",
    "ParameterGrid",
    "SELECTION_METRICS",
    "WalkForwardConfig",
    "WalkForwardReport",
    "label_for",
    "make_folds",
    "multiple_testing_note",
    "periods_per_year_for",
    "run_walk_forward",
]
