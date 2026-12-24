"""Shared helpers for Phase 6 evaluation and Phase 7 teacher tests."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from olamyad_agent.backtest.models import TradeRecord
from olamyad_agent.data.schemas import Candle
from olamyad_agent.db.models import AuditLog, EquitySnapshot, Position, PositionStatus
from olamyad_agent.risk.models import Direction
from tests.backtest_helpers import T0
from tests.signal_helpers import persist_signal


def make_trade(
    *,
    strategy_id: str = "trend_pullback",
    regime: str | None = "trending_up",
    net_pnl: float = 100.0,
    r_multiple: float | None = None,
    planned_rr: float = 2.0,
    exit_time: datetime | None = None,
    entry_index: int = 0,
    symbol: str = "BTC/USDT",
    direction: Direction = Direction.LONG,
) -> TradeRecord:
    r = net_pnl / 100.0 if r_multiple is None else r_multiple
    exit_time = exit_time or (T0 + timedelta(hours=1))
    rationale = {"regime": regime} if regime is not None else {}
    return TradeRecord(
        symbol=symbol,
        strategy_id=strategy_id,
        strategy_version="1",
        direction=direction,
        entry_index=entry_index,
        entry_time=exit_time - timedelta(hours=1),
        entry_price=100.0,
        initial_stop=98.0,
        final_stop=98.0,
        take_profit_1=104.0,
        take_profit_2=108.0,
        take_profit_3=112.0,
        planned_rr=planned_rr,
        quantity=50.0,
        risk_per_unit=2.0,
        risk_amount=100.0,
        notional=5000.0,
        exit_index=entry_index + 1,
        exit_time=exit_time,
        exits=(),
        entry_fee=0.0,
        exit_fees=0.0,
        fees=0.0,
        gross_pnl=net_pnl,
        net_pnl=net_pnl,
        r_multiple=r,
        mae=0.0,
        mfe=0.0,
        mae_r=0.0,
        mfe_r=0.0,
        bars_held=1,
        exit_reason="tp1",
        rationale=rationale,
    )


def add_closed_position(
    session: Session,
    *,
    strategy_name: str = "trend_pullback",
    symbol: str = "BTC/USDT",
    timeframe: str = "1h",
    direction: str = "long",
    entry_price: float = 100.0,
    stop_loss: float = 98.0,
    tp1: float = 104.0,
    tp2: float = 108.0,
    tp3: float = 112.0,
    quantity: float = 10.0,
    exit_price: float = 104.0,
    realized_pnl: float = 40.0,
    opened_at: datetime | None = None,
    closed_at: datetime | None = None,
    regime: str = "trending_up",
    rr: float = 2.0,
    status: str = PositionStatus.CLOSED.value,
    exit_reason: str | None = None,
) -> Position:
    opened = opened_at or T0
    closed = closed_at or (opened + timedelta(hours=1))
    signal = persist_signal(
        session,
        direction=direction,
        symbol=symbol,
        timeframe=timeframe,
        entry_price=entry_price,
        entry_zone_low=entry_price - 1.0,
        entry_zone_high=entry_price + 1.0,
        stop_loss=stop_loss,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        status="executed",
        strategy_name=strategy_name,
        created_at=opened,
        rationale={
            "strategy_id": strategy_name,
            "direction": direction,
            "timeframe": timeframe,
            "regime": regime,
            "setup_bucket": f"{strategy_name}|{direction}|{timeframe}|{regime}",
            "conditions": {"scripted": True},
        },
    )
    signal.rr = rr
    pos = Position(
        venue="paper",
        symbol=symbol,
        direction=direction,
        quantity=quantity,
        entry_price=entry_price,
        stop_loss=stop_loss,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        status=status,
        signal_id=signal.id,
        opened_at=opened,
        closed_at=closed if status == PositionStatus.CLOSED.value else None,
        exit_price=exit_price if status == PositionStatus.CLOSED.value else None,
        realized_pnl=realized_pnl if status == PositionStatus.CLOSED.value else None,
    )
    session.add(pos)
    session.flush()
    if exit_reason is not None and pos.id is not None:
        session.add(
            AuditLog(
                ts=closed,
                category="order_event",
                actor="position_manager",
                action="position_closed",
                entity_type="position",
                entity_id=str(pos.id),
                payload={"reason": exit_reason},
                reason=exit_reason,
            )
        )
        session.flush()
    return pos


def add_equity(
    session: Session,
    *,
    ts: datetime,
    equity: float,
    balance: float | None = None,
    source: str = "paper",
) -> EquitySnapshot:
    snap = EquitySnapshot(
        ts=ts,
        equity=float(equity),
        balance=float(equity if balance is None else balance),
        unrealized_pnl=0.0,
        realized_pnl_day=0.0,
        source=source,
    )
    session.add(snap)
    session.flush()
    return snap


def rising_candles(count: int = 320, *, start: datetime | None = None) -> list[Candle]:
    """Monotonic uptrend candles: each bar rises 1 point, range 2 points."""
    base = start or T0
    candles: list[Candle] = []
    for i in range(count):
        open_ = 100.0 + i
        close = open_ + 0.8
        candles.append(
            Candle(
                ts=base + timedelta(hours=i),
                open=open_,
                high=close + 0.4,
                low=open_ - 0.4,
                close=close,
                volume=100.0,
            )
        )
    return candles
