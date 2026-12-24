"""Feature builder and snapshot storage (Phase 2).

Builds one flat, JSON-serializable feature vector per (symbol, timeframe, bar
close) from causal indicators and market structure, and stores it through the
existing ``features`` table with the exact input bars and config used. A stored
snapshot can therefore be recomputed later and must match its stored values.

No lookahead: only bars up to and including ``index`` are passed into the
indicator/structure computations, so appending future bars cannot change a
snapshot already computed for an earlier bar.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..data.schemas import Candle, Timeframe
from ..db.models import Feature as FeatureRow
from .indicators import (
    atr,
    bollinger_bands,
    ema,
    macd,
    rsi,
    sma,
    stochastic_rsi,
    volume_sma,
)
from .structure import (
    assess_trend,
    classify_regime,
    find_support_resistance,
    find_zones,
    nearest_levels,
    patterns_on_bar,
)

FEATURE_SET_VERSION = "v1"
_FLOAT_DIGITS = 6

PATTERN_FLAGS = (
    "bullish_engulfing",
    "bearish_engulfing",
    "hammer",
    "shooting_star",
    "doji",
    "pin_bar_bullish",
    "pin_bar_bearish",
    "inside_bar",
)


@dataclass(frozen=True)
class FeatureConfig:
    """Indicator and structure parameters stored with every snapshot."""

    rsi_period: int = 14
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    ema_periods: tuple[int, ...] = (9, 21, 50, 200)
    sma_periods: tuple[int, ...] = (20, 50, 200)
    atr_period: int = 14
    bb_period: int = 20
    bb_std: float = 2.0
    stoch_rsi_period: int = 14
    stoch_rsi_k: int = 3
    stoch_rsi_d: int = 3
    volume_ma_period: int = 20
    swing_left: int = 2
    swing_right: int = 2
    sr_tolerance_pct: float = 0.5
    regime_lookback: int = 100
    high_vol_percentile: float = 80.0
    zone_impulse_bars: int = 3
    zone_impulse_atr_mult: float = 1.5

    def to_dict(self) -> dict[str, Any]:
        data = {
            "rsi_period": self.rsi_period,
            "macd_fast": self.macd_fast,
            "macd_slow": self.macd_slow,
            "macd_signal": self.macd_signal,
            "ema_periods": list(self.ema_periods),
            "sma_periods": list(self.sma_periods),
            "atr_period": self.atr_period,
            "bb_period": self.bb_period,
            "bb_std": self.bb_std,
            "stoch_rsi_period": self.stoch_rsi_period,
            "stoch_rsi_k": self.stoch_rsi_k,
            "stoch_rsi_d": self.stoch_rsi_d,
            "volume_ma_period": self.volume_ma_period,
            "swing_left": self.swing_left,
            "swing_right": self.swing_right,
            "sr_tolerance_pct": self.sr_tolerance_pct,
            "regime_lookback": self.regime_lookback,
            "high_vol_percentile": self.high_vol_percentile,
            "zone_impulse_bars": self.zone_impulse_bars,
            "zone_impulse_atr_mult": self.zone_impulse_atr_mult,
        }
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FeatureConfig":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known}
        if "ema_periods" in filtered:
            filtered["ema_periods"] = tuple(int(p) for p in filtered["ema_periods"])
        if "sma_periods" in filtered:
            filtered["sma_periods"] = tuple(int(p) for p in filtered["sma_periods"])
        return cls(**filtered)


@dataclass(frozen=True)
class FeatureSnapshot:
    """Feature vector plus the raw inputs that produced it."""

    venue: str
    symbol: str
    timeframe: Timeframe
    ts: datetime
    values: dict[str, Any]
    inputs: dict[str, Any]
    feature_set_version: str = FEATURE_SET_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "symbol": self.symbol,
            "timeframe": self.timeframe.value,
            "ts": self.ts.isoformat(),
            "feature_set_version": self.feature_set_version,
            "values": self.values,
            "inputs": self.inputs,
        }


def _clean(value: float | None) -> float | None:
    if value is None:
        return None
    f = float(value)
    if not math.isfinite(f):
        return None
    return round(f, _FLOAT_DIGITS)


def _pct_change(current: float | None, past: float | None) -> float | None:
    if current is None or past is None or past == 0:
        return None
    return _clean((current - past) / past)


def _bool_int(value: bool | None) -> int | None:
    return None if value is None else (1 if value else 0)


def _above(a: float | None, b: float | None) -> bool | None:
    if a is None or b is None:
        return None
    return a > b


def _zone_distance(price: float, low: float, high: float) -> float:
    if low <= price <= high:
        return 0.0
    return min(abs(price - low), abs(price - high))


def build_feature_vector(
    candles: Sequence[Candle],
    index: int | None = None,
    config: FeatureConfig | None = None,
) -> dict[str, Any]:
    """One JSON-serializable feature vector as of the bar at ``index``.

    Only candles ``0..index`` are used; ``index`` defaults to the last bar.
    Values whose warmup is incomplete (e.g. EMA 200 on a short history) are
    ``None`` rather than guessed.
    """
    if not candles:
        raise ValueError("build_feature_vector requires at least one candle")
    cfg = config or FeatureConfig()
    idx = len(candles) - 1 if index is None else index
    if idx < 0 or idx >= len(candles):
        raise ValueError(f"index {idx} out of range for {len(candles)} candles")
    window = list(candles[: idx + 1])
    last = window[-1]
    closes = [c.close for c in window]
    close = last.close

    features: dict[str, Any] = {}

    # --- price / returns ------------------------------------------------
    features["close"] = _clean(close)
    features["open"] = _clean(last.open)
    features["high"] = _clean(last.high)
    features["low"] = _clean(last.low)
    features["volume"] = _clean(last.volume)
    features["range_pct"] = _clean((last.high - last.low) / close) if close else None
    features["body_pct"] = _clean((last.close - last.open) / close) if close else None
    prev_close = closes[-2] if len(closes) >= 2 else None
    features["return_1"] = _pct_change(close, prev_close)
    past_5 = closes[-6] if len(closes) >= 6 else None
    features["return_5"] = _pct_change(close, past_5)
    if prev_close is not None and prev_close > 0 and close > 0:
        features["log_return_1"] = _clean(math.log(close / prev_close))
    else:
        features["log_return_1"] = None

    # --- moving averages ------------------------------------------------
    for period in cfg.ema_periods:
        series = ema(closes, period)
        value = series[-1]
        features[f"ema_{period}"] = _clean(value)
        features[f"close_vs_ema_{period}_pct"] = _pct_change(close, value)
        features[f"close_above_ema_{period}"] = _bool_int(_above(close, value))
    for period in cfg.sma_periods:
        value = sma(closes, period)[-1]
        features[f"sma_{period}"] = _clean(value)
        features[f"close_above_sma_{period}"] = _bool_int(_above(close, value))
    ema_periods = list(cfg.ema_periods)
    for i in range(len(ema_periods) - 1):
        short_p, long_p = ema_periods[i], ema_periods[i + 1]
        short_val = features.get(f"ema_{short_p}")
        long_val = features.get(f"ema_{long_p}")
        features[f"ema_{short_p}_above_{long_p}"] = _bool_int(_above(short_val, long_val))
    stack_parts = [features.get(f"ema_{p}") for p in ema_periods]
    if all(v is not None for v in stack_parts):
        stack = [float(v) for v in stack_parts]  # type: ignore[arg-type]
        if all(stack[i] > stack[i + 1] for i in range(len(stack) - 1)) and close > stack[0]:
            features["ma_trend_stack"] = 1
        elif all(stack[i] < stack[i + 1] for i in range(len(stack) - 1)) and close < stack[0]:
            features["ma_trend_stack"] = -1
        else:
            features["ma_trend_stack"] = 0
    else:
        features["ma_trend_stack"] = None

    # --- momentum -------------------------------------------------------
    rsi_series = rsi(closes, cfg.rsi_period)
    rsi_last = rsi_series[-1]
    features[f"rsi_{cfg.rsi_period}"] = _clean(rsi_last)
    features["rsi_overbought"] = None if rsi_last is None else int(rsi_last >= 70.0)
    features["rsi_oversold"] = None if rsi_last is None else int(rsi_last <= 30.0)

    macd_result = macd(closes, cfg.macd_fast, cfg.macd_slow, cfg.macd_signal)
    features["macd"] = _clean(macd_result.macd[-1])
    features["macd_signal"] = _clean(macd_result.signal[-1])
    features["macd_hist"] = _clean(macd_result.histogram[-1])

    stoch = stochastic_rsi(
        closes,
        rsi_period=cfg.rsi_period,
        stoch_period=cfg.stoch_rsi_period,
        k_smooth=cfg.stoch_rsi_k,
        d_smooth=cfg.stoch_rsi_d,
    )
    features["stoch_rsi_k"] = _clean(stoch.k[-1])
    features["stoch_rsi_d"] = _clean(stoch.d[-1])

    # --- volatility -----------------------------------------------------
    atr_value = atr(window, cfg.atr_period)[-1]
    features[f"atr_{cfg.atr_period}"] = _clean(atr_value)
    features["atr_pct"] = _pct_change(atr_value, close)
    bands = bollinger_bands(closes, cfg.bb_period, cfg.bb_std)
    features["bb_middle"] = _clean(bands.middle[-1])
    features["bb_upper"] = _clean(bands.upper[-1])
    features["bb_lower"] = _clean(bands.lower[-1])
    features["bb_width"] = _clean(bands.width[-1])
    features["bb_percent_b"] = _clean(bands.percent_b[-1])

    # --- volume ---------------------------------------------------------
    vol_avg = volume_sma(window, cfg.volume_ma_period)[-1]
    features[f"volume_sma_{cfg.volume_ma_period}"] = _clean(vol_avg)
    features["volume_ratio"] = (
        _clean(last.volume / vol_avg) if vol_avg not in (None, 0) else None
    )

    # --- structure ------------------------------------------------------
    assessment = assess_trend(
        window, left=cfg.swing_left, right=cfg.swing_right
    )
    features["trend_direction"] = assessment.direction.value
    features["higher_highs"] = assessment.higher_highs
    features["higher_lows"] = assessment.higher_lows
    features["swing_high_count"] = assessment.swing_high_count
    features["swing_low_count"] = assessment.swing_low_count
    features["last_swing_high"] = _clean(assessment.last_swing_high)
    features["last_swing_low"] = _clean(assessment.last_swing_low)
    features["distance_to_swing_high_pct"] = _pct_change(close, assessment.last_swing_high)
    features["distance_to_swing_low_pct"] = _pct_change(close, assessment.last_swing_low)

    levels = find_support_resistance(
        window,
        left=cfg.swing_left,
        right=cfg.swing_right,
        tolerance_pct=cfg.sr_tolerance_pct,
    )
    support, resistance = nearest_levels(levels, close)
    features["nearest_support"] = _clean(support.price) if support else None
    features["nearest_resistance"] = _clean(resistance.price) if resistance else None
    features["support_touches"] = support.touches if support else None
    features["resistance_touches"] = resistance.touches if resistance else None
    features["distance_to_support_pct"] = (
        _clean((close - support.price) / close) if support and close else None
    )
    features["distance_to_resistance_pct"] = (
        _clean((close - resistance.price) / close) if resistance and close else None
    )
    features["sr_level_count"] = len(levels)

    # --- supply / demand zones -----------------------------------------
    zones = find_zones(
        window,
        swing_left=cfg.swing_left,
        swing_right=cfg.swing_right,
        impulse_bars=cfg.zone_impulse_bars,
        impulse_atr_mult=cfg.zone_impulse_atr_mult,
        atr_period=cfg.atr_period,
    )
    demand_zones = [z for z in zones if z.kind == "demand"]
    supply_zones = [z for z in zones if z.kind == "supply"]
    features["demand_zone_count"] = len(demand_zones)
    features["supply_zone_count"] = len(supply_zones)
    nearest_demand = min(
        demand_zones, key=lambda z: _zone_distance(close, z.low, z.high), default=None
    )
    nearest_supply = min(
        supply_zones, key=lambda z: _zone_distance(close, z.low, z.high), default=None
    )
    features["nearest_demand_low"] = _clean(nearest_demand.low) if nearest_demand else None
    features["nearest_demand_high"] = _clean(nearest_demand.high) if nearest_demand else None
    features["nearest_supply_low"] = _clean(nearest_supply.low) if nearest_supply else None
    features["nearest_supply_high"] = _clean(nearest_supply.high) if nearest_supply else None
    features["distance_to_demand_pct"] = (
        _clean(_zone_distance(close, nearest_demand.low, nearest_demand.high) / close)
        if nearest_demand and close
        else None
    )
    features["distance_to_supply_pct"] = (
        _clean(_zone_distance(close, nearest_supply.low, nearest_supply.high) / close)
        if nearest_supply and close
        else None
    )

    # --- candlestick patterns on the current bar ------------------------
    bar_patterns = patterns_on_bar(window)
    flags = {name: 0 for name in PATTERN_FLAGS}
    pattern_labels: list[str] = []
    for pattern in bar_patterns:
        pattern_labels.append(f"{pattern.name}:{pattern.direction}")
        if pattern.name == "pin_bar":
            key = f"pin_bar_{pattern.direction}" if pattern.direction in ("bullish", "bearish") else None
        else:
            key = pattern.name
        if key in flags:
            flags[key] = 1
    for name in PATTERN_FLAGS:
        features[f"pattern_{name}"] = flags[name]
    features["pattern_count"] = len(bar_patterns)
    features["candle_patterns"] = pattern_labels

    # --- regime ---------------------------------------------------------
    regime = classify_regime(
        window,
        atr_period=cfg.atr_period,
        lookback=cfg.regime_lookback,
        high_volatility_percentile=cfg.high_vol_percentile,
        left=cfg.swing_left,
        right=cfg.swing_right,
    )
    features["regime"] = regime.regime.value
    features["regime_trend"] = regime.trend.value
    features["atr_percentile"] = _clean(regime.atr_percentile)

    return features


def _serialize_candles(candles: Sequence[Candle]) -> list[list[Any]]:
    return [
        [
            c.ts.astimezone(timezone.utc).isoformat(),
            c.open,
            c.high,
            c.low,
            c.close,
            c.volume,
        ]
        for c in candles
    ]


def _candles_from_inputs(inputs: dict[str, Any]) -> list[Candle]:
    bars = inputs.get("bars")
    if not isinstance(bars, list) or not bars:
        raise ValueError("inputs do not contain stored bars")
    candles: list[Candle] = []
    for row in bars:
        ts_raw, o, h, l, c, v = row
        ts = datetime.fromisoformat(ts_raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        candles.append(
            Candle(
                ts=ts,
                open=float(o),
                high=float(h),
                low=float(l),
                close=float(c),
                volume=float(v),
            )
        )
    return candles


def build_feature_snapshot(
    venue: str,
    symbol: str,
    timeframe: Timeframe | str,
    candles: Sequence[Candle],
    index: int | None = None,
    config: FeatureConfig | None = None,
    feature_set_version: str = FEATURE_SET_VERSION,
) -> FeatureSnapshot:
    """Build a snapshot with the exact bars/config used, ready to store."""
    if not candles:
        raise ValueError("build_feature_snapshot requires at least one candle")
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    cfg = config or FeatureConfig()
    idx = len(candles) - 1 if index is None else index
    if idx < 0 or idx >= len(candles):
        raise ValueError(f"index {idx} out of range for {len(candles)} candles")
    window = list(candles[: idx + 1])
    values = build_feature_vector(window, config=cfg)
    bar = window[-1]
    inputs: dict[str, Any] = {
        "feature_set_version": feature_set_version,
        "config": cfg.to_dict(),
        "bar_ts": bar.ts.astimezone(timezone.utc).isoformat(),
        "bars": _serialize_candles(window),
    }
    return FeatureSnapshot(
        venue=venue,
        symbol=symbol,
        timeframe=tf,
        ts=bar.ts.astimezone(timezone.utc),
        values=values,
        inputs=inputs,
        feature_set_version=feature_set_version,
    )


def build_feature_history(
    venue: str,
    symbol: str,
    timeframe: Timeframe | str,
    candles: Sequence[Candle],
    start_index: int = 0,
    config: FeatureConfig | None = None,
    feature_set_version: str = FEATURE_SET_VERSION,
) -> list[FeatureSnapshot]:
    """One snapshot per bar from ``start_index`` to the end (causal per bar)."""
    if not candles:
        return []
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    cfg = config or FeatureConfig()
    snapshots: list[FeatureSnapshot] = []
    for i in range(max(0, start_index), len(candles)):
        snapshots.append(
            build_feature_snapshot(
                venue, symbol, tf, candles, index=i, config=cfg,
                feature_set_version=feature_set_version,
            )
        )
    return snapshots


def reproduce_feature_values(snapshot: FeatureSnapshot) -> dict[str, Any]:
    """Recompute the feature vector from a snapshot's stored inputs."""
    stored_config = snapshot.inputs.get("config", {})
    cfg = FeatureConfig.from_dict(stored_config if isinstance(stored_config, dict) else {})
    candles = _candles_from_inputs(snapshot.inputs)
    return build_feature_vector(candles, config=cfg)


