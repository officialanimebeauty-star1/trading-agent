"""Evaluate a strategy at one bar close from stored candles + features.

One code path for the live worker and for backtests: both read the stored
candle rows and the stored feature snapshots for a (venue, symbol, timeframe),
rebuild the causal :class:`MarketSnapshot`, and call ``strategy.evaluate``.
No lookahead is possible because only candles up to the target bar and feature
snapshots keyed by those bars' timestamps are exposed.

The feature mapping served to strategies reads stored feature values. Lagged
keys (``rsi_14@1``) resolve through the stored snapshot of the earlier bar, so
the strategy sees exactly the recorded feature history rather than a
recomputed approximation.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from ..data.schemas import Candle, Timeframe
from ..data.storage import get_candles
from ..market.features import (
    FEATURE_SET_VERSION,
    FeatureSnapshot,
    load_feature_snapshots,
)
from ..strategies.base import Strategy
from ..strategies.context import MarketSeries, MarketSnapshot
from ..strategies.models import FilterContext, StrategyDecision


class MissingFeatureSnapshotError(ValueError):
    """No stored feature snapshot exists for a bar the evaluation needs."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_feature_inputs(inputs: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 over a feature snapshot's stored inputs.

    Canonical JSON (sorted keys, compact separators) so the same raw bars and
    config always hash identically; hex digest is the reproducibility tag put
    in a signal's rationale.
    """
    canonical = json.dumps(inputs, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def feature_inputs_hash(snapshot: FeatureSnapshot) -> str:
    """SHA-256 of the snapshot's stored inputs (bars + config)."""
    return hash_feature_inputs(snapshot.inputs)


class StoredFeatureView(Mapping[str, Any]):
    """Feature view backed by stored :class:`FeatureSnapshot` rows.

    Keys mirror ``MarketSeries.feature_at``: a key may carry a ``@k`` lag
    suffix, resolved against the stored snapshot ``k`` bars earlier. A lag
    before the first stored bar yields ``None`` (same as the causal view). A
    key missing from a stored snapshot raises ``KeyError``; the strategy's
    ``feature()`` helper turns that into ``None`` (warm-up incomplete).
    """

    def __init__(
        self,
        current: FeatureSnapshot,
        snapshots_by_ts: Mapping[datetime, FeatureSnapshot],
        candles: list[Candle],
        index: int,
    ) -> None:
        self._current = current
        self._snapshots = {_as_utc(k): v for k, v in snapshots_by_ts.items()}
        self._candles = candles
        self._index = index
        self._cache: dict[str, Any] = {}

    def __getitem__(self, key: str) -> Any:
        if key in self._cache:
            return self._cache[key]
        value = self._resolve(key)
        self._cache[key] = value
        return value

    def _snapshot_at(self, index: int) -> FeatureSnapshot:
        ts = _as_utc(self._candles[index].ts)
        snap = self._snapshots.get(ts)
        if snap is None:
            raise MissingFeatureSnapshotError(
                f"missing stored feature snapshot for bar {ts.isoformat()}"
            )
        return snap

    def _resolve(self, key: str) -> Any:
        lag = 0
        base = key
        if "@" in key:
            base, lag_text = key.rsplit("@", 1)
            lag = int(lag_text)
            if lag < 0:
                raise ValueError(f"negative lag in feature key {key!r}")
        target = self._index - lag
        if target < 0:
            return None
        snap = self._snapshot_at(target)
        values = snap.values or {}
        if base not in values:
            raise KeyError(key)
        return values[base]

    def __iter__(self) -> Iterator[str]:
        return iter(self._current.values or {})

    def __len__(self) -> int:
        return len(self._current.values or {})

    def as_dict(self) -> dict[str, Any]:
        return dict(self._current.values or {})


@dataclass(frozen=True)
class BarCloseEvaluation:
    """Strategy decision at one stored bar close plus its provenance."""

    snapshot: MarketSnapshot
    feature_snapshot: FeatureSnapshot
    feature_inputs_hash: str
    decision: StrategyDecision
    bar: Candle

    @property
    def bar_index(self) -> int:
        return self.snapshot.index

    @property
    def decision_time(self) -> datetime:
        return self.snapshot.decision_time


def build_stored_snapshot(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe | str,
    *,
    bar_index: int | None = None,
    feature_set_version: str = FEATURE_SET_VERSION,
) -> tuple[MarketSnapshot, FeatureSnapshot, list[Candle]]:
    """Rebuild the causal snapshot for one bar from stored candles + features."""
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    all_candles = get_candles(session, venue, symbol, tf)
    if not all_candles:
        raise ValueError(f"no stored candles for {venue} {symbol} {tf.value}")
    idx = len(all_candles) - 1 if bar_index is None else bar_index
    if idx < 0 or idx >= len(all_candles):
        raise ValueError(f"bar_index {idx} out of range for {len(all_candles)} stored candles")
    candles = all_candles[: idx + 1]
    target_ts = _as_utc(candles[-1].ts)
    snapshots = load_feature_snapshots(
        session, venue, symbol, tf, feature_set_version=feature_set_version
    )
    by_ts = {_as_utc(s.ts): s for s in snapshots}
    target = by_ts.get(target_ts)
    if target is None:
        raise MissingFeatureSnapshotError(
            f"no stored feature snapshot for {venue} {symbol} {tf.value} at "
            f"{target_ts.isoformat()} (version {feature_set_version})"
        )
    series = MarketSeries(candles, symbol, tf)
    base_snapshot = series.snapshot(idx)
    features = StoredFeatureView(target, by_ts, candles, idx)
    snapshot = MarketSnapshot(
        symbol=symbol,
        timeframe=tf,
        index=idx,
        decision_time=base_snapshot.decision_time,
        features=features,
        structure=base_snapshot.structure,
    )
    return snapshot, target, candles


def evaluate_bar_close(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe | str,
    strategy: Strategy,
    *,
    bar_index: int | None = None,
    filters: FilterContext | None = None,
    feature_set_version: str = FEATURE_SET_VERSION,
) -> BarCloseEvaluation:
    """Evaluate ``strategy`` on stored candles + features at one bar close.

    Same call path for the backtest and the live worker. Returns the decision
    with the snapshot, the stored feature snapshot and its inputs hash.
    """
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    snapshot, feature_snapshot, candles = build_stored_snapshot(
        session,
        venue,
        symbol,
        tf,
        bar_index=bar_index,
        feature_set_version=feature_set_version,
    )
    decision = strategy.evaluate(candles, snapshot, filters or FilterContext())
    return BarCloseEvaluation(
        snapshot=snapshot,
        feature_snapshot=feature_snapshot,
        feature_inputs_hash=feature_inputs_hash(feature_snapshot),
        decision=decision,
        bar=candles[snapshot.index],
    )


__all__ = [
    "BarCloseEvaluation",
    "MissingFeatureSnapshotError",
    "StoredFeatureView",
    "build_stored_snapshot",
    "evaluate_bar_close",
    "feature_inputs_hash",
    "hash_feature_inputs",
]
