"""Pure risk-engine functions and the mandatory risk gate.

Design rules (see ARCHITECTURE.md Part A:E, B4):
- Everything here is a pure function of its inputs; no I/O.
- The gate returns a RiskDecision. `approved` is True only when no check failed.
- Every limit has an explicit rejection code so tests can prove a breach blocks.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from .models import (
    AccountState,
    Direction,
    OrderRequest,
    RejectionCode,
    RiskDecision,
    RiskLimits,
    RiskRejection,
)


def compute_rr(entry_price: float, stop_loss: float, take_profit: float, direction: Direction) -> float:
    """Reward-to-risk ratio of the first target against the stop distance.

    Raises ValueError when the stop or target sits on the wrong side of entry.
    """
    risk = abs(entry_price - stop_loss)
    if risk <= 0:
        raise ValueError("stop distance must be positive")
    reward = abs(take_profit - entry_price)
    if direction is Direction.LONG:
        if stop_loss >= entry_price:
            raise ValueError("long stop_loss must be below entry_price")
        if take_profit <= entry_price:
            raise ValueError("long take_profit must be above entry_price")
    else:
        if stop_loss <= entry_price:
            raise ValueError("short stop_loss must be above entry_price")
        if take_profit >= entry_price:
            raise ValueError("short take_profit must be below entry_price")
    return reward / risk


def round_down_to_step(quantity: float, lot_step: float) -> float:
    """Round a quantity down to the venue lot step without floating-point over-rounding."""
    if lot_step <= 0:
        raise ValueError("lot_step must be positive")
    steps = math.floor(quantity / lot_step + 1e-9)
    return round(steps * lot_step, 12)


def calculate_position_size(
    equity: float,
    risk_per_trade_pct: float,
    entry_price: float,
    stop_loss: float,
    direction: Direction,
    lot_step: float = 0.00001,
    min_notional: float = 10.0,
) -> tuple[float, float, list[RiskRejection]]:
    """Return (quantity, risk_amount, rejections) for a proposed trade.

    quantity = (equity * risk_pct) / stop_distance, rounded DOWN to lot_step.
    """
    rejections: list[RiskRejection] = []
    if equity <= 0:
        rejections.append(RiskRejection(code=RejectionCode.NON_POSITIVE_EQUITY, message="equity must be positive"))
        return 0.0, 0.0, rejections

    if direction is Direction.LONG and stop_loss >= entry_price:
        rejections.append(RiskRejection(code=RejectionCode.INVALID_STOP, message="long stop must be below entry"))
        return 0.0, 0.0, rejections
    if direction is Direction.SHORT and stop_loss <= entry_price:
        rejections.append(RiskRejection(code=RejectionCode.INVALID_STOP, message="short stop must be above entry"))
        return 0.0, 0.0, rejections

    stop_distance = abs(entry_price - stop_loss)
    if stop_distance <= 0:
        rejections.append(RiskRejection(code=RejectionCode.ZERO_STOP_DISTANCE, message="stop distance is zero"))
        return 0.0, 0.0, rejections

    risk_amount = equity * (risk_per_trade_pct / 100.0)
    raw_quantity = risk_amount / stop_distance
    quantity = round_down_to_step(raw_quantity, lot_step)

    if quantity <= 0:
        rejections.append(RiskRejection(code=RejectionCode.ZERO_QUANTITY, message="size rounds to zero at venue lot step"))
        return 0.0, 0.0, rejections

    notional = quantity * entry_price
    if notional < min_notional:
        rejections.append(
            RiskRejection(
                code=RejectionCode.BELOW_MIN_NOTIONAL,
                message=f"notional {notional:.4f} below min {min_notional:.4f}",
            )
        )
        return quantity, risk_amount, rejections

    return quantity, risk_amount, rejections


def daily_loss_pct(equity: float, day_start_equity: float) -> float:
    """Loss since the session open as a positive percentage (0 if flat or up)."""
    if day_start_equity <= 0:
        return 0.0
    return max(0.0, (day_start_equity - equity) / day_start_equity * 100.0)


def drawdown_pct(equity: float, peak_equity: float) -> float:
    """Drawdown from peak equity as a positive percentage (0 if at/above peak)."""
    if peak_equity <= 0:
        return 0.0
    return max(0.0, (peak_equity - equity) / peak_equity * 100.0)


def cooldown_active(
    consecutive_losses: int,
    last_loss_at: datetime | None,
    now: datetime,
    max_consecutive_losses: int,
    cooldown_minutes: int,
) -> bool:
    """True while the consecutive-loss cooldown blocks new entries."""
    if consecutive_losses < max_consecutive_losses:
        return False
    if cooldown_minutes <= 0 or last_loss_at is None:
        return True
    if last_loss_at.tzinfo is None or now.tzinfo is None:
        # naive datetimes compare fine if both are naive; mixed raises, so normalise
        last_loss_at = last_loss_at.replace(tzinfo=None)
        now = now.replace(tzinfo=None)
    return now < last_loss_at + timedelta(minutes=cooldown_minutes)


class RiskEngine:
    """Mandatory gate between signals/orders and any broker."""

    def __init__(self, limits: RiskLimits | None = None) -> None:
        self.limits = limits or RiskLimits()

    def evaluate(self, request: OrderRequest, state: AccountState) -> RiskDecision:
        limits = self.limits
        rejections: list[RiskRejection] = []

        # 1. Kill switch is checked first and blocks every new entry.
        if state.kill_switch_engaged:
            rejections.append(RiskRejection(code=RejectionCode.KILL_SWITCH, message="kill switch engaged"))

        # 2. Position sizing (also validates stop side and min notional).
        quantity, risk_amount, sizing_rejections = calculate_position_size(
            equity=state.equity,
            risk_per_trade_pct=limits.risk_per_trade_pct,
            entry_price=request.entry_price,
            stop_loss=request.stop_loss,
            direction=request.direction,
            lot_step=limits.lot_step,
            min_notional=limits.min_notional,
        )
        rejections.extend(sizing_rejections)

        # 3. RR filter on the first target.
        rr: float | None = None
        try:
            rr = compute_rr(request.entry_price, request.stop_loss, request.take_profit, request.direction)
        except ValueError as exc:
            rejections.append(RiskRejection(code=RejectionCode.INVALID_TAKE_PROFIT, message=str(exc)))
        else:
            if rr < limits.min_rr:
                rejections.append(
                    RiskRejection(
                        code=RejectionCode.RR_BELOW_MIN,
                        message=f"rr {rr:.2f} below min {limits.min_rr:.2f}",
                    )
                )

        # 4. Daily loss cap.
        day_loss = daily_loss_pct(state.equity, state.day_start_equity)
        if day_loss >= limits.max_daily_loss_pct:
            rejections.append(
                RiskRejection(
                    code=RejectionCode.DAILY_LOSS_LIMIT,
                    message=f"daily loss {day_loss:.2f}% reached limit {limits.max_daily_loss_pct:.2f}%",
                )
            )

        # 5. Total drawdown cap.
        dd = drawdown_pct(state.equity, state.peak_equity)
        if dd >= limits.max_drawdown_pct:
            rejections.append(
                RiskRejection(
                    code=RejectionCode.MAX_DRAWDOWN,
                    message=f"drawdown {dd:.2f}% reached limit {limits.max_drawdown_pct:.2f}%",
                )
            )

        # 6. Max open positions.
        if len(state.open_positions) >= limits.max_open_positions:
            rejections.append(
                RiskRejection(
                    code=RejectionCode.MAX_OPEN_POSITIONS,
                    message=f"open positions {len(state.open_positions)} at limit {limits.max_open_positions}",
                )
            )

        # 7. Max positions per symbol.
        same_symbol = sum(1 for p in state.open_positions if p.symbol == request.symbol)
        if same_symbol >= limits.max_positions_per_symbol:
            rejections.append(
                RiskRejection(
                    code=RejectionCode.MAX_POSITIONS_PER_SYMBOL,
                    message=f"open on {request.symbol} at limit {limits.max_positions_per_symbol}",
                )
            )

        # 8. Max trades per day (anti-overtrading).
        if state.trades_today >= limits.max_trades_per_day:
            rejections.append(
                RiskRejection(
                    code=RejectionCode.MAX_TRADES_PER_DAY,
                    message=f"trades today {state.trades_today} at limit {limits.max_trades_per_day}",
                )
            )

        # 9. Consecutive-loss cooldown.
        if cooldown_active(
            state.consecutive_losses,
            state.last_loss_at,
            state.now,
            limits.max_consecutive_losses,
            limits.cooldown_minutes,
        ):
            rejections.append(
                RiskRejection(
                    code=RejectionCode.CONSECUTIVE_LOSS_COOLDOWN,
                    message=f"{state.consecutive_losses} consecutive losses; cooldown active",
                )
            )

        approved = not rejections
        notional = quantity * request.entry_price if quantity > 0 else 0.0
        actual_risk_pct = (quantity * abs(request.entry_price - request.stop_loss) / state.equity * 100.0) if state.equity > 0 and quantity > 0 else 0.0

        return RiskDecision(
            approved=approved,
            quantity=quantity if approved else 0.0,
            risk_amount=risk_amount if approved else 0.0,
            risk_pct_actual=actual_risk_pct if approved else 0.0,
            notional=notional if approved else 0.0,
            rr=rr,
            rejections=rejections,
        )
