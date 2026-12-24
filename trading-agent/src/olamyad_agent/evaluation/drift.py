"""Live-vs-backtest drift monitor (Phase 6). Pure functions, no I/O.

Compares the rolling live performance of the last ``window`` closed trades
against the expectation band recorded from the backtest / out-of-sample report:

- **expectancy_r** (mean R multiple per trade): live value must stay inside
  ``expected ± max(absolute_tolerance, |expected| * relative_tolerance)``;
- **win_rate**: live win rate is compared to the expected win rate with a
  normal-approximation band ``z * sqrt(p*(1-p)/n)``.

Findings are explicit:

- ``ok``: inside the band;
- ``alert``: outside the band (the alert-level finding);
- ``insufficient_data``: fewer than ``min_sample`` trades in the rolling
  window, or no backtest baseline was supplied. No alert is raised from a
  sample that is too small to say anything, and the message says so.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..backtest.models import TradeRecord
from ..backtest import metrics as m

LEVEL_OK = "ok"
LEVEL_ALERT = "alert"
LEVEL_INSUFFICIENT = "insufficient_data"

DEFAULT_ROLLING_WINDOW = 50
DEFAULT_MIN_SAMPLE = 20
DEFAULT_RELATIVE_TOLERANCE = 0.5
DEFAULT_ABSOLUTE_TOLERANCE = 0.15
DEFAULT_WIN_RATE_Z = 2.0


@dataclass(frozen=True)
class ExpectationBand:
    """Acceptable range around a backtest expectation for one metric."""

    metric: str
    center: float
    low: float
    high: float
    relative_tolerance: float
    absolute_tolerance: float

    def contains(self, value: float) -> bool:
        return self.low <= value <= self.high

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "center": self.center,
            "low": self.low,
            "high": self.high,
            "relative_tolerance": self.relative_tolerance,
            "absolute_tolerance": self.absolute_tolerance,
        }


def expectancy_band(
    expected: float,
    *,
    relative_tolerance: float = DEFAULT_RELATIVE_TOLERANCE,
    absolute_tolerance: float = DEFAULT_ABSOLUTE_TOLERANCE,
    metric: str = "expectancy_r",
) -> ExpectationBand:
    """Band ``expected ± width`` where ``width = max(abs_tol, |expected|*rel_tol)``."""
    if not isinstance(expected, (int, float)) or isinstance(expected, bool) or not math.isfinite(expected):
        raise ValueError(f"expected must be a finite number, got {expected!r}")
    if relative_tolerance < 0 or absolute_tolerance < 0:
        raise ValueError("tolerances must be non-negative")
    width = max(absolute_tolerance, abs(float(expected)) * relative_tolerance)
    center = float(expected)
    return ExpectationBand(
        metric=metric,
        center=center,
        low=center - width,
        high=center + width,
        relative_tolerance=relative_tolerance,
        absolute_tolerance=absolute_tolerance,
    )


@dataclass(frozen=True)
class DriftFinding:
    """One metric's rolling comparison result."""

    metric: str
    level: str
    live_value: float | None
    expected: float | None
    low: float | None
    high: float | None
    sample_size: int
    min_sample: int
    message: str
    deviation: float | None = None
    z_score: float | None = None

    @property
    def is_alert(self) -> bool:
        return self.level == LEVEL_ALERT

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "level": self.level,
            "is_alert": self.is_alert,
            "live_value": self.live_value,
            "expected": self.expected,
            "low": self.low,
            "high": self.high,
            "deviation": self.deviation,
            "z_score": self.z_score,
            "sample_size": self.sample_size,
            "min_sample": self.min_sample,
            "message": self.message,
        }


@dataclass(frozen=True)
class DriftReport:
    """All findings for one rolling window; overall level is the worst finding."""

    window: int
    sample_size: int
    min_sample: int
    findings: tuple[DriftFinding, ...]
    backtest_baseline: dict[str, Any] | None = None

    @property
    def alerts(self) -> tuple[DriftFinding, ...]:
        return tuple(f for f in self.findings if f.level == LEVEL_ALERT)

    @property
    def level(self) -> str:
        if any(f.level == LEVEL_ALERT for f in self.findings):
            return LEVEL_ALERT
        if any(f.level == LEVEL_INSUFFICIENT for f in self.findings):
            return LEVEL_INSUFFICIENT
        return LEVEL_OK

    @property
    def is_alert(self) -> bool:
        return self.level == LEVEL_ALERT

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "is_alert": self.is_alert,
            "window": self.window,
            "sample_size": self.sample_size,
            "min_sample": self.min_sample,
            "backtest_baseline": self.backtest_baseline,
            "findings": [f.to_dict() for f in self.findings],
        }


def _sort_key(trade: TradeRecord) -> tuple[Any, ...]:
    return (trade.exit_time, trade.entry_time, trade.symbol, trade.entry_index)


