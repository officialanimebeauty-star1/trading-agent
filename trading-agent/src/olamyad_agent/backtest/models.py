"""Backtester configuration and record types (Phase 3)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..data.schemas import Timeframe
from ..risk.models import Direction, RiskLimits
from ..strategies.models import SignalCandidate
from .costs import CostModel


def _check_allocations(allocations: tuple[float, ...]) -> None:
    if len(allocations) != 3:
        raise ValueError("allocations must hold three fractions (TP1, TP2, TP3)")
    for value in allocations:
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            raise ValueError(f"allocation must be finite, got {value!r}")
        if value <= 0:
            raise ValueError("each allocation must be positive; use 0 to disable a target elsewhere")
    if abs(sum(allocations) - 1.0) > 1e-9:
        raise ValueError(f"allocations must sum to 1.0, got {sum(allocations)}")


@dataclass(frozen=True)
class TrailingStop:
    """Trail the remaining stop after TP number ``activate_after_tp`` is filled.

    The stop is moved at each bar close to ``atr_mult * ATR_at_signal`` behind
    the bar's favorable extreme (highest high for longs, lowest low for shorts)
    and only ever moves in the favorable direction. It is checked from the next
    bar onwards.
    """

    activate_after_tp: int = 1
    atr_mult: float = 2.0
    atr_period: int = 14

    def __post_init__(self) -> None:
        if self.activate_after_tp not in (1, 2):
            raise ValueError("activate_after_tp must be 1 or 2 (TP3 closes the position)")
        if self.atr_mult <= 0:
            raise ValueError("atr_mult must be positive")
        if self.atr_period < 1:
            raise ValueError("atr_period must be at least 1")


@dataclass(frozen=True)
class BacktestConfig:
    """Everything that shapes one backtest run besides the candles and strategy."""

    symbol: str = "BTC/USDT"
    timeframe: Timeframe = Timeframe.H1
    initial_equity: float = 10_000.0
    costs: CostModel = field(default_factory=CostModel)
    limits: RiskLimits = field(default_factory=RiskLimits)
    allocations: tuple[float, float, float] = (0.4, 0.3, 0.3)
    breakeven_after_tp1: bool = False
    trailing: TrailingStop | None = None
    close_at_end: bool = True

    def __post_init__(self) -> None:
        if self.initial_equity <= 0:
            raise ValueError("initial_equity must be positive")
        _check_allocations(self.allocations)
        if isinstance(self.timeframe, str):
            object.__setattr__(self, "timeframe", Timeframe.parse(self.timeframe))

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe.value,
            "initial_equity": self.initial_equity,
            "costs": {
                "taker_fee_bps": self.costs.taker_fee_bps,
                "maker_fee_bps": self.costs.maker_fee_bps,
                "spread_bps": self.costs.spread_bps,
                "slippage_bps": self.costs.slippage_bps,
            },
            "limits": self.limits.model_dump(),
            "allocations": list(self.allocations),
            "breakeven_after_tp1": self.breakeven_after_tp1,
            "trailing": None
            if self.trailing is None
            else {
                "activate_after_tp": self.trailing.activate_after_tp,
                "atr_mult": self.trailing.atr_mult,
                "atr_period": self.trailing.atr_period,
            },
            "close_at_end": self.close_at_end,
        }


@dataclass(frozen=True)
class ExitFill:
    """One partial or full exit of a position."""

    index: int
    time: datetime
    reason: str  # tp1 | tp2 | tp3 | stop | breakeven_stop | trailing_stop | end_of_data
    quantity: float
    price: float
    gross_pnl: float
    fee: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "time": self.time.isoformat(),
            "reason": self.reason,
            "quantity": self.quantity,
            "price": self.price,
            "gross_pnl": self.gross_pnl,
            "fee": self.fee,
        }


@dataclass(frozen=True)
class TradeRecord:
    """One closed round-trip trade, net of every modelled cost."""

    symbol: str
    strategy_id: str
    strategy_version: str
    direction: Direction
    entry_index: int
    entry_time: datetime
    entry_price: float
    initial_stop: float
    final_stop: float
    take_profit_1: float
    take_profit_2: float
    take_profit_3: float
    planned_rr: float
    quantity: float
    risk_per_unit: float
    risk_amount: float
    notional: float
    exit_index: int
    exit_time: datetime
    exits: tuple[ExitFill, ...]
    entry_fee: float
    exit_fees: float
    fees: float
    gross_pnl: float
    net_pnl: float
    r_multiple: float
    mae: float
    mfe: float
    mae_r: float
    mfe_r: float
    bars_held: int
    exit_reason: str
    rationale: dict[str, Any] = field(default_factory=dict)

    @property
    def is_win(self) -> bool:
        return self.net_pnl > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "direction": self.direction.value,
            "entry_index": self.entry_index,
            "entry_time": self.entry_time.isoformat(),
            "entry_price": self.entry_price,
            "initial_stop": self.initial_stop,
            "final_stop": self.final_stop,
            "take_profit_1": self.take_profit_1,
            "take_profit_2": self.take_profit_2,
            "take_profit_3": self.take_profit_3,
            "planned_rr": self.planned_rr,
            "quantity": self.quantity,
            "risk_per_unit": self.risk_per_unit,
            "risk_amount": self.risk_amount,
            "notional": self.notional,
            "exit_index": self.exit_index,
            "exit_time": self.exit_time.isoformat(),
            "exits": [e.to_dict() for e in self.exits],
            "entry_fee": self.entry_fee,
            "exit_fees": self.exit_fees,
            "fees": self.fees,
            "gross_pnl": self.gross_pnl,
            "net_pnl": self.net_pnl,
            "r_multiple": self.r_multiple,
            "mae": self.mae,
            "mfe": self.mfe,
            "mae_r": self.mae_r,
            "mfe_r": self.mfe_r,
            "bars_held": self.bars_held,
            "exit_reason": self.exit_reason,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class EntryRejection:
    """A candidate that never became a trade."""

    index: int
    time: datetime
    reason: str  # risk | missed_entry_zone
    candidate: SignalCandidate
    codes: tuple[str, ...] = ()
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "time": self.time.isoformat(),
            "reason": self.reason,
            "codes": list(self.codes),
            "message": self.message,
            "candidate": self.candidate.to_dict(),
        }


@dataclass(frozen=True)
class FilterBlockRecord:
    """A setup the hard filters rejected at decision time."""

    index: int
    decision_time: datetime
    strategy_id: str
    strategy_version: str
    reasons: tuple[str, ...]
    details: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "decision_time": self.decision_time.isoformat(),
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "reasons": list(self.reasons),
            "details": list(self.details),
        }


@dataclass(frozen=True)
class EquityPoint:
    """Mark-to-market equity at one bar close."""

    ts: datetime
    index: int
    equity: float
    balance: float
    unrealized: float
    in_position: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts.isoformat(),
            "index": self.index,
            "equity": self.equity,
            "balance": self.balance,
            "unrealized": self.unrealized,
            "in_position": self.in_position,
        }


@dataclass
class BacktestResult:
    """Complete output of one backtest run."""

    symbol: str
    timeframe: Timeframe
    strategy_id: str
    strategy_version: str
    params: dict[str, Any]
    config: BacktestConfig
    start_index: int
    end_index: int
    trades: list[TradeRecord]
    candidates: list[SignalCandidate]
    rejections: list[EntryRejection]
    filter_blocks: list[FilterBlockRecord]
    equity_curve: list[EquityPoint]
    bars_in_market: int
    initial_equity: float
    final_equity: float
    open_trade: dict[str, Any] | None = None

    @property
    def bars(self) -> int:
        return self.end_index - self.start_index

    @property
    def total_fees(self) -> float:
        return sum(t.fees for t in self.trades)

    def performance(self, periods_per_year: float = 252, risk_free: float = 0.0) -> Any:
        """PerformanceReport over the trade log and equity curve (metrics module)."""
        from .metrics import summarize

        return summarize(
            self.trades,
            [p.equity for p in self.equity_curve],
            initial_equity=self.initial_equity,
            bars=self.bars,
            in_market_bars=self.bars_in_market,
            periods_per_year=periods_per_year,
            risk_free=risk_free,
        )

    def summary(self) -> dict[str, Any]:
        perf = self.performance()
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "symbol": self.symbol,
            "timeframe": self.timeframe.value,
            "bars": self.bars,
            "candidates": len(self.candidates),
            "trades": len(self.trades),
            "rejections": len(self.rejections),
            "filter_blocks": len(self.filter_blocks),
            "initial_equity": self.initial_equity,
            "final_equity": self.final_equity,
            "performance": perf.to_dict(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "timeframe": self.timeframe.value,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "params": self.params,
            "config": self.config.to_dict(),
            "start_index": self.start_index,
            "end_index": self.end_index,
            "trades": [t.to_dict() for t in self.trades],
            "candidates": [c.to_dict() for c in self.candidates],
            "rejections": [r.to_dict() for r in self.rejections],
            "filter_blocks": [b.to_dict() for b in self.filter_blocks],
            "equity_curve": [p.to_dict() for p in self.equity_curve],
            "bars_in_market": self.bars_in_market,
            "initial_equity": self.initial_equity,
            "final_equity": self.final_equity,
            "open_trade": self.open_trade,
        }


__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "EntryRejection",
    "EquityPoint",
    "ExitFill",
    "FilterBlockRecord",
    "TradeRecord",
    "TrailingStop",
]
