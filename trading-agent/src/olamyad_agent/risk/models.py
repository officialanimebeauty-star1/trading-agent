"""Risk engine data models (pydantic). All limits are hard gates: a breach rejects the order."""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, Field, field_validator


class Direction(str, Enum):
    LONG = "long"
    SHORT = "short"


class RejectionCode(str, Enum):
    KILL_SWITCH = "kill_switch"
    INVALID_STOP = "invalid_stop"
    ZERO_STOP_DISTANCE = "zero_stop_distance"
    INVALID_TAKE_PROFIT = "invalid_take_profit"
    NON_POSITIVE_EQUITY = "non_positive_equity"
    BELOW_MIN_NOTIONAL = "below_min_notional"
    ZERO_QUANTITY = "zero_quantity"
    RR_BELOW_MIN = "rr_below_min"
    DAILY_LOSS_LIMIT = "daily_loss_limit"
    MAX_DRAWDOWN = "max_drawdown"
    MAX_OPEN_POSITIONS = "max_open_positions"
    MAX_POSITIONS_PER_SYMBOL = "max_positions_per_symbol"
    MAX_TRADES_PER_DAY = "max_trades_per_day"
    CONSECUTIVE_LOSS_COOLDOWN = "consecutive_loss_cooldown"


class RiskLimits(BaseModel):
    """Every field is a hard limit checked before an order is allowed."""

    risk_per_trade_pct: float = Field(0.5, gt=0, le=5.0)
    max_daily_loss_pct: float = Field(3.0, gt=0, le=50.0)
    max_drawdown_pct: float = Field(10.0, gt=0, le=100.0)
    max_open_positions: int = Field(3, ge=1)
    max_positions_per_symbol: int = Field(1, ge=1)
    max_trades_per_day: int = Field(5, ge=1)
    min_rr: float = Field(1.5, ge=0)
    max_consecutive_losses: int = Field(3, ge=1)
    cooldown_minutes: int = Field(60, ge=0)
    lot_step: float = Field(0.00001, gt=0)
    min_notional: float = Field(10.0, ge=0)

    @field_validator("lot_step", "min_notional")
    @classmethod
    def _finite(cls, value: float) -> float:
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("must be finite")
        return value


class OrderRequest(BaseModel):
    """A proposed entry that must pass the risk gate before it reaches any broker."""

    symbol: str
    direction: Direction
    entry_price: float = Field(gt=0)
    stop_loss: float = Field(gt=0)
    take_profit: float = Field(gt=0)  # first target (TP1) for the RR filter


class OpenPosition(BaseModel):
    symbol: str
    direction: Direction
    quantity: float = Field(gt=0)


class AccountState(BaseModel):
    """Snapshot of account and trading activity used by the risk gate."""

    equity: float
    day_start_equity: float
    peak_equity: float
    open_positions: list[OpenPosition] = Field(default_factory=list)
    trades_today: int = 0
    consecutive_losses: int = 0
    last_loss_at: datetime | None = None
    kill_switch_engaged: bool = False
    now: datetime


class RiskRejection(BaseModel):
    code: RejectionCode
    message: str


class RiskDecision(BaseModel):
    approved: bool
    quantity: float = 0.0
    risk_amount: float = 0.0
    risk_pct_actual: float = 0.0
    notional: float = 0.0
    rr: float | None = None
    rejections: list[RiskRejection] = Field(default_factory=list)

    def rejection_codes(self) -> list[RejectionCode]:
        return [r.code for r in self.rejections]