def rolling_window(trades: Sequence[TradeRecord], window: int) -> list[TradeRecord]:
    """The last ``window`` trades ordered by exit time (oldest first)."""
    if window < 1:
        raise ValueError("window must be at least 1")
    ordered = sorted(trades, key=_sort_key)
    return ordered[-window:]


def _insufficient_finding(metric: str, sample_size: int, min_sample: int, expected: float | None) -> DriftFinding:
    return DriftFinding(
        metric=metric,
        level=LEVEL_INSUFFICIENT,
        live_value=None,
        expected=expected,
        low=None,
        high=None,
        sample_size=sample_size,
        min_sample=min_sample,
        message=(
            f"insufficient data: {sample_size} trade(s) in rolling window, "
            f"minimum {min_sample}; no drift alert from this sample"
        ),
    )


def _expectancy_finding(
    trades: Sequence[TradeRecord],
    band: ExpectationBand,
    sample_size: int,
    min_sample: int,
) -> DriftFinding:
    live = m.expectancy_r(trades)
    if live is None:
        return _insufficient_finding(band.metric, sample_size, min_sample, band.center)
    if band.contains(live):
        return DriftFinding(
            metric=band.metric,
            level=LEVEL_OK,
            live_value=live,
            expected=band.center,
            low=band.low,
            high=band.high,
            sample_size=sample_size,
            min_sample=min_sample,
            deviation=live - band.center,
            message=(
                f"live {band.metric} {live:.3f} is inside the expected band "
                f"[{band.low:.3f}, {band.high:.3f}] around backtest {band.center:.3f}"
            ),
        )
    side = "below" if live < band.low else "above"
    return DriftFinding(
        metric=band.metric,
        level=LEVEL_ALERT,
        live_value=live,
        expected=band.center,
        low=band.low,
        high=band.high,
        sample_size=sample_size,
        min_sample=min_sample,
        deviation=live - band.center,
        message=(
            f"ALERT: live {band.metric} {live:.3f} is {side} the expected band "
            f"[{band.low:.3f}, {band.high:.3f}] around backtest {band.center:.3f} "
            f"({sample_size} trades)"
        ),
    )


def _win_rate_finding(
    trades: Sequence[TradeRecord],
    expected_win_rate: float,
    sample_size: int,
    min_sample: int,
    z_threshold: float,
) -> DriftFinding:
    if not 0.0 <= expected_win_rate <= 1.0:
        raise ValueError("expected_win_rate must be between 0 and 1")
    live = m.win_rate(trades)
    if live is None:
        return _insufficient_finding("win_rate", sample_size, min_sample, expected_win_rate)
    p = float(expected_win_rate)
    se = math.sqrt(p * (1.0 - p) / sample_size) if sample_size > 0 else 0.0
    z_score: float | None
    if se > 0:
        z_score = (live - p) / se
        out_of_band = abs(z_score) > z_threshold
        low = max(0.0, p - z_threshold * se)
        high = min(1.0, p + z_threshold * se)
    else:
        # baseline is 0% or 100%: any deviation is the whole band
        z_score = None
        out_of_band = live != p
        low = high = p
    if not out_of_band:
        return DriftFinding(
            metric="win_rate",
            level=LEVEL_OK,
            live_value=live,
            expected=p,
            low=low,
            high=high,
            sample_size=sample_size,
            min_sample=min_sample,
            deviation=live - p,
            z_score=z_score,
            message=(
                f"live win_rate {live:.3f} is inside the expected band "
                f"[{low:.3f}, {high:.3f}] around backtest {p:.3f}"
            ),
        )
    side = "below" if live < p else "above"
    return DriftFinding(
        metric="win_rate",
        level=LEVEL_ALERT,
        live_value=live,
        expected=p,
        low=low,
        high=high,
        sample_size=sample_size,
        min_sample=min_sample,
        deviation=live - p,
        z_score=z_score,
        message=(
            f"ALERT: live win_rate {live:.3f} is {side} the expected band "
            f"[{low:.3f}, {high:.3f}] around backtest {p:.3f} "
            f"(z={z_score:.2f} over {sample_size} trades)"
            if z_score is not None
            else (
                f"ALERT: live win_rate {live:.3f} differs from backtest {p:.3f} "
                f"({sample_size} trades)"
            )
        ),
    )


