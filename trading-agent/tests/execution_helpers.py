"""Shared helpers for Phase 5a execution/OMS tests."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from olamyad_agent.data.schemas import Candle
from olamyad_agent.execution.broker import PaperBroker
from olamyad_agent.execution.oms import OMS
from olamyad_agent.notifications import FakeNotifier
from olamyad_agent.signals.order_intent import create_order_intent
from tests.backtest_helpers import T0
from tests.signal_helpers import make_account_state, persist_signal
from tests.support import make_session, make_sqlite_engine

SYMBOL = "BTC/USDT"


def make_oms(**kwargs):
    engine = make_sqlite_engine()
    session = make_session(engine)
    broker = PaperBroker([SYMBOL], initial_balance=kwargs.pop("initial_balance", 10_000.0))
    notifier = FakeNotifier()
    oms = OMS(session, broker, notifier=notifier, **kwargs)
    return engine, session, broker, notifier, oms


def make_approved_intent(
    session: Session,
    *,
    symbol: str = SYMBOL,
    direction: str = "long",
    entry_price: float = 100.0,
    stop_loss: float = 98.0,
    tp1: float | None = 105.0,
    tp2: float | None = 110.0,
    tp3: float | None = 115.0,
    equity: float = 10_000.0,
    now: datetime | None = None,
    expires_at: datetime | None = None,
    invalidation: float | None = None,
    strategy_name: str = "trend_pullback",
):
    when = now or (T0 + timedelta(hours=2))
    kwargs = {"invalidation": invalidation} if invalidation is not None else {}
    if expires_at is None:
        expires_at = T0 + timedelta(days=3)
    sig = persist_signal(
        session,
        symbol=symbol,
        direction=direction,
        entry_price=entry_price,
        entry_zone_low=entry_price - 1.0,
        entry_zone_high=entry_price + 1.0,
        stop_loss=stop_loss,
        tp1=tp1,
        tp2=tp2,
        tp3=tp3,
        status="triggered",
        expires_at=expires_at,
        strategy_name=strategy_name,
        created_at=when,
        **kwargs,
    )
    state = make_account_state(
        equity=equity,
        day_start_equity=equity,
        peak_equity=equity,
        now=when,
    )
    decision = create_order_intent(session, sig, state, now=when)
    assert decision.approved, decision.rejection_codes
    return sig, decision


def candle(
    *,
    open_: float = 100.0,
    high: float = 101.0,
    low: float = 99.0,
    close: float = 100.0,
    ts: datetime | None = None,
) -> Candle:
    return Candle(
        ts=ts or (T0 + timedelta(hours=2)),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=100.0,
    )
