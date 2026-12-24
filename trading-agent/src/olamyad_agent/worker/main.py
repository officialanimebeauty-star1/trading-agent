"""Worker shell (Phase 5b): thin loop around the bar-close pipeline.

All trading logic lives in :mod:`olamyad_agent.worker.pipeline`; this module
only wires a market-data provider, strategies, the paper broker and the OMS,
then polls at bar close and commits each cycle. Tests exercise the pipeline
directly with fixtures and never start this loop.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Sequence

from ..config import Settings, get_settings
from ..db.session import init_engine, make_session_factory
from ..execution.broker import PaperBroker
from ..execution.oms import OMS
from ..logging_config import setup_logging
from ..notifications.base import Notifier
from ..notifications.telegram import TelegramNotifier
from ..strategies import get_strategy
from ..strategies.base import Strategy
from .pipeline import run_bar_cycle

DEFAULT_SYMBOL = "BTC/USDT"
DEFAULT_TIMEFRAME = "1m"
DEFAULT_STRATEGY_IDS = ("trend_pullback", "range_fade", "breakout_volume")


def default_strategies(
    strategy_ids: Sequence[str] | None = None, *, session=None
) -> list[Strategy]:
    """Default strategies; with a session, approved review-queue params are applied.

    Live parameters come from the latest approved review item (if any); without
    an approved item this is identical to the code defaults.
    """
    ids = list(strategy_ids or DEFAULT_STRATEGY_IDS)
    if session is not None:
        from ..evaluation.review_queue import get_live_strategy

        return [get_live_strategy(session, strategy_id) for strategy_id in ids]
    return [get_strategy(strategy_id) for strategy_id in ids]


def default_notifier(env: dict[str, str] | None = None) -> Notifier | None:
    """Telegram notifier when both token and chat id are configured, else None."""
    notifier = TelegramNotifier.from_env(env)
    if notifier.token and notifier.chat_id:
        return notifier
    return None


def build_worker(
    settings: Settings | None = None,
    *,
    symbol: str = DEFAULT_SYMBOL,
    timeframe: str = DEFAULT_TIMEFRAME,
    strategies: Sequence[Strategy] | None = None,
    provider: object | None = None,
    broker: PaperBroker | None = None,
    notifier: Notifier | None = None,
    session=None,
):
    """Wire settings, session, provider, broker and OMS for the worker loop."""
    settings = settings or get_settings()
    if session is None:
        engine = init_engine(settings)
        session = make_session_factory(engine)()
    if provider is None:
        from ..data.ccxt_provider import CcxtProvider

        provider = CcxtProvider(exchange_id="binance")
    if broker is None:
        broker = PaperBroker([symbol], initial_balance=10_000.0)
    if strategies is None:
        strategies = default_strategies(session=session)
    if notifier is None:
        notifier = default_notifier()
    oms = OMS(session, broker, notifier=notifier)
    return {
        "settings": settings,
        "session": session,
        "provider": provider,
        "broker": broker,
        "strategies": list(strategies),
        "notifier": notifier,
        "oms": oms,
        "symbol": symbol,
        "timeframe": timeframe,
    }


def main(
    interval_seconds: float = 30.0,
    *,
    iterations: int | None = None,
    symbol: str = DEFAULT_SYMBOL,
    timeframe: str = DEFAULT_TIMEFRAME,
    strategy_ids: Sequence[str] | None = None,
) -> None:
    settings = get_settings()
    log = setup_logging(settings.log_level, settings.log_json)
    log.info(
        "worker started (paper, symbol=%s timeframe=%s)",
        symbol,
        timeframe,
        extra={"event": "worker_start", "symbol": symbol, "timeframe": timeframe},
    )
    wired = build_worker(
        settings,
        symbol=symbol,
        timeframe=timeframe,
        strategies=default_strategies(strategy_ids),
    )
    session = wired["session"]
    count = 0
    try:
        while iterations is None or count < iterations:
            result = run_bar_cycle(
                session,
                wired["provider"],
                lambda: datetime.now(timezone.utc),
                symbol=symbol,
                timeframe=timeframe,
                strategies=wired["strategies"],
                broker=wired["broker"],
                oms=wired["oms"],
                notifier=wired["notifier"],
                commit=True,
            )
            log.info(
                "bar cycle: skipped=%s reason=%s signals=%d orders=%d",
                result.skipped,
                result.reason,
                len(result.signals_created),
                len(result.order_ids),
                extra={"event": "bar_cycle", "symbol": symbol, "timeframe": timeframe},
            )
            count += 1
            if iterations is not None and count >= iterations:
                break
            time.sleep(interval_seconds)
    except KeyboardInterrupt:
        log.info("worker stopped", extra={"event": "worker_stop"})
    finally:
        session.close()


if __name__ == "__main__":
    main()
