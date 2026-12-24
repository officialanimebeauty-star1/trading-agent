"""Event-driven backtester (Phase 3).

One bar at a time, the same path a live signal would take:

    strategy.evaluate(closed bars up to i)   ->  SignalCandidate  (hard filters inside)
    next bar open: zone check -> risk gate (RiskEngine) -> market entry fill
    every bar while open: stop first, then TP1/TP2/TP3 partials -> fills with costs

Rules that keep it honest:

- **No lookahead.** A decision made at bar ``i`` only reads bars ``0..i`` (the
  strategy view is causal) and can only fill at bar ``i+1``'s open or later.
- **Conservative intrabar ordering.** If a bar's range contains both the stop
  and a target, the stop is assumed to hit first: the whole remaining position
  exits at the stop and no target counts for that bar.
- **Costs.** Entry and stop/end-of-data exits are market fills (half spread +
  adverse slippage + taker fee); take-profit exits are limit fills (maker fee,
  no slippage), see ``backtest/costs.py``.
- **Partial closes.** TP1/TP2/TP3 close ``allocations[k] * initial quantity``
  (the last one closes whatever remains). The stop then sits on whatever is
  left; optional breakeven-after-TP1 and trailing stop move it only in the
  favorable direction and are checked from the next bar.
- **Sizing and gates.** Every entry goes through the existing ``RiskEngine``
  with the account state the backtester tracks (equity, day-start equity, peak
  equity, trades today, consecutive losses, cooldown). Rejected entries are
  logged with their rejection codes.
- **One position at a time** per run (matching the default
  ``max_positions_per_symbol = 1``); a new decision is only evaluated while
  flat at a bar close.
- Exits are timestamped at the close of the bar in which they happened;
  entry time is the open time of the entry bar (equal to the decision time of
  a continuous series).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Sequence

from ..data.schemas import Candle
from ..risk.engine import RiskEngine
from ..risk.models import AccountState, Direction, OrderRequest
from ..strategies.base import Strategy
from ..strategies.context import MarketSeries
from ..strategies.models import FilterContext, SignalCandidate
from .models import (
    BacktestConfig,
    BacktestResult,
    EntryRejection,
    EquityPoint,
    ExitFill,
    FilterBlockRecord,
    TradeRecord,
)


@dataclass
class _OpenTrade:
    candidate: SignalCandidate
    entry_index: int
    entry_time: datetime
    entry_price: float
    quantity: float
    remaining: float
    initial_stop: float
    stop: float
    stop_label: str
    entry_fee: float
    risk_per_unit: float
    atr_at_entry: float | None
    exits: list[ExitFill] = field(default_factory=list)
    realized_gross: float = 0.0
    exit_fees: float = 0.0
    mae: float = 0.0
    mfe: float = 0.0
    tp_filled: int = 0
    trailing_active: bool = False


_EPS = 1e-12


class Backtester:
    """Runs one strategy over one candle series."""

    def __init__(
        self,
        strategy: Strategy,
        config: BacktestConfig | None = None,
        filters: FilterContext | None = None,
    ) -> None:
        self.strategy = strategy
        self.config = config or BacktestConfig()
        self.filters = filters or FilterContext()

    # -- helpers ------------------------------------------------------------
    def _close_remaining(
        self,
        trade: _OpenTrade,
        *,
        mid_price: float,
        index: int,
        exit_time: datetime,
        reason: str,
        balance: float,
    ) -> float:
        """Close the remaining quantity at a computed mid price; returns new balance."""
        costs = self.config.costs
        price = costs.market_exit_fill(mid_price, trade.candidate.direction)
        qty = trade.remaining
        sign = 1.0 if trade.candidate.direction is Direction.LONG else -1.0
        gross = (price - trade.entry_price) * qty * sign
        fee = costs.fee(qty, price, maker=False)
        trade.remaining = 0.0
        trade.realized_gross += gross
        trade.exit_fees += fee
        trade.exits.append(
            ExitFill(
                index=index,
                time=exit_time,
                reason=reason,
                quantity=qty,
                price=price,
                gross_pnl=gross,
                fee=fee,
            )
        )
        return balance + gross - fee

    def _close_partial(
        self,
        trade: _OpenTrade,
        *,
        quantity: float,
        fill_price: float,
        index: int,
        exit_time: datetime,
        reason: str,
        fee: float,
        balance: float,
    ) -> float:
        sign = 1.0 if trade.candidate.direction is Direction.LONG else -1.0
        gross = (fill_price - trade.entry_price) * quantity * sign
        trade.remaining -= quantity
        if trade.remaining < _EPS * max(1.0, trade.quantity):
            trade.remaining = 0.0
        trade.realized_gross += gross
        trade.exit_fees += fee
        trade.exits.append(
            ExitFill(
                index=index,
                time=exit_time,
                reason=reason,
                quantity=quantity,
                price=fill_price,
                gross_pnl=gross,
                fee=fee,
            )
        )
        return balance + gross - fee

    def _trade_record(self, trade: _OpenTrade, exit_index: int, exit_time: datetime, reason: str) -> TradeRecord:
        cand = trade.candidate
        net = trade.realized_gross - trade.entry_fee - trade.exit_fees
        risk_amount = trade.quantity * trade.risk_per_unit
        r_multiple = net / risk_amount if risk_amount > 0 else 0.0
        return TradeRecord(
            symbol=cand.symbol,
            strategy_id=cand.strategy_id,
            strategy_version=cand.strategy_version,
            direction=cand.direction,
            entry_index=trade.entry_index,
            entry_time=trade.entry_time,
            entry_price=trade.entry_price,
            initial_stop=trade.initial_stop,
            final_stop=trade.stop,
            take_profit_1=cand.take_profit_1,
            take_profit_2=cand.take_profit_2,
            take_profit_3=cand.take_profit_3,
            planned_rr=cand.rr,
            quantity=trade.quantity,
            risk_per_unit=trade.risk_per_unit,
            risk_amount=risk_amount,
            notional=trade.quantity * trade.entry_price,
            exit_index=exit_index,
            exit_time=exit_time,
            exits=tuple(trade.exits),
            entry_fee=trade.entry_fee,
            exit_fees=trade.exit_fees,
            fees=trade.entry_fee + trade.exit_fees,
            gross_pnl=trade.realized_gross,
            net_pnl=net,
            r_multiple=r_multiple,
            mae=trade.mae,
            mfe=trade.mfe,
            mae_r=trade.mae / trade.risk_per_unit if trade.risk_per_unit > 0 else 0.0,
            mfe_r=trade.mfe / trade.risk_per_unit if trade.risk_per_unit > 0 else 0.0,
            bars_held=exit_index - trade.entry_index + 1,
            exit_reason=reason,
            rationale=cand.rationale,
        )

    # -- main loop ----------------------------------------------------------
    def run(
        self,
        candles: Sequence[Candle],
        *,
        start_index: int = 0,
        end_index: int | None = None,
    ) -> BacktestResult:
        cfg = self.config
        costs = cfg.costs
        strategy = self.strategy
        params_dict = strategy.params.to_dict() if hasattr(strategy.params, "to_dict") else {}
        n = len(candles)
        end = n if end_index is None else min(end_index, n)
        if n == 0:
            raise ValueError("run requires at least one candle")
        if start_index < 0 or start_index >= end:
            raise ValueError(f"start_index {start_index} out of range for end {end}")

        series = MarketSeries(candles, cfg.symbol, cfg.timeframe)
        engine = RiskEngine(cfg.limits)
        tf_seconds = cfg.timeframe.seconds

        balance = cfg.initial_equity
        last_equity = balance
        peak_equity = balance
        day_key = None
        day_start_equity = balance
        trades_today = 0
        consecutive_losses = 0
        last_loss_at: datetime | None = None

        trades: list[TradeRecord] = []
        candidates: list[SignalCandidate] = []
        rejections: list[EntryRejection] = []
        filter_blocks: list[FilterBlockRecord] = []
        equity_curve: list[EquityPoint] = []
        bars_in_market = 0

        open_trade: _OpenTrade | None = None
        pending: SignalCandidate | None = None

        for i in range(start_index, end):
            bar = candles[i]
            bar_close_time = bar.ts + timedelta(seconds=tf_seconds)

            day = bar.ts.date()
            if day != day_key:
                day_key = day
                day_start_equity = last_equity
                trades_today = 0

            # 1. Fill a pending signal at this bar's open (zone check + risk gate).
            if pending is not None and open_trade is None:
                cand = pending
                pending = None
                if cand.entry_low <= bar.open <= cand.entry_high:
                    direction = cand.direction
                    fill_price = costs.entry_fill(bar.open, direction)
                    state = AccountState(
                        equity=balance,
                        day_start_equity=day_start_equity,
                        peak_equity=max(peak_equity, balance),
                        open_positions=[],
                        trades_today=trades_today,
                        consecutive_losses=consecutive_losses,
                        last_loss_at=last_loss_at,
                        kill_switch_engaged=False,
                        now=bar.ts,
                    )
                    request = OrderRequest(
                        symbol=cand.symbol,
                        direction=direction,
                        entry_price=fill_price,
                        stop_loss=cand.stop_loss,
                        take_profit=cand.take_profit_1,
                    )
                    decision = engine.evaluate(request, state)
                    if not decision.approved:
                        rejections.append(
                            EntryRejection(
                                index=i,
                                time=bar.ts,
                                reason="risk",
                                candidate=cand,
                                codes=tuple(code.value for code in decision.rejection_codes()),
                                message="; ".join(r.message for r in decision.rejections),
                            )
                        )
                    else:
                        qty = decision.quantity
                        entry_fee = costs.fee(qty, fill_price, maker=False)
                        balance -= entry_fee
                        trades_today += 1
                        atr_series = series.atr(cfg.trailing.atr_period) if cfg.trailing else None
                        atr_at_entry = atr_series[i] if atr_series is not None else None
                        open_trade = _OpenTrade(
                            candidate=cand,
                            entry_index=i,
                            entry_time=bar.ts,
                            entry_price=fill_price,
                            quantity=qty,
                            remaining=qty,
                            initial_stop=cand.stop_loss,
                            stop=cand.stop_loss,
                            stop_label="stop",
                            entry_fee=entry_fee,
                            risk_per_unit=abs(fill_price - cand.stop_loss),
                            atr_at_entry=atr_at_entry,
                        )
                else:
                    rejections.append(
                        EntryRejection(
                            index=i,
                            time=bar.ts,
                            reason="missed_entry_zone",
                            candidate=cand,
                            message=(
                                f"next open {bar.open} outside entry zone "
                                f"[{cand.entry_low}, {cand.entry_high}]"
                            ),
                        )
                    )
            else:
                pending = None

            # 2. Manage an open position during this bar (stop first, then targets).
            if open_trade is not None:
                bars_in_market += 1
                trade = open_trade
                direction = trade.candidate.direction
                is_long = direction is Direction.LONG

                # excursions (adverse / favorable, positive magnitudes in price)
                if is_long:
                    trade.mae = max(trade.mae, trade.entry_price - bar.low)
                    trade.mfe = max(trade.mfe, bar.high - trade.entry_price)
                else:
                    trade.mae = max(trade.mae, bar.high - trade.entry_price)
                    trade.mfe = max(trade.mfe, trade.entry_price - bar.low)

                stopped = (bar.low <= trade.stop) if is_long else (bar.high >= trade.stop)
                if stopped:
                    trigger_mid = costs.stop_trigger_mid(trade.stop, bar.open, direction)
                    balance = self._close_remaining(
                        trade,
                        mid_price=trigger_mid,
                        index=i,
                        exit_time=bar_close_time,
                        reason=trade.stop_label,
                        balance=balance,
                    )
                else:
                    for k in range(trade.tp_filled, 3):
                        level = (
                            trade.candidate.take_profit_1
                            if k == 0
                            else trade.candidate.take_profit_2
                            if k == 1
                            else trade.candidate.take_profit_3
                        )
                        reached = (bar.high >= level) if is_long else (bar.low <= level)
                        if not reached:
                            break
                        fill = costs.limit_tp_fill(level, bar.open, direction)
                        if k < 2:
                            qty = trade.quantity * cfg.allocations[k]
                        else:
                            qty = trade.remaining
                        fee = costs.fee(qty, fill, maker=True)
                        balance = self._close_partial(
                            trade,
                            quantity=qty,
                            fill_price=fill,
                            index=i,
                            exit_time=bar_close_time,
                            reason=f"tp{k + 1}",
                            fee=fee,
                            balance=balance,
                        )
                        trade.tp_filled = k + 1
                        if k == 0 and cfg.breakeven_after_tp1 and trade.remaining > 0:
                            if is_long and trade.entry_price > trade.stop:
                                trade.stop = trade.entry_price
                                trade.stop_label = "breakeven_stop"
                            elif (not is_long) and trade.entry_price < trade.stop:
                                trade.stop = trade.entry_price
                                trade.stop_label = "breakeven_stop"
                        if cfg.trailing is not None and trade.tp_filled >= cfg.trailing.activate_after_tp:
                            trade.trailing_active = True
                        if trade.remaining <= 0:
                            break

                    if trade.remaining > 0 and trade.trailing_active and cfg.trailing is not None:
                        if trade.atr_at_entry is not None:
                            dist = cfg.trailing.atr_mult * trade.atr_at_entry
                            if is_long:
                                new_stop = bar.high - dist
                                if new_stop > trade.stop:
                                    trade.stop = new_stop
                                    trade.stop_label = "trailing_stop"
                            else:
                                new_stop = bar.low + dist
                                if new_stop < trade.stop:
                                    trade.stop = new_stop
                                    trade.stop_label = "trailing_stop"

                if trade.remaining <= 0:
                    if trade.tp_filled == 3:
                        reason = "tp3"
                    elif stopped:
                        reason = trade.stop_label
                    else:
                        reason = trade.exits[-1].reason if trade.exits else "closed"
                    record = self._trade_record(trade, i, bar_close_time, reason)
                    trades.append(record)
                    if record.net_pnl < 0:
                        consecutive_losses += 1
                        last_loss_at = bar_close_time
                    else:
                        consecutive_losses = 0
                    open_trade = None

            # 3. Last bar: optionally close what is still open at the close price.
            if i == end - 1 and open_trade is not None and cfg.close_at_end:
                trade = open_trade
                mid = bar.close
                price = costs.market_exit_fill(mid, trade.candidate.direction)
                qty = trade.remaining
                sign = 1.0 if trade.candidate.direction is Direction.LONG else -1.0
                gross = (price - trade.entry_price) * qty * sign
                fee = costs.fee(qty, price, maker=False)
                trade.remaining = 0.0
                trade.realized_gross += gross
                trade.exit_fees += fee
                trade.exits.append(
                    ExitFill(
                        index=i,
                        time=bar_close_time,
                        reason="end_of_data",
                        quantity=qty,
                        price=price,
                        gross_pnl=gross,
                        fee=fee,
                    )
                )
                balance += gross - fee
                record = self._trade_record(trade, i, bar_close_time, "end_of_data")
                trades.append(record)
                if record.net_pnl < 0:
                    consecutive_losses += 1
                    last_loss_at = bar_close_time
                else:
                    consecutive_losses = 0
                open_trade = None

            # 4. Mark to market at the bar close.
            if open_trade is not None:
                sign = 1.0 if open_trade.candidate.direction is Direction.LONG else -1.0
                unrealized = open_trade.remaining * (bar.close - open_trade.entry_price) * sign
            else:
                unrealized = 0.0
            equity = balance + unrealized
            peak_equity = max(peak_equity, equity)
            last_equity = equity
            equity_curve.append(
                EquityPoint(
                    ts=bar_close_time,
                    index=i,
                    equity=equity,
                    balance=balance,
                    unrealized=unrealized,
                    in_position=open_trade is not None,
                )
            )

            # 5. Decision at this bar close when flat (fills next bar open).
            if open_trade is None and i < end - 1:
                decision = strategy.evaluate(candles, series.snapshot(i), self.filters)
                if decision.candidate is not None:
                    candidates.append(decision.candidate)
                    pending = decision.candidate
                elif decision.blocked_by_filter:
                    fr = decision.filter_result
                    filter_blocks.append(
                        FilterBlockRecord(
                            index=i,
                            decision_time=decision.decision_time,
                            strategy_id=decision.strategy_id,
                            strategy_version=decision.strategy_version,
                            reasons=tuple(f"filter:{r.value}" for r in fr.reasons) if fr else (),
                            details=tuple(fr.details) if fr else (),
                        )
                    )

        open_snapshot: dict[str, Any] | None = None
        if open_trade is not None:
            open_snapshot = {
                "entry_index": open_trade.entry_index,
                "entry_time": open_trade.entry_time.isoformat(),
                "entry_price": open_trade.entry_price,
                "quantity": open_trade.quantity,
                "remaining": open_trade.remaining,
                "stop": open_trade.stop,
                "tp_filled": open_trade.tp_filled,
                "unrealized": equity_curve[-1].unrealized if equity_curve else 0.0,
            }

        return BacktestResult(
            symbol=cfg.symbol,
            timeframe=cfg.timeframe,
            strategy_id=strategy.strategy_id,
            strategy_version=strategy.version,
            params=params_dict,
            config=cfg,
            start_index=start_index,
            end_index=end,
            trades=trades,
            candidates=candidates,
            rejections=rejections,
            filter_blocks=filter_blocks,
            equity_curve=equity_curve,
            bars_in_market=bars_in_market,
            initial_equity=cfg.initial_equity,
            final_equity=equity_curve[-1].equity if equity_curve else cfg.initial_equity,
            open_trade=open_snapshot,
        )


def run_backtest(
    candles: Sequence[Candle],
    strategy: Strategy,
    config: BacktestConfig | None = None,
    *,
    start_index: int = 0,
    end_index: int | None = None,
    filters: FilterContext | None = None,
) -> BacktestResult:
    """Convenience wrapper: run one strategy over one candle series."""
    return Backtester(strategy, config, filters).run(
        candles, start_index=start_index, end_index=end_index
    )


__all__ = ["Backtester", "run_backtest"]