def verify_snapshot(snapshot: FeatureSnapshot) -> bool:
    """True when recomputing from stored inputs yields the stored values exactly."""
    return reproduce_feature_values(snapshot) == snapshot.values


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _dialect_insert(dialect_name: str):
    if dialect_name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
        return insert
    if dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
        return insert
    raise NotImplementedError(f"upsert not implemented for dialect {dialect_name!r}")


def store_feature_snapshots(session: Session, snapshots: Iterable[FeatureSnapshot]) -> int:
    """Upsert feature snapshots keyed by (venue, symbol, timeframe, ts, version)."""
    rows: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    for snap in snapshots:
        rows.append(
            {
                "venue": snap.venue,
                "symbol": snap.symbol,
                "timeframe": snap.timeframe.value,
                "ts": snap.ts.astimezone(timezone.utc),
                "feature_set_version": snap.feature_set_version,
                "values": snap.values,
                "inputs": snap.inputs,
                "created_at": now,
            }
        )
    if not rows:
        return 0
    insert_fn = _dialect_insert(session.get_bind().dialect.name)
    processed = 0
    chunk_size = 100
    for i in range(0, len(rows), chunk_size):
        chunk = rows[i : i + chunk_size]
        stmt = insert_fn(FeatureRow.__table__).values(chunk)
        stmt = stmt.on_conflict_do_update(
            index_elements=["venue", "symbol", "timeframe", "ts", "feature_set_version"],
            set_={
                "values": stmt.excluded["values"],
                "inputs": stmt.excluded["inputs"],
            },
        )
        session.execute(stmt)
        processed += len(chunk)
    session.flush()
    return processed


