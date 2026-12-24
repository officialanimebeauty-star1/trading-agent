"""Causal technical-indicator library (Phase 2).

Every indicator returns a list aligned with the input bars: index ``i`` holds the
value computed from bars ``0..i`` only (no lookahead), or ``None`` while the
warmup window is incomplete. That property makes past values immune to bars
added later, which ``tests/test_indicators.py`` asserts directly.

When numpy is installed the rolling windows and differences are vectorized;
without numpy the same definitions run in plain Python. Both paths implement
identical formulas and the tests run against both.

Conventions (documented so golden files and strategies agree):
- SMA(n): arithmetic mean of the last n values; first value at index n-1.
- EMA(n): seeded with the SMA of the first n values at index n-1, then
  ``ema[t] = alpha * x[t] + (1 - alpha) * ema[t-1]`` with ``alpha = 2/(n+1)``.
- RSI(n): Wilder smoothing. First value at index n from the mean gain/loss of
  the first n changes. A zero average loss gives 100 (or 50 when the average
  gain is also zero).
- MACD(fast, slow, signal): EMA(fast) - EMA(slow), the signal line is an EMA of
  the MACD line seeded with its first ``signal`` values, histogram is line minus
  signal.
- ATR(n): Wilder smoothing. True range at bar 0 is high-low; the first ATR sits
  at index n and averages true ranges 1..n.
- Bollinger(n, k): SMA(n) +/- k * population standard deviation (ddof=0).
- Stochastic RSI: normalized RSI over ``stoch_period`` RSI readings, %K is the
  SMA of the raw series, %D is the SMA of %K.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from ..data.schemas import Candle

try:  # numpy is optional: the fallback is pure Python
    import numpy as _np
except Exception:  # pragma: no cover - exercised only where numpy is missing
    _np = None  # type: ignore[assignment]

_HAS_NUMPY = _np is not None
_FORCE_PURE = False


def set_pure_python(enabled: bool) -> None:
    """Force the plain-Python calculation path (used by the equivalence tests)."""
    global _FORCE_PURE
    _FORCE_PURE = bool(enabled)


def backend_in_use() -> str:
    """Name of the numeric backend the next call will use: 'numpy' or 'python'."""
    return "numpy" if (_HAS_NUMPY and not _FORCE_PURE) else "python"


def _use_numpy() -> bool:
    return _HAS_NUMPY and not _FORCE_PURE


def _floats(values: Iterable[float]) -> list[float]:
    out: list[float] = []
    for value in values:
        f = float(value)
        if not math.isfinite(f):
            raise ValueError(f"indicator input must be finite, got {value!r}")
        out.append(f)
    return out


def _check_period(period: int, name: str = "period") -> None:
    if not isinstance(period, int) or isinstance(period, bool) or period <= 0:
        raise ValueError(f"{name} must be a positive integer, got {period!r}")


def _round_none(value: Any) -> float | None:
    return None if value is None else float(value)


def sma(values: Sequence[float], period: int) -> list[float | None]:
    """Simple moving average over ``period`` values; None until the window is full."""
    _check_period(period)
    vals = _floats(values)
    n = len(vals)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    if _use_numpy():
        arr = _np.asarray(vals, dtype=float)
        windows = _np.lib.stride_tricks.sliding_window_view(arr, period)
        means = windows.mean(axis=1)
        for offset, mean in enumerate(means, start=period - 1):
            out[offset] = float(mean)
        return out
    window_sum = sum(vals[:period])
    out[period - 1] = window_sum / period
    for i in range(period, n):
        window_sum += vals[i] - vals[i - period]
        out[i] = window_sum / period
    return out


def sma_set(values: Sequence[float], periods: Sequence[int]) -> dict[int, list[float | None]]:
    """SMA for each requested period, keyed by period."""
    return {int(p): sma(values, int(p)) for p in periods}


def ema(values: Sequence[float], period: int) -> list[float | None]:
    """Exponential moving average seeded with the SMA of the first ``period`` values."""
    _check_period(period)
    vals = _floats(values)
    n = len(vals)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    alpha = 2.0 / (period + 1.0)
    if _use_numpy():
        arr = _np.asarray(vals, dtype=float)
        prev = float(arr[:period].mean())
        out[period - 1] = prev
        for i in range(period, n):
            prev = alpha * float(arr[i]) + (1.0 - alpha) * prev
            out[i] = prev
        return out
    prev = sum(vals[:period]) / period
    out[period - 1] = prev
    for i in range(period, n):
        prev = alpha * vals[i] + (1.0 - alpha) * prev
        out[i] = prev
    return out


def ema_set(values: Sequence[float], periods: Sequence[int]) -> dict[int, list[float | None]]:
    """EMA for each requested period, keyed by period."""
    return {int(p): ema(values, int(p)) for p in periods}


def _ema_of_optional(values: Sequence[float | None], period: int) -> list[float | None]:
    """EMA over the contiguous valid run of a series with leading Nones (same indices)."""
    _check_period(period)
    n = len(values)
    out: list[float | None] = [None] * n
    valid_indices = [i for i, v in enumerate(values) if v is not None]
    if not valid_indices:
        return out
    start = valid_indices[0]
    if any(v is None for v in values[start:]):
        raise ValueError("optional EMA series must have Nones only at the front")
    valid = [float(v) for v in values[start:]]  # type: ignore[arg-type]
    if len(valid) < period:
        return out
    ema_values = ema(valid, period)
    for offset, value in enumerate(ema_values):
        out[start + offset] = value
    return out


def rsi(closes: Sequence[float], period: int = 14) -> list[float | None]:
    """Wilder relative strength index; first value at index ``period``."""
    _check_period(period)
    vals = _floats(closes)
    n = len(vals)
    out: list[float | None] = [None] * n
    if n <= period:
        return out

    if _use_numpy():
        arr = _np.asarray(vals, dtype=float)
        diffs = _np.diff(arr)
        changes = [float(d) for d in diffs]
    else:
        changes = [vals[i] - vals[i - 1] for i in range(1, n)]

    gains = [max(c, 0.0) for c in changes]
    losses = [max(-c, 0.0) for c in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    out[period] = _rsi_from_averages(avg_gain, avg_loss)
    for i in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i + 1] = _rsi_from_averages(avg_gain, avg_loss)
    return out


def _rsi_from_averages(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0.0:
        return 50.0 if avg_gain == 0.0 else 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


@dataclass(frozen=True)
class MacdResult:
    """MACD line, signal line and histogram, each aligned with the input closes."""

    macd: list[float | None]
    signal: list[float | None]
    histogram: list[float | None]


def macd(
    closes: Sequence[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> MacdResult:
    """MACD line/signal/histogram using EMA fast minus EMA slow."""
    _check_period(fast, "fast")
    _check_period(slow, "slow")
    _check_period(signal, "signal")
    if fast >= slow:
        raise ValueError("macd fast period must be smaller than slow period")
    vals = _floats(closes)
    n = len(vals)
    fast_line = ema(vals, fast)
    slow_line = ema(vals, slow)
    line: list[float | None] = [
        (f - s) if (f is not None and s is not None) else None
        for f, s in zip(fast_line, slow_line)
    ]
    signal_line = _ema_of_optional(line, signal)
    histogram: list[float | None] = [
        (m - sig) if (m is not None and sig is not None) else None
        for m, sig in zip(line, signal_line)
    ]
    return MacdResult(macd=line, signal=signal_line, histogram=histogram)


def true_range(candles: Sequence[Candle]) -> list[float]:
    """Wilder true range per bar; bar 0 is high-low."""
    out: list[float] = []
    prev_close: float | None = None
    for c in candles:
        if prev_close is None:
            out.append(float(c.high - c.low))
        else:
            out.append(
                float(
                    max(
                        c.high - c.low,
                        abs(c.high - prev_close),
                        abs(c.low - prev_close),
                    )
                )
            )
        prev_close = c.close
    return out


def atr(candles: Sequence[Candle], period: int = 14) -> list[float | None]:
    """Wilder average true range; first value at index ``period`` (TR bars 1..period)."""
    _check_period(period)
    n = len(candles)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    tr = true_range(candles)
    prev = sum(tr[1 : period + 1]) / period
    out[period] = prev
    for i in range(period + 1, n):
        prev = (prev * (period - 1) + tr[i]) / period
        out[i] = prev
    return out


@dataclass(frozen=True)
class BollingerBands:
    """Bollinger bands plus width and position of close inside the band."""

    middle: list[float | None]
    upper: list[float | None]
    lower: list[float | None]
    width: list[float | None]
    percent_b: list[float | None]


def bollinger_bands(
    closes: Sequence[float],
    period: int = 20,
    num_std: float = 2.0,
) -> BollingerBands:
    """SMA middle band with population-std bands and %B (population std, ddof=0)."""
    _check_period(period)
    if num_std < 0:
        raise ValueError("num_std must be non-negative")
    vals = _floats(closes)
    n = len(vals)
    middle = sma(vals, period)
    upper: list[float | None] = [None] * n
    lower: list[float | None] = [None] * n
    width: list[float | None] = [None] * n
    percent_b: list[float | None] = [None] * n
    if n < period:
        return BollingerBands(middle, upper, lower, width, percent_b)

    if _use_numpy():
        arr = _np.asarray(vals, dtype=float)
        windows = _np.lib.stride_tricks.sliding_window_view(arr, period)
        stds = windows.std(axis=1, ddof=0)
        std_list = [None] * (period - 1) + [float(s) for s in stds]
    else:
        std_list = [None] * n
        for i in range(period - 1, n):
            window = vals[i - period + 1 : i + 1]
            mean = sum(window) / period
            variance = sum((x - mean) ** 2 for x in window) / period
            std_list[i] = math.sqrt(variance)

    for i in range(period - 1, n):
        mid = middle[i]
        std = std_list[i]
        if mid is None or std is None:
            continue
        up = mid + num_std * std
        low = mid - num_std * std
        upper[i] = up
        lower[i] = low
        width[i] = (up - low) / mid if mid != 0 else None
        band = up - low
        percent_b[i] = (vals[i] - low) / band if band != 0 else 50.0
    return BollingerBands(middle, upper, lower, width, percent_b)


@dataclass(frozen=True)
class StochasticRsi:
    """Stochastic RSI %K and %D lines aligned with the closes."""

    k: list[float | None]
    d: list[float | None]


def stochastic_rsi(
    closes: Sequence[float],
    rsi_period: int = 14,
    stoch_period: int = 14,
    k_smooth: int = 3,
    d_smooth: int = 3,
) -> StochasticRsi:
    """Stochastic RSI: %K is SMA(raw, k_smooth), %D is SMA(%K, d_smooth)."""
    _check_period(rsi_period, "rsi_period")
    _check_period(stoch_period, "stoch_period")
    _check_period(k_smooth, "k_smooth")
    _check_period(d_smooth, "d_smooth")
    vals = _floats(closes)
    n = len(vals)
    rsi_values = rsi(vals, rsi_period)
    raw: list[float | None] = [None] * n
    for i in range(n):
        start = i - stoch_period + 1
        if start < 0:
            continue
        window = rsi_values[start : i + 1]
        if any(v is None for v in window):
            continue
        numbers = [float(v) for v in window]  # type: ignore[arg-type]
        low = min(numbers)
        high = max(numbers)
        current = float(rsi_values[i])  # type: ignore[arg-type]
        raw[i] = 50.0 if high == low else (current - low) / (high - low) * 100.0
    k_line = _sma_optional(raw, k_smooth)
    d_line = _sma_optional(k_line, d_smooth)
    return StochasticRsi(k=k_line, d=d_line)


def _sma_optional(values: Sequence[float | None], period: int) -> list[float | None]:
    """SMA over a series with leading/embedded Nones (only contiguous valid runs)."""
    _check_period(period)
    n = len(values)
    out: list[float | None] = [None] * n
    run: list[float] = []
    for i, value in enumerate(values):
        if value is None:
            run.clear()
            continue
        run.append(float(value))
        if len(run) > period:
            run.pop(0)
        if len(run) == period:
            out[i] = sum(run) / period
    return out


def volume_sma(candles: Sequence[Candle], period: int = 20) -> list[float | None]:
    """Simple moving average of bar volume."""
    return sma([c.volume for c in candles], period)


def last_value(series: Sequence[float | None]) -> float | None:
    """Last element of an aligned indicator series, or None when the last value is unset."""
    return _round_none(series[-1]) if series else None


__all__ = [
    "BollingerBands",
    "MacdResult",
    "StochasticRsi",
    "atr",
    "backend_in_use",
    "bollinger_bands",
    "ema",
    "ema_set",
    "last_value",
    "macd",
    "rsi",
    "set_pure_python",
    "sma",
    "sma_set",
    "stochastic_rsi",
    "true_range",
    "volume_sma",
]
