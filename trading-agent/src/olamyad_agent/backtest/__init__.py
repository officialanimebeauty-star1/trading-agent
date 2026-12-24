"""Backtesting and evaluation layer (Phase 3).

- ``costs.py``      fees (maker/taker), spread, adverse slippage, gap-aware fills
- ``models.py``     config, trade log records (MAE/MFE), equity points, result
- ``engine.py``     event-driven backtester: signal -> risk gate -> order -> fills
- ``metrics.py``    pure metric functions (PnL, win rate, payoff, Sharpe, drawdown, ...)
- ``walkforward.py`` rolling train/test runner, grid search, sensitivity, multiple-testing note
- ``sample.py``     runnable sample backtest on the Phase 2 fixture

No network, no database, no profit claims: every number comes from the trade
log and equity series of the run that produced it.
"""

from .costs import CostModel
from .engine import Backtester, run_backtest
from .metrics import (
    DrawdownStats,
    PerformanceReport,
    deflated_sharpe_ratio,
    max_drawdown,
    max_drawdown_duration,
    summarize,
)
from .models import (
    BacktestConfig,
    BacktestResult,
    EntryRejection,
    EquityPoint,
    ExitFill,
    FilterBlockRecord,
    TradeRecord,
    TrailingStop,
)
from .walkforward import (
    Fold,
    FoldResult,
    ParameterGrid,
    WalkForwardConfig,
    WalkForwardReport,
    make_folds,
    run_walk_forward,
)

__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "Backtester",
    "CostModel",
    "DrawdownStats",
    "EntryRejection",
    "EquityPoint",
    "ExitFill",
    "FilterBlockRecord",
    "Fold",
    "FoldResult",
    "ParameterGrid",
    "PerformanceReport",
    "TradeRecord",
    "TrailingStop",
    "WalkForwardConfig",
    "WalkForwardReport",
    "deflated_sharpe_ratio",
    "make_folds",
    "max_drawdown",
    "max_drawdown_duration",
    "run_backtest",
    "run_walk_forward",
    "summarize",
]