def evaluate_drift(
    trades: Sequence[TradeRecord],
    *,
    expected_expectancy_r: float | None = None,
    expected_win_rate: float | None = None,
    window: int = DEFAULT_ROLLING_WINDOW,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    relative_tolerance: float = DEFAULT_RELATIVE_TOLERANCE,
    absolute_tolerance: float = DEFAULT_ABSOLUTE_TOLERANCE,
    win_rate_z: float = DEFAULT_WIN_RATE_Z,
    band: ExpectationBand | None = None,
) -> DriftReport:
    """Compare the last ``window`` live trades against the backtest expectation.

    Both baselines are optional: with neither, the report is explicitly
    ``insufficient_data`` (no baseline recorded to compare against).
    """
    if max(window, min_sample) < 1:
        raise ValueError("window and min_sample must be at least 1")
    rolling = rolling_window(trades, window)
    n = len(rolling)
    findings: list[DriftFinding] = []

    if band is None and expected_expectancy_r is not None:
        band = expectancy_band(
            expected_expectancy_r,
            relative_tolerance=relative_tolerance,
            absolute_tolerance=absolute_tolerance,
        )
    if expected_win_rate is not None:
        if not (isinstance(expected_win_rate, (int, float)) and math.isfinite(expected_win_rate)):
            raise ValueError("expected_win_rate must be finite")

    if band is None and expected_win_rate is None:
        findings.append(
            DriftFinding(
                metric="baseline",
                level=LEVEL_INSUFFICIENT,
                live_value=None,
                expected=None,
                low=None,
                high=None,
                sample_size=n,
                min_sample=min_sample,
                message="insufficient data: no backtest baseline recorded; drift not evaluated",
            )
        )
        return DriftReport(
            window=window,
            sample_size=n,
            min_sample=min_sample,
            findings=tuple(findings),
            backtest_baseline=None,
        )

    if n < min_sample:
        metrics_checked: list[str] = []
        if band is not None:
            metrics_checked.append(band.metric)
        if expected_win_rate is not None:
            metrics_checked.append("win_rate")
        for metric in metrics_checked:
            if band is not None and metric == band.metric:
                expected = band.center
            else:
                expected = expected_win_rate
            findings.append(_insufficient_finding(metric, n, min_sample, expected))
    else:
        if band is not None:
            findings.append(_expectancy_finding(rolling, band, n, min_sample))
        if expected_win_rate is not None:
            findings.append(
                _win_rate_finding(rolling, float(expected_win_rate), n, min_sample, win_rate_z)
            )

    baseline: dict[str, Any] = {}
    if band is not None:
        baseline["expectancy_r"] = band.center
        baseline["expectancy_band"] = [band.low, band.high]
    if expected_win_rate is not None:
        baseline["win_rate"] = float(expected_win_rate)
    return DriftReport(
        window=window,
        sample_size=n,
        min_sample=min_sample,
        findings=tuple(findings),
        backtest_baseline=baseline,
    )


def band_from_backtest_metrics(
    backtest_metrics: Mapping[str, Any],
    *,
    relative_tolerance: float = DEFAULT_RELATIVE_TOLERANCE,
    absolute_tolerance: float = DEFAULT_ABSOLUTE_TOLERANCE,
) -> ExpectationBand | None:
    """Expectation band from a backtest / OOS metrics dict (``expectancy_r``)."""
    value = backtest_metrics.get("expectancy_r")
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return expectancy_band(
        number,
        relative_tolerance=relative_tolerance,
        absolute_tolerance=absolute_tolerance,
    )


def drift_from_backtest_metrics(
    trades: Sequence[TradeRecord],
    backtest_metrics: Mapping[str, Any],
    *,
    window: int = DEFAULT_ROLLING_WINDOW,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    relative_tolerance: float = DEFAULT_RELATIVE_TOLERANCE,
    absolute_tolerance: float = DEFAULT_ABSOLUTE_TOLERANCE,
    win_rate_z: float = DEFAULT_WIN_RATE_Z,
) -> DriftReport:
    """Evaluate drift using a recorded backtest metrics dict as the baseline."""
    raw_expectancy = backtest_metrics.get("expectancy_r")
    expected_r: float | None = None
    if raw_expectancy is not None and math.isfinite(float(raw_expectancy)):
        expected_r = float(raw_expectancy)
    raw_win = backtest_metrics.get("win_rate")
    expected_win: float | None = None
    if raw_win is not None and math.isfinite(float(raw_win)):
        expected_win = float(raw_win)
    band = (
        expectancy_band(
            expected_r,
            relative_tolerance=relative_tolerance,
            absolute_tolerance=absolute_tolerance,
        )
        if expected_r is not None
        else None
    )
    return evaluate_drift(
        trades,
        expected_expectancy_r=expected_r,
        expected_win_rate=expected_win,
        window=window,
        min_sample=min_sample,
        relative_tolerance=relative_tolerance,
        absolute_tolerance=absolute_tolerance,
        win_rate_z=win_rate_z,
        band=band,
    )


__all__ = [
    "DEFAULT_MIN_SAMPLE",
    "DEFAULT_RELATIVE_TOLERANCE",
    "DEFAULT_ABSOLUTE_TOLERANCE",
    "DEFAULT_ROLLING_WINDOW",
    "DEFAULT_WIN_RATE_Z",
    "DriftFinding",
    "DriftReport",
    "ExpectationBand",
    "LEVEL_ALERT",
    "LEVEL_INSUFFICIENT",
    "LEVEL_OK",
    "band_from_backtest_metrics",
    "drift_from_backtest_metrics",
    "evaluate_drift",
    "expectancy_band",
    "rolling_window",
]
