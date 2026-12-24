"""Shared helpers for Phase 3 tests: synthetic candles, snapshots, scripted strategy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from olamyad_agent.data.schemas import Candle, Timeframe
from olamyad_agent.market.structure import (
    Regime,
    TrendDirection,
    Zone,
)
from olamyad_agent.risk.models import Direction
from olamyad_agent.strategies.base import BaseStrategy, Setup, StrategyParams
from olamyad_agent.strategies.context import MarketSnapshot, StructureSnapshot

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


def make_candles(
    rows: Sequence[Sequence[float]],
    *,
    start: datetime = T0,
    step_minutes: int = 60,
    volume: float = 100.0,
) -> list[Candle]:
    """Build candles from (open, high, low, close[, volume]) rows."""
    candles: list[Candle] = []
    for i, row in enumerate(rows):
        o, h, l, c = row[0], row[1], row[2], row[3]
        v = row[4] if len(row) > 4 else volume
        candles.append(
            Candle(
                ts=start + timedelta(minutes=step_minutes * i),
                open=float(o),
                high=float(h),
                low=float(l),
                close=float(c),
                volume=float(v),
            )
        )
    return candles


def make_structure(
    index: int,
    *,
    trend: TrendDirection = TrendDirection.UP,
    regime: Regime = Regime.TRENDING_UP,
    zones: Sequence[Zone] = (),
    atr_percentile: float | None = 50.0,
    higher_highs: bool | None = None,
    higher_lows: bool | None = None,
    last_swing_high: float | None = None,
    last_swing_low: float | None = None,
) -> StructureSnapshot:
    return StructureSnapshot(
        index=index,
        trend=trend,
        higher_highs=higher_highs,
        higher_lows=higher_lows,
        regime=regime,
        atr_percentile=atr_percentile,
        swings=(),
        zones=tuple(zones),
        patterns=(),
        last_swing_high=last_swing_high,
        last_swing_low=last_swing_low,
        nearest_support=None,
        nearest_resistance=None,
    )


def make_snapshot(
    index: int,
    decision_time: datetime,
    features: Mapping[str, Any],
    structure: StructureSnapshot,
    *,
    symbol: str = "BTC/USDT",
    timeframe: Timeframe | str = Timeframe.H1,
) -> MarketSnapshot:
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    return MarketSnapshot(
        symbol=symbol,
        timeframe=tf,
        index=index,
        decision_time=decision_time,
        features=dict(features),
        structure=structure,
    )


# ---------------------------------------------------------------------------
# Scripted strategy: deterministic entries at chosen bar indices, used to
# hand-check the backtester's fills, costs and accounting.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScriptParams(StrategyParams):
    tp1_rr: float = 2.0
    tp2_rr: float = 4.0
    tp3_rr: float = 6.0
    entry_zone_atr: float = 0.25


@dataclass(frozen=True)
class EntrySpec:
    index: int
    direction: Direction = Direction.LONG
    reference_price: float = 100.0
    stop_loss: float = 98.0
    entry_low: float = 99.0
    entry_high: float = 101.0


class ScriptedStrategy(BaseStrategy):
    """Emits the scripted setup at exactly the listed bar indices."""

    strategy_id = "scripted"
    version = "test-1"
    PARAMS_CLS = ScriptParams

    def __init__(
        self,
        entries: Sequence[EntrySpec],
        params: StrategyParams | None = None,
    ) -> None:
        super().__init__(params)
        self.entries = {e.index: e for e in entries}

    def _setup(self, candles: Sequence[Candle], snapshot: MarketSnapshot) -> tuple[Setup | None, tuple[str, ...]]:
        spec = self.entries.get(snapshot.index)
        if spec is None:
            return None, ("no_setup",)
        return (
            Setup(
                direction=spec.direction,
                reference_price=spec.reference_price,
                entry_low=spec.entry_low,
                entry_high=spec.entry_high,
                stop_loss=spec.stop_loss,
                invalidation="scripted invalidation",
                invalidation_price=spec.stop_loss,
                conditions={"scripted": True},
                values={"close": candles[snapshot.index].close},
            ),
            (),
        )