def store_feature_snapshot(session: Session, snapshot: FeatureSnapshot) -> int:
    """Store one snapshot; returns rows processed (1)."""
    return store_feature_snapshots(session, [snapshot])


def _row_to_snapshot(row: FeatureRow) -> FeatureSnapshot:
    values = row.values if isinstance(row.values, dict) else json.loads(row.values or "{}")
    inputs = row.inputs if isinstance(row.inputs, dict) else json.loads(row.inputs or "{}")
    return FeatureSnapshot(
        venue=row.venue,
        symbol=row.symbol,
        timeframe=Timeframe.parse(row.timeframe),
        ts=_as_utc(row.ts),
        values=values,
        inputs=inputs,
        feature_set_version=row.feature_set_version,
    )


def load_feature_snapshot(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe | str,
    ts: datetime,
    feature_set_version: str = FEATURE_SET_VERSION,
) -> FeatureSnapshot | None:
    """Read one stored snapshot by its full key, or None."""
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    stmt = select(FeatureRow).where(
        FeatureRow.venue == venue,
        FeatureRow.symbol == symbol,
        FeatureRow.timeframe == tf.value,
        FeatureRow.ts == _as_utc(ts),
        FeatureRow.feature_set_version == feature_set_version,
    )
    row = session.scalars(stmt).first()
    return _row_to_snapshot(row) if row is not None else None


def load_feature_snapshots(
    session: Session,
    venue: str,
    symbol: str,
    timeframe: Timeframe | str,
    feature_set_version: str = FEATURE_SET_VERSION,
) -> list[FeatureSnapshot]:
    """All stored snapshots for a (venue, symbol, timeframe), oldest first."""
    tf = timeframe if isinstance(timeframe, Timeframe) else Timeframe.parse(str(timeframe))
    stmt = (
        select(FeatureRow)
        .where(
            FeatureRow.venue == venue,
            FeatureRow.symbol == symbol,
            FeatureRow.timeframe == tf.value,
            FeatureRow.feature_set_version == feature_set_version,
        )
        .order_by(FeatureRow.ts.asc())
    )
    return [_row_to_snapshot(row) for row in session.scalars(stmt).all()]


__all__ = [
    "FEATURE_SET_VERSION",
    "FeatureConfig",
    "FeatureSnapshot",
    "PATTERN_FLAGS",
    "build_feature_history",
    "build_feature_snapshot",
    "build_feature_vector",
    "load_feature_snapshot",
    "load_feature_snapshots",
    "reproduce_feature_values",
    "store_feature_snapshot",
    "store_feature_snapshots",
    "verify_snapshot",
]
