"""Gap detection and staleness checks (pure functions)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .schemas import Candle, Gap, Timeframe, ensure_utc


def align_floor(dt: datetime, timeframe: Timeframe) -> datetime:
    """Floor a datetime down to the start of its timeframe bar (UTC)."""
    dt = ensure_utc(dt)
    epoch = int(dt.timestamp())
    floored = epoch - (epoch % timeframe.seconds)
    return datetime.fromtimestamp(floored, tz=timezone.utc)


def expected_timestamps(start: datetime, end: datetime, timeframe: Timeframe) -> list[datetime]:
    """All bar-open timestamps from `start` to `end` inclusive, both aligned by this function's floor."""
    start = align_floor(start, timeframe)
    end = ensure_utc(end)
    step = timedelta(seconds=timeframe.seconds)
    out: list[datetime] = []
    cur = start
    while cur <= end:
        out.append(cur)
        cur += step
    return out


def find_gaps(
    timestamps: list[datetime] | set[datetime],
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
) -> list[Gap]:
    """Return contiguous missing-bar runs inside [start, end].

    Timestamps outside the window or unaligned are ignored; duplicates are collapsed.
    """
    start_aligned = align_floor(start, timeframe)
    end_utc = ensure_utc(end)
    present = {ensure_utc(ts) for ts in timestamps}

    gaps: list[Gap] = []
    run_start: datetime | None = None
    run_end: datetime | None = None
    run_count = 0

    for ts in expected_timestamps(start_aligned, end_utc, timeframe):
        if ts in present:
            if run_start is not None:
                assert run_end is not None
                gaps.append(Gap(start=run_start, end=run_end, missing_bars=run_count))
                run_start = run_end = None
                run_count = 0
        else:
            if run_start is None:
                run_start = ts
            run_end = ts
            run_count += 1

    if run_start is not None:
        assert run_end is not None
        gaps.append(Gap(start=run_start, end=run_end, missing_bars=run_count))
    return gaps


def gaps_from_candles(
    candles: list[Candle], timeframe: Timeframe, start: datetime, end: datetime
) -> list[Gap]:
    return find_gaps([c.ts for c in candles], timeframe, start, end)


def backfill_ranges(gaps: list[Gap], timeframe: Timeframe) -> list[tuple[datetime, int]]:
    """Turn gaps into fetch requests: (since datetime, number of bars to request)."""
    ranges: list[tuple[datetime, int]] = []
    if not gaps:
        return ranges
    current_start = gaps[0].start
    current_bars = gaps[0].missing_bars
    for gap in gaps[1:]:
        prev_end = current_start + timedelta(seconds=timeframe.seconds * (current_bars - 1))
        expected_next = prev_end + timedelta(seconds=timeframe.seconds)
        if gap.start == expected_next:
            current_bars += gap.missing_bars
        else:
            ranges.append((current_start, current_bars))
            current_start, current_bars = gap.start, gap.missing_bars
    ranges.append((current_start, current_bars))
    return ranges


def is_stale(
    last_ts: datetime | None,
    timeframe: Timeframe,
    now: datetime | None = None,
    max_age_bars: float = 2.0,
) -> bool:
    """True when the newest stored bar is older than `max_age_bars` bar durations.

    Missing data (last_ts is None) counts as stale.
    """
    if last_ts is None:
        return True
    now = ensure_utc(now or datetime.now(timezone.utc))
    last_ts = ensure_utc(last_ts)
    max_age = timedelta(seconds=timeframe.seconds * max_age_bars)
    return (now - last_ts) > max_age
