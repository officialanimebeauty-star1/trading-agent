from __future__ import annotations

import unittest

from sqlalchemy import select

from olamyad_agent.db.models import AuditLog
from olamyad_agent.signals.confidence import (
    confidence_from_session,
    estimate_confidence,
    outcomes_from_signals,
    record_signal_outcome,
    setup_bucket,
)
from olamyad_agent.signals.models import ConfidenceEstimate, Outcome, OutcomeRecord
from tests.signal_helpers import persist_signal
from tests.support import make_session


def outcomes(strategy: str, bucket: str, wins: int, losses: int, expired: int = 0):
    return [
        *[OutcomeRecord(strategy, bucket, Outcome.WIN) for _ in range(wins)],
        *[OutcomeRecord(strategy, bucket, Outcome.LOSS) for _ in range(losses)],
        *[OutcomeRecord(strategy, bucket, Outcome.EXPIRED) for _ in range(expired)],
    ]


class TestSetupBucket(unittest.TestCase):
    def test_bucket_key_is_stable_and_uses_all_parts(self) -> None:
        self.assertEqual(
            setup_bucket("trend_pullback", "long", "1h", "trending_up"),
            "trend_pullback|long|1h|trending_up",
        )
        self.assertNotEqual(
            setup_bucket("trend_pullback", "long", "1h", "trending_up"),
            setup_bucket("trend_pullback", "short", "1h", "trending_up"),
        )
        self.assertNotEqual(
            setup_bucket("trend_pullback", "long", "1h", "trending_up"),
            setup_bucket("trend_pullback", "long", "4h", "trending_up"),
        )
        self.assertEqual(
            setup_bucket("x", "long", "1h"), "x|long|1h|any"
        )

    def test_requires_strategy(self) -> None:
        with self.assertRaises(ValueError):
            setup_bucket("", "long", "1h")


class TestEstimateConfidence(unittest.TestCase):
    def test_below_min_sample_is_insufficient_data(self) -> None:
        bucket = "s|long|1h|trending_up"
        est = estimate_confidence(outcomes("s", bucket, 12, 7), "s", bucket, min_sample=20)
        self.assertFalse(est.sufficient)
        self.assertIsNone(est.confidence)
        self.assertIsNone(est.win_rate)
        self.assertEqual(est.sample_size, 19)
        self.assertEqual(est.min_sample, 20)
        self.assertEqual(est.wins + est.losses, 19)
        data = est.to_dict()
        self.assertEqual(data["status"], "insufficient_data")
        self.assertTrue(data["insufficient_data"])
        self.assertIsNone(data["confidence"])

    def test_at_min_sample_shows_win_rate_with_sample_size(self) -> None:
        bucket = "s|long|1h|trending_up"
        est = estimate_confidence(outcomes("s", bucket, 14, 6), "s", bucket, min_sample=20)
        self.assertTrue(est.sufficient)
        self.assertAlmostEqual(est.confidence, 0.7)
        self.assertEqual(est.confidence, est.win_rate)
        self.assertEqual(est.sample_size, 20)
        data = est.to_dict()
        self.assertEqual(data["status"], "sufficient")
        self.assertFalse(data["insufficient_data"])
        self.assertAlmostEqual(data["confidence"], 0.7)

    def test_expired_outcomes_do_not_count_toward_sample_or_win_rate(self) -> None:
        bucket = "s|long|1h|ranging"
        # 19 decisive + 10 expired is still insufficient
        est = estimate_confidence(
            outcomes("s", bucket, 10, 9, expired=10), "s", bucket, min_sample=20
        )
        self.assertFalse(est.sufficient)
        self.assertIsNone(est.confidence)
        self.assertEqual(est.sample_size, 19)
        self.assertEqual(est.expired, 10)
        self.assertEqual(est.total_outcomes, 29)

        # adding one decisive outcome flips it to sufficient; expired still excluded
        est2 = estimate_confidence(
            outcomes("s", bucket, 11, 9, expired=10), "s", bucket, min_sample=20
        )
        self.assertTrue(est2.sufficient)
        self.assertAlmostEqual(est2.win_rate, 11 / 20)
        self.assertEqual(est2.sample_size, 20)

    def test_only_matching_strategy_and_bucket_count(self) -> None:
        bucket = "s|long|1h|trending_up"
        records = (
            outcomes("s", bucket, 15, 5)
            + outcomes("s", "s|short|1h|trending_up", 50, 0)
            + outcomes("other", bucket, 50, 0)
        )
        est = estimate_confidence(records, "s", bucket, min_sample=20)
        self.assertTrue(est.sufficient)
        self.assertEqual(est.sample_size, 20)
        self.assertAlmostEqual(est.win_rate, 0.75)

    def test_empty_bucket_is_insufficient_with_zero_sample(self) -> None:
        est = estimate_confidence([], "s", "s|long|1h|any", min_sample=5)
        self.assertFalse(est.sufficient)
        self.assertEqual(est.sample_size, 0)
        self.assertIsNone(est.confidence)

    def test_min_sample_validation_and_outcome_validation(self) -> None:
        with self.assertRaises(ValueError):
            estimate_confidence([], "s", "b", min_sample=0)
        with self.assertRaises(ValueError):
            OutcomeRecord("s", "b", "maybe")
        # string outcomes are normalized
        rec = OutcomeRecord("s", "b", "WIN")
        self.assertIs(rec.outcome, Outcome.WIN)

    def test_confidence_property_hides_number_when_insufficient(self) -> None:
        est = ConfidenceEstimate.insufficient("b", 5, sample_size=3, wins=2, losses=1)
        self.assertIsNone(est.confidence)
        self.assertEqual(est.sample_size, 3)


class TestRecordedOutcomes(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def test_record_outcome_and_reload_from_signals(self) -> None:
        bucket = "trend_pullback|long|1h|trending_up"
        sig1 = persist_signal(
            self.session,
            status="executed",
            rationale={"strategy_id": "trend_pullback", "setup_bucket": bucket},
        )
        sig2 = persist_signal(
            self.session,
            status="executed",
            rationale={"strategy_id": "trend_pullback", "setup_bucket": bucket},
        )
        self.session.commit()
        record_signal_outcome(self.session, sig1, "win", detail="tp3")
        record_signal_outcome(self.session, sig2, Outcome.LOSS)
        self.session.commit()
        self.assertEqual(sig1.rationale["outcome"], "win")
        self.assertEqual(sig2.rationale["outcome"], "loss")
        audit = self.session.scalars(
            select(AuditLog).where(AuditLog.action == "signal_outcome_recorded")
        ).all()
        self.assertEqual(len(audit), 2)

        records = outcomes_from_signals(self.session)
        self.assertEqual(len(records), 2)
        est = confidence_from_session(self.session, "trend_pullback", bucket, min_sample=2)
        self.assertTrue(est.sufficient)
        self.assertAlmostEqual(est.win_rate, 0.5)
        self.assertEqual(est.sample_size, 2)

    def test_signals_without_outcome_are_ignored(self) -> None:
        persist_signal(self.session, status="active")
        self.session.commit()
        self.assertEqual(outcomes_from_signals(self.session), [])

    def test_unknown_outcome_is_rejected(self) -> None:
        sig = persist_signal(self.session, status="executed")
        with self.assertRaises(ValueError):
            record_signal_outcome(self.session, sig, "draw")


if __name__ == "__main__":
    unittest.main()
