from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from olamyad_agent.data.gaps import (
    align_floor,
    backfill_ranges,
    expected_timestamps,
    find_gaps,
    gaps_from_candles,
    is_stale,
)
from olamyad_agent.data.schemas import Candle, Gap, Timeframe

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


def ts(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


class TestAlignAndExpected(unittest.TestCase):
    def test_align_floor(self) -> None:
        self.assertEqual(align_floor(ts(7) + timedelta(seconds=30), Timeframe.M5), ts(5))
        self.assertEqual(align_floor(ts(59) + timedelta(minutes=2), Timeframe.H1), ts(0) + timedelta(hours=1))

    def test_align_floor_converts_to_utc(self) -> None:
        aware = datetime(2026, 12, 1, 1, 0, tzinfo=timezone(timedelta(hours=1)))
        self.assertEqual(align_floor(aware, Timeframe.M1), T0)

    def test_expected_timestamps_inclusive(self) -> None:
        out = expected_timestamps(ts(0), ts(4), Timeframe.M1)
        self.assertEqual(out, [ts(0), ts(1), ts(2), ts(3), ts(4)])
        self.assertEqual(expected_timestamps(ts(0), ts(0), Timeframe.M1), [ts(0)])


class TestFindGaps(unittest.TestCase):
    def test_no_gaps(self) -> None:
        present = [ts(i) for i in range(5)]
        self.assertEqual(find_gaps(present, Timeframe.M1, ts(0), ts(4)), [])

    def test_middle_gap_merged_into_one_range(self) -> None:
        present = [ts(0), ts(1), ts(4), ts(5)]
        gaps = find_gaps(present, Timeframe.M1, ts(0), ts(5))
        self.assertEqual(gaps, [Gap(start=ts(2), end=ts(3), missing_bars=2)])

    def test_leading_and_trailing_gaps(self) -> None:
        present = [ts(2), ts(3)]
        gaps = find_gaps(present, Timeframe.M1, ts(0), ts(5))
        self.assertEqual(
            gaps,
            [
                Gap(start=ts(0), end=ts(1), missing_bars=2),
                Gap(start=ts(4), end=ts(5), missing_bars=2),
            ],
        )

    def test_two_separate_gaps(self) -> None:
        present = [ts(0), ts(15)]
        gaps = find_gaps(present, Timeframe.M5, ts(0), ts(15))
        # M5 bars align at 0,5,10,15 -> present 0 and 15 -> missing 5,10
        self.assertEqual(gaps, [Gap(start=ts(5), end=ts(10), missing_bars=2)])
        present = [ts(0), ts(5), ts(15)]
        gaps = find_gaps(present, Timeframe.M5, ts(0), ts(15))
        self.assertEqual(gaps, [Gap(start=ts(10), end=ts(10), missing_bars=1)])
        # unaligned timestamps do not count as bars
        gaps = find_gaps([ts(0), ts(3)], Timeframe.M5, ts(0), ts(15))
        self.assertEqual(gaps, [Gap(start=ts(5), end=ts(15), missing_bars=3)])

    def test_timestamps_outside_window_ignored(self) -> None:
        present = [ts(-1), ts(0), ts(1), ts(99)]
        self.assertEqual(find_gaps(present, Timeframe.M1, ts(0), ts(1)), [])

    def test_seconds_step(self) -> None:
        start = T0 + timedelta(seconds=0)
        present = [start, start + timedelta(minutes=1)]
        gaps = find_gaps(present, Timeframe.M1, start, start + timedelta(minutes=2))
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0].missing_bars, 1)

    def test_gaps_from_candles(self) -> None:
        candles = [
            Candle(ts=ts(0), open=1, high=2, low=0.5, close=1.5, volume=1),
            Candle(ts=ts(3), open=1, high=2, low=0.5, close=1.5, volume=1),
        ]
        gaps = gaps_from_candles(candles, Timeframe.M1, ts(0), ts(3))
        self.assertEqual(gaps, [Gap(start=ts(1), end=ts(2), missing_bars=2)])


class TestBackfillRanges(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertEqual(backfill_ranges([], Timeframe.M1), [])

    def test_single_and_multiple(self) -> None:
        gaps = [
            Gap(start=ts(2), end=ts(3), missing_bars=2),
            Gap(start=ts(10), end=ts(10), missing_bars=1),
        ]
        self.assertEqual(
            backfill_ranges(gaps, Timeframe.M1),
            [(ts(2), 2), (ts(10), 1)],
        )

    def test_adjacent_gaps_merged(self) -> None:
        gaps = [
            Gap(start=ts(2), end=ts(3), missing_bars=2),
            Gap(start=ts(4), end=ts(5), missing_bars=2),
        ]
        self.assertEqual(backfill_ranges(gaps, Timeframe.M1), [(ts(2), 4)])


class TestStaleness(unittest.TestCase):
    def test_missing_data_is_stale(self) -> None:
        self.assertTrue(is_stale(None, Timeframe.M1, now=ts(10)))

    def test_fresh_data(self) -> None:
        self.assertFalse(is_stale(ts(10), Timeframe.M1, now=ts(11)))

    def test_old_data_is_stale(self) -> None:
        self.assertTrue(is_stale(ts(10), Timeframe.M1, now=ts(13), max_age_bars=2.0))

    def test_boundary_not_stale_until_exceeded(self) -> None:
        self.assertFalse(is_stale(ts(10), Timeframe.M1, now=ts(12), max_age_bars=2.0))
        self.assertTrue(is_stale(ts(10), Timeframe.M1, now=ts(12) + timedelta(seconds=1), max_age_bars=2.0))

    def test_hour_timeframe(self) -> None:
        self.assertFalse(is_stale(T0, Timeframe.H1, now=T0 + timedelta(minutes=90)))
        self.assertTrue(is_stale(T0, Timeframe.H1, now=T0 + timedelta(hours=3)))


if __name__ == "__main__":
    unittest.main()
