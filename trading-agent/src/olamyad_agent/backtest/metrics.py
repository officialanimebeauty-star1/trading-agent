"""Pure performance-metric functions (Phase 3).

Every function takes the trade log (``TradeRecord`` objects, net of all modelled
costs) or an equity series (floats, one per bar close) and returns a number or
``None`` when the metric is undefined for that sample. No I/O, no state.

Conventions (also used by the tests and docs/BACKTEST.md):

- A trade is a **win** when its ``net_pnl`` is strictly positive, a **loss**
  when strictly negative; break-even trades count in ``trade_count`` only.
- ``win_rate`` = wins / trade_count.
- ``payoff_ratio`` = average win / average loss, both as positive magnitudes.
- ``expectancy`` = mean net PnL per trade (currency); ``expectancy_r`` = mean
  R multiple per trade (``r_multiple`` = net PnL / initial risk at the stop).
- ``profit_factor`` = sum of net profits / sum of net losses (``inf`` when there
  are no losing trades, ``None`` when there are no trades).
- ``sharpe_ratio`` / ``sortino_ratio`` are annualized from the per-bar simple
  returns of the equity series with a configurable ``periods_per_year``
  (e.g. 252 trading days, 365*24 for 1h crypto bars, 1 for tests).
- Drawdown is measured on the equity series: peak-to-trough percentage, the
  absolute drop, and how long equity stayed below its running peak.
- ``deflated_sharpe_ratio`` (Bailey & Lopez de Prado, 2014) adjusts the observed
  per-bar Sharpe for skew, kurtosis and the number of trials searched.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any, Sequence

from .models import TradeRecord


def trade_count(trades: Sequence[TradeRecord]) -> int:
    return len(trades)


def net_pnl(trades: Sequence[TradeRecord]) -> float:
    """Sum of net trade PnL (after fees, spread and slippage)."""
    return float(sum(t.net_pnl for t in trades))


def gross_profit(trades: Sequence[TradeRecord]) -> float:
    """Sum of the positive net trade results (0 when none)."""
    return float(sum(t.net_pnl for t in trades if t.net_pnl > 0))


def gross_loss(trades: Sequence[TradeRecord]) -> float:
    """Sum of the absolute negative net trade results, as a positive number."""
    return float(-sum(t.net_pnl for t in trades if t.net_pnl < 0))


def winning_trades(trades: Sequence[TradeRecord]) -> list[TradeRecord]:
    return [t for t in trades if t.net_pnl > 0]


def losing_trades(trades: Sequence[TradeRecord]) -> list[TradeRecord]:
    return [t for t in trades if t.net_pnl < 0]


def win_rate(trades: Sequence[TradeRecord]) -> float | None:
    """Winning trades divided by all trades; None when there are no trades."""
    if not trades:
        return None
    return len(winning_trades(trades)) / len(trades)


def average_win(trades: Sequence[TradeRecord]) -> float | None:
    wins = winning_trades(trades)
    if not wins:
        return None
    return float(sum(t.net_pnl for t in wins) / len(wins))


def average_loss(trades: Sequence[TradeRecord]) -> float | None:
    """Mean losing trade as a positive magnitude; None when there are no losses."""
    losses = losing_trades(trades)
    if not losses:
        return None
    return float(-sum(t.net_pnl for t in losses) / len(losses))


def payoff_ratio(trades: Sequence[TradeRecord]) -> float | None:
    """Average win divided by average loss (magnitudes); None if either is missing."""
    win = average_win(trades)
    loss = average_loss(trades)
    if win is None or loss is None or loss == 0:
        return None
    return win / loss


def expectancy(trades: Sequence[TradeRecord]) -> float | None:
    """Mean net PnL per trade; None when there are no trades."""
    if not trades:
        return None
    return net_pnl(trades) / len(trades)


def expectancy_r(trades: Sequence[TradeRecord]) -> float | None:
    """Mean R multiple per trade; None when there are no trades."""
    if not trades:
        return None
    return float(sum(t.r_multiple for t in trades) / len(trades))


def profit_factor(trades: Sequence[TradeRecord]) -> float | None:
    """Gross profit divided by gross loss; None with no trades, inf with no losses."""
    if not trades:
        return None
    profit = gross_profit(trades)
    loss = gross_loss(trades)
    if loss == 0:
        return math.inf if profit > 0 else None
    return profit / loss


def avg_planned_rr(trades: Sequence[TradeRecord]) -> float | None:
    """Mean planned reward-to-risk (TP1 vs stop at signal time); None with no trades."""
    if not trades:
        return None
    return float(sum(t.planned_rr for t in trades) / len(trades))


def equity_returns(equity: Sequence[float]) -> list[float]:
    """Per-step simple returns of an equity series: r[i] = eq[i]/eq[i-1] - 1."""
    returns: list[float] = []
    for prev, cur in zip(equity, equity[1:]):
        if prev <= 0:
            returns.append(0.0)
        else:
            returns.append(cur / prev - 1.0)
    return returns


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def sharpe_ratio(
    returns: Sequence[float],
    periods_per_year: float = 252.0,
    risk_free: float = 0.0,
) -> float | None:
    """Annualized Sharpe ratio of per-period returns.

    ``risk_free`` is an annual rate. Uses the sample standard deviation
    (ddof=1). None when fewer than two returns or zero variance.
    """
    if len(returns) < 2 or periods_per_year <= 0:
        return None
    rf_period = risk_free / periods_per_year
    excess = [r - rf_period for r in returns]
    mean = _mean(excess)
    var = sum((r - mean) ** 2 for r in excess) / (len(excess) - 1)
    if var <= 0:
        return None
    return mean / math.sqrt(var) * math.sqrt(periods_per_year)


def sortino_ratio(
    returns: Sequence[float],
    periods_per_year: float = 252.0,
    target: float = 0.0,
) -> float | None:
    """Annualized Sortino ratio: mean excess / downside deviation * sqrt(periods).

    Downside deviation is ``sqrt(mean(min(r - target, 0)^2))`` over every
    period (the standard target semi-deviation). None with fewer than two
    returns or no downside deviation.
    """
    if len(returns) < 2 or periods_per_year <= 0:
        return None
    excess = [r - target for r in returns]
    downside = [min(e, 0.0) ** 2 for e in excess]
    downside_dev = math.sqrt(sum(downside) / len(excess))
    if downside_dev <= 0:
        return None
    return _mean(excess) / downside_dev * math.sqrt(periods_per_year)


@dataclass(frozen=True)
class DrawdownStats:
    """Peak-to-trough drawdown of an equity series and its duration."""

    max_drawdown_pct: float
    max_drawdown_abs: float
    peak_index: int
    trough_index: int
    recovery_index: int | None
    duration_bars: int


def max_drawdown(equity: Sequence[float]) -> DrawdownStats:
    """Largest peak-to-trough decline of an equity series.

    ``duration_bars`` runs from the peak of the worst drawdown to the first bar
    where equity regains that peak, or to the last bar when it never does.
    """
    if not equity:
        return DrawdownStats(0.0, 0.0, 0, 0, None, 0)
    peak = float(equity[0])
    peak_idx = 0
    best_dd_pct = 0.0
    best_dd_abs = 0.0
    best_peak_idx = 0
    best_trough_idx = 0
    for i, value in enumerate(equity):
        value = float(value)
        if value > peak:
            peak = value
            peak_idx = i
        dd_abs = peak - value
        dd_pct = (dd_abs / peak * 100.0) if peak > 0 else 0.0
        if dd_pct > best_dd_pct:
            best_dd_pct = dd_pct
            best_dd_abs = dd_abs
            best_peak_idx = peak_idx
            best_trough_idx = i
    recovery: int | None = None
    if best_dd_pct > 0:
        peak_value = float(equity[best_peak_idx])
        for j in range(best_trough_idx + 1, len(equity)):
            if float(equity[j]) >= peak_value:
                recovery = j
                break
    end_idx = recovery if recovery is not None else len(equity) - 1
    duration = end_idx - best_peak_idx if best_dd_pct > 0 else 0
    return DrawdownStats(
        max_drawdown_pct=best_dd_pct,
        max_drawdown_abs=best_dd_abs,
        peak_index=best_peak_idx,
        trough_index=best_trough_idx,
        recovery_index=recovery,
        duration_bars=duration,
    )


def max_drawdown_duration(equity: Sequence[float]) -> int:
    """Longest run of bars closed strictly below the running equity peak."""
    if not equity:
        return 0
    peak = float(equity[0])
    peak_idx = 0
    longest = 0
    for i in range(1, len(equity)):
        value = float(equity[i])
        if value >= peak:
            longest = max(longest, i - 1 - peak_idx)
            peak = value
            peak_idx = i
    longest = max(longest, len(equity) - 1 - peak_idx if float(equity[-1]) < peak else 0)
    return longest


def exposure(in_market_bars: int, total_bars: int) -> float | None:
    """Fraction of bars with an open position; None when total_bars is 0."""
    if total_bars <= 0:
        return None
    return min(1.0, max(0.0, in_market_bars / total_bars))


def _standard_normal_cdf(x: float) -> float:
    return NormalDist().cdf(x)


def deflated_sharpe_ratio(returns: Sequence[float], trials: int) -> float | None:
    """Deflated Sharpe ratio (Bailey & Lopez de Prado) as a probability in [0, 1].

    ``returns`` are per-period returns of the selected strategy; ``trials`` is
    the number of independent strategy configurations tried before selecting
    it. The result is the probability that the true Sharpe exceeds the maximum
    Sharpe expected from ``trials`` zero-skill strategies (so ~0.5 is a coin
    flip and above ~0.95 is the usual bar). None when undefined (< 4 returns,
    non-positive variance, or trials < 1).
    """
    n = len(returns)
    if n < 4 or trials < 1:
        return None
    values = [float(r) for r in returns]
    mean = _mean(values)
    variance = sum((r - mean) ** 2 for r in values) / (n - 1)
    if variance <= 0:
        return None
    std = math.sqrt(variance)
    sr = mean / std
    m3 = sum((r - mean) ** 3 for r in values) / n
    m4 = sum((r - mean) ** 4 for r in values) / n
    skew = m3 / std**3
    kurt = m4 / std**4  # raw kurtosis (3 for a normal distribution)
    v = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if v <= 0:
        return None
    nd = NormalDist()
    gamma = 0.5772156649015329
    if trials == 1:
        sr0 = 0.0
    else:
        z1 = nd.inv_cdf(1.0 - 1.0 / trials)
        z2 = nd.inv_cdf(1.0 - 1.0 / (trials * math.e))
        sr0 = math.sqrt(v) * ((1.0 - gamma) * z1 + gamma * z2)
    stat = (sr - sr0) * math.sqrt(n - 1) / math.sqrt(v)
    return _standard_normal_cdf(stat)


@dataclass(frozen=True)
class PerformanceReport:
    """All headline metrics for one backtest or out-of-sample aggregate."""

    trade_count: int
    winning_trades: int
    losing_trades: int
    net_pnl: float
    gross_profit: float
    gross_loss: float
    profit_factor: float | None
    win_rate: float | None
    payoff_ratio: float | None
    expectancy: float | None
    expectancy_r: float | None
    avg_planned_rr: float | None
    sharpe: float | None
    sortino: float | None
    max_drawdown_pct: float
    max_drawdown_abs: float
    max_drawdown_duration_bars: int
    exposure: float | None
    final_equity: float | None
    total_return_pct: float | None
    periods_per_year: float

    def to_dict(self) -> dict[str, Any]:
        def safe(value: float | None) -> float | None:
            if value is None or not math.isfinite(value):
                return None
            return value

        return {
            "trade_count": self.trade_count,
            "winning_trades": self.winning_trades,
            "losing_trades": self.losing_trades,
            "net_pnl": self.net_pnl,
            "gross_profit": self.gross_profit,
            "gross_loss": self.gross_loss,
            "profit_factor": safe(self.profit_factor),
            "profit_factor_infinite": self.profit_factor is not None
            and math.isinf(self.profit_factor),
            "win_rate": self.win_rate,
            "payoff_ratio": self.payoff_ratio,
            "expectancy": self.expectancy,
            "expectancy_r": self.expectancy_r,
            "avg_planned_rr": self.avg_planned_rr,
            "sharpe": self.sharpe,
            "sortino": self.sortino,
            "max_drawdown_pct": self.max_drawdown_pct,
            "max_drawdown_abs": self.max_drawdown_abs,
            "max_drawdown_duration_bars": self.max_drawdown_duration_bars,
            "exposure": self.exposure,
            "final_equity": self.final_equity,
            "total_return_pct": self.total_return_pct,
            "periods_per_year": self.periods_per_year,
        }


def summarize(
    trades: Sequence[TradeRecord],
    equity: Sequence[float],
    *,
    initial_equity: float | None = None,
    bars: int | None = None,
    in_market_bars: int | None = None,
    periods_per_year: float = 252.0,
    risk_free: float = 0.0,
) -> PerformanceReport:
    """Compute the full performance report from a trade log and equity series."""
    eq = [float(v) for v in equity]
    returns = equity_returns(eq)
    dd = max_drawdown(eq)
    final_equity = eq[-1] if eq else initial_equity
    if initial_equity is None and eq:
        initial_equity = eq[0]
    total_return_pct: float | None = None
    if initial_equity is not None and initial_equity > 0 and final_equity is not None:
        total_return_pct = (final_equity / initial_equity - 1.0) * 100.0
    return PerformanceReport(
        trade_count=trade_count(trades),
        winning_trades=len(winning_trades(trades)),
        losing_trades=len(losing_trades(trades)),
        net_pnl=net_pnl(trades),
        gross_profit=gross_profit(trades),
        gross_loss=gross_loss(trades),
        profit_factor=profit_factor(trades),
        win_rate=win_rate(trades),
        payoff_ratio=payoff_ratio(trades),
        expectancy=expectancy(trades),
        expectancy_r=expectancy_r(trades),
        avg_planned_rr=avg_planned_rr(trades),
        sharpe=sharpe_ratio(returns, periods_per_year=periods_per_year, risk_free=risk_free),
        sortino=sortino_ratio(returns, periods_per_year=periods_per_year),
        max_drawdown_pct=dd.max_drawdown_pct,
        max_drawdown_abs=dd.max_drawdown_abs,
        max_drawdown_duration_bars=max_drawdown_duration(eq),
        exposure=exposure(in_market_bars, bars) if (bars is not None and in_market_bars is not None) else None,
        final_equity=final_equity,
        total_return_pct=total_return_pct,
        periods_per_year=periods_per_year,
    )


__all__ = [
    "DrawdownStats",
    "PerformanceReport",
    "average_loss",
    "average_win",
    "avg_planned_rr",
    "deflated_sharpe_ratio",
    "equity_returns",
    "expectancy",
    "expectancy_r",
    "exposure",
    "gross_loss",
    "gross_profit",
    "losing_trades",
    "max_drawdown",
    "max_drawdown_duration",
    "net_pnl",
    "payoff_ratio",
    "profit_factor",
    "sharpe_ratio",
    "sortino_ratio",
    "summarize",
    "trade_count",
    "win_rate",
    "winning_trades",
]
