"""Shared helpers for Phase 4 signal-engine and order-intent tests."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from olamyad_agent.db.models import Signal, Strategy
from olamyad_agent.risk.models import AccountState, Direction
from olamyad_agent.strategies.models import StrategyDecision
from tests.backtest_helpers import (
    EntrySpec,
    ScriptedStrategy,
    T0,
    make_candles,
    make_snapshot,
    make_structure,
)


class AltScriptedStrategy(ScriptedStrategy):
    strategy_id = "scripted_alt"


def make_scripted_decision(
    *,
    index: int = 0,
    direction: Direction = Direction.LONG,
    reference: float = 100.0,
    stop_loss: float = 98.0,
    entry_low: float = 99.0,
    entry_high: float = 101.0,
    symbol: str = "BTC/USDT",
    timeframe: str = "1h",
    strategy_cls: type[ScriptedStrategy] = ScriptedStrategy,
) -> StrategyDecision:
    seconds = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}[timeframe]
    spec = EntrySpec(
        index=index,
        direction=direction,
        reference_price=reference,
        stop_loss=stop_loss,
        entry_low=entry_low,
        entry_high=entry_high,
    )
    strategy = strategy_cls([spec])
    candles = make_candles(
        [(reference, reference + 1.0, reference - 1.0, reference)] * (index + 1)
    )
    decision_time = T0 + timedelta(seconds=seconds * (index + 1))
    snapshot = make_snapshot(
        index,
        decision_time,
        {},
        make_structure(index),
        symbol=symbol,
        timeframe=timeframe,
    )
    return strategy.evaluate(candles, snapshot)


def get_or_make_strategy(
    session: Session,
    *,
    name: str = "trend_pullback",
    version: int = 1000000,
    symbol: str = "BTC/USDT",
    timeframe: str = "1h",
) -> Strategy:
    row = session.scalars(
        select(Strategy).where(Strategy.name == name, Strategy.version == version)
    ).first()
    if row is not None:
        return row
    row = Strategy(
        name=name,
        version=version,
        description="test strategy",
        timeframe=timeframe,
        symbols=[symbol],
        params={},
        is_active=True,
    )
    session.add(row)
    session.flush()
    return row


def persist_signal(
    session: Session,
    *,
    direction: str = "long",
    symbol: str = "BTC/USDT",
    timeframe: str = "1h",
    entry_price: float | None = 100.0,
    entry_zone_low: float | None = 99.0,
    entry_zone_high: float | None = 101.0,
    stop_loss: float = 98.0,
    tp1: float | None = 105.0,
    tp2: float | None = 110.0,
    tp3: float | None = 115.0,
    invalidation: float | None = None,
    status: str = "triggered",
    expires_at=None,
    strategy_name: str = "trend_pullback",
    strategy_version: int = 1000000,
    rationale: dict[str, Any] | None = None,
    created_at=None,
) -> Signal:
    strategy = get_or_make_strategy(
        session, name=strategy_name, version=strategy_version, symbol=symbol, timeframe=timeframe
    )
    when = created_at or T0
    sig = Signal(
        strategy_id=int(strategy.id),
        strategy_version=int(strategy.version),
        symbol=symbol,
        timeframe=timeframe,
        direction=direction,
        status=status,
        entry_zone_low=entry_zone_low,
        entry_zone_high=entry_zone_high,
        entry_price=entry_price,
        stop_loss=stop_loss,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        rr=2.5,
        confidence=None,
        confidence_sample_size=0,
        rationale=rationale
        if rationale is not None
        else {
            "strategy_id": strategy_name,
            "setup_bucket": f"{strategy_name}|{direction}|{timeframe}|trending_up",
            "conditions": {"scripted": True},
        },
        invalidation=invalidation if invalidation is not None else stop_loss,
        expires_at=expires_at or (when + timedelta(hours=1)),
        created_at=when,
        updated_at=when,
    )
    session.add(sig)
    session.flush()
    return sig


def make_account_state(**overrides: Any) -> AccountState:
    base: dict[str, Any] = dict(
        equity=10000.0,
        day_start_equity=10000.0,
        peak_equity=10000.0,
        open_positions=[],
        trades_today=0,
        consecutive_losses=0,
        last_loss_at=None,
        kill_switch_engaged=False,
        now=T0 + timedelta(hours=2),
    )
    base.update(overrides)
    return AccountState(**base)
