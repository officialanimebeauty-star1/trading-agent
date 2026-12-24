from __future__ import annotations

import dataclasses
import json
import unittest
from datetime import timezone

from sqlalchemy import select

from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Timeframe
from olamyad_agent.data.storage import upsert_candles
from olamyad_agent.db.models import AuditLog, Feature, Signal as SignalRow, Strategy
from olamyad_agent.market.features import (
    build_feature_snapshot,
    store_feature_snapshot,
)
from olamyad_agent.signals import (
    MissingFeatureSnapshotError,
    SignalEngine,
    StoredFeatureView,
    build_stored_snapshot,
    evaluate_bar_close,
    feature_inputs_hash,
    hash_feature_inputs,
    setup_bucket,
    strategy_version_int,
)
from olamyad_agent.signals.confidence import estimate_confidence
from olamyad_agent.signals.models import Outcome, OutcomeRecord
from olamyad_agent.strategies import BreakoutVolumeStrategy, MarketSeries, TrendPullbackStrategy
from tests.backtest_helpers import T0
from tests.signal_helpers import make_scripted_decision
from tests.support import FIXTURES, make_session

VENUE = "olymptrade"
SYMBOL = "ETH/USDT"
TF = "1h"


def _fixture_candles():
    data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
    return normalize_rows(data["rows"])


def store_fixture(session, *, n_candles: int = 26, n_features: int = 25) -> list:
    candles = _fixture_candles()
    upsert_candles(session, VENUE, SYMBOL, Timeframe.H1, candles[:n_candles])
    for i in range(n_features):
        snap = build_feature_snapshot(
            VENUE, SYMBOL, Timeframe.H1, candles[:n_features], index=i
        )
        store_feature_snapshot(session, snap)
    session.commit()
    return candles


class TestVersionAndStrategyRows(unittest.TestCase):
    def test_strategy_version_int_is_stable_and_distinct(self) -> None:
        self.assertEqual(strategy_version_int("1.0.0"), 1_000_000)
        self.assertEqual(strategy_version_int("1.1.0"), 1_001_000)
        self.assertEqual(strategy_version_int("2.0.0"), 2_000_000)
        self.assertEqual(strategy_version_int("1.0"), 1_000_000)
        self.assertEqual(strategy_version_int("test-1"), strategy_version_int("test-1"))
        self.assertGreater(strategy_version_int("test-1"), 0)
        self.assertNotEqual(strategy_version_int("test-1"), strategy_version_int("test-2"))
        with self.assertRaises(ValueError):
            strategy_version_int("")

    def test_ingest_creates_strategy_row_once(self) -> None:
        session = make_session()
        engine = SignalEngine()
        engine.ingest_decision(session, make_scripted_decision(index=0))
        engine.ingest_decision(session, make_scripted_decision(index=1))
        rows = session.scalars(select(Strategy)).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].name, "scripted")
        self.assertIn("BTC/USDT", rows[0].symbols)
        session.close()


class TestIngestSignal(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()
        self.engine = SignalEngine()

    def tearDown(self) -> None:
        self.session.close()

    def test_ingest_persists_full_signal_with_insufficient_confidence(self) -> None:
        decision = make_scripted_decision(index=0)
        result = self.engine.ingest_decision(
            self.session,
            decision,
            feature_snapshot_version="v1",
            feature_inputs_hash="abc123",
            regime="trending_up",
        )
        self.assertEqual(result.status, "created")
        self.assertTrue(result.is_new)
        sig = result.signal
        cand = decision.candidate
        self.assertIsNotNone(cand)
        self.assertEqual(sig.status, "active")
        self.assertEqual(sig.symbol, "BTC/USDT")
        self.assertEqual(sig.timeframe, "1h")
        self.assertEqual(sig.direction, "long")
        self.assertEqual(sig.strategy_version, strategy_version_int('test-1'))
        self.assertEqual(sig.entry_zone_low, cand.entry_low)
        self.assertEqual(sig.entry_zone_high, cand.entry_high)
        self.assertIsNone(sig.entry_price)
        self.assertAlmostEqual(sig.stop_loss, cand.stop_loss)
        self.assertAlmostEqual(sig.tp1, cand.take_profit_1)
        self.assertAlmostEqual(sig.tp2, cand.take_profit_2)
        self.assertAlmostEqual(sig.tp3, cand.take_profit_3)
        self.assertAlmostEqual(sig.rr, cand.rr)
        self.assertAlmostEqual(sig.rr, 2.0)
        self.assertAlmostEqual(sig.invalidation, cand.invalidation_price)
        expires = sig.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        self.assertEqual(expires, cand.expires_at)

        # confidence only shown when sample size is sufficient
        self.assertIsNone(sig.confidence)
        self.assertEqual(sig.confidence_sample_size, 0)
        rationale = sig.rationale
        self.assertTrue(rationale["insufficient_data"])
        self.assertEqual(rationale["confidence"]["status"], "insufficient_data")
        self.assertIsNone(rationale["confidence"]["confidence"])
        self.assertEqual(rationale["feature_snapshot_version"], "v1")
        self.assertEqual(rationale["feature_inputs_hash"], "abc123")
        self.assertEqual(rationale["setup_bucket"], "scripted|long|1h|trending_up")
        self.assertTrue(rationale["conditions"]["scripted"])
        self.assertEqual(rationale["strategy_version"], "test-1")
        self.assertEqual(rationale["rr"], 2.0)

        actions = [
            a.action
            for a in self.session.scalars(
                select(AuditLog).where(AuditLog.entity_id == str(sig.id))
            ).all()
        ]
        self.assertEqual(actions, ["signal_active"])
        # decision time is the signal's creation time
        created = sig.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        self.assertEqual(created, cand.decision_time)

    def test_sufficient_confidence_is_stored_with_sample_size(self) -> None:
        bucket = setup_bucket("scripted", "long", "1h", "trending_up")
        outcomes = [
            OutcomeRecord("scripted", bucket, Outcome.WIN),
            OutcomeRecord("scripted", bucket, Outcome.WIN),
            OutcomeRecord("scripted", bucket, Outcome.WIN),
            OutcomeRecord("scripted", bucket, Outcome.LOSS),
        ]
        est = estimate_confidence(outcomes, "scripted", bucket, min_sample=4)
        result = self.engine.ingest_decision(
            self.session,
            make_scripted_decision(index=0),
            regime="trending_up",
            confidence=est,
        )
        sig = result.signal
        self.assertAlmostEqual(sig.confidence, 0.75)
        self.assertEqual(sig.confidence_sample_size, 4)
        self.assertFalse(sig.rationale["insufficient_data"])
        self.assertEqual(sig.rationale["confidence"]["status"], "sufficient")
        self.assertAlmostEqual(sig.rationale["confidence"]["confidence"], 0.75)

    def test_no_setup_decision_creates_nothing(self) -> None:
        # ScriptedStrategy with no entry at this index
        from tests.backtest_helpers import EntrySpec, ScriptedStrategy, make_candles, make_snapshot, make_structure

        candles = make_candles([(100.0, 101.0, 99.0, 100.0)])
        snapshot = make_snapshot(0, T0, {}, make_structure(0))
        decision = ScriptedStrategy([EntrySpec(index=5)]).evaluate(candles, snapshot)
        result = self.engine.ingest_decision(self.session, decision)
        self.assertEqual(result.status, "no_signal")
        self.assertEqual(result.reason, "no_setup")
        self.assertEqual(self.session.scalars(select(SignalRow)).all(), [])

    def test_already_expired_candidate_is_skipped(self) -> None:
        decision = make_scripted_decision(index=0)
        cand = decision.candidate
        expired = dataclasses.replace(cand, expires_at=cand.decision_time)
        decision2 = dataclasses.replace(decision, candidate=expired)
        result = self.engine.ingest_decision(self.session, decision2)
        self.assertEqual(result.status, "skipped_expired")
        self.assertEqual(self.session.scalars(select(SignalRow)).all(), [])


class TestStoredEvaluation(unittest.TestCase):
    def setUp(self) -> None:
        self.session = make_session()

    def tearDown(self) -> None:
        self.session.close()

    def test_evaluate_bar_close_matches_direct_strategy_decision(self) -> None:
        candles = store_fixture(self.session)
        stored = evaluate_bar_close(
            self.session,
            VENUE,
            SYMBOL,
            TF,
            BreakoutVolumeStrategy(),
            bar_index=24,
        )
        series = MarketSeries(candles[:25], SYMBOL, "1h")
        direct = BreakoutVolumeStrategy().evaluate(candles[:25], series.snapshot(24))
        self.assertIsNotNone(stored.decision.candidate)
        self.assertIsNotNone(direct.candidate)
        sc, dc = stored.decision.candidate, direct.candidate
        self.assertEqual(sc.direction, dc.direction)
        self.assertEqual(sc.bar_index, dc.bar_index)
        self.assertEqual(sc.decision_time, dc.decision_time)
        self.assertEqual(sc.conditions if hasattr(sc, "conditions") else None, None)
        self.assertAlmostEqual(sc.reference_price, dc.reference_price, places=4)
        self.assertAlmostEqual(sc.stop_loss, dc.stop_loss, places=4)
        self.assertAlmostEqual(sc.take_profit_1, dc.take_profit_1, places=4)
        self.assertAlmostEqual(sc.entry_low, dc.entry_low, places=4)
        self.assertEqual(stored.feature_snapshot.feature_set_version, "v1")
        self.assertEqual(
            stored.feature_inputs_hash,
            hash_feature_inputs(stored.feature_snapshot.inputs),
        )
        self.assertEqual(len(stored.feature_inputs_hash), 64)

    def test_on_bar_close_creates_signal_with_feature_provenance(self) -> None:
        store_fixture(self.session)
        engine = SignalEngine()
        result = engine.on_bar_close(
            self.session, VENUE, SYMBOL, TF, BreakoutVolumeStrategy(), bar_index=24
        )
        self.assertEqual(result.ingest.status, "created")
        sig = result.ingest.signal
        self.assertEqual(sig.status, "active")
        rationale = sig.rationale
        self.assertEqual(rationale["feature_snapshot_version"], "v1")
        self.assertEqual(rationale["feature_inputs_hash"], result.evaluation.feature_inputs_hash)
        self.assertIn("breakout_volume|long|1h|", rationale["setup_bucket"])
        self.assertEqual(rationale["conditions"]["volume_confirmed"], True)
        self.assertAlmostEqual(sig.rr, result.ingest.signal.rationale["rr"])
        self.assertIsNone(sig.confidence)
        self.assertTrue(rationale["insufficient_data"])

    def test_on_bar_close_uses_supplied_outcomes_for_confidence(self) -> None:
        store_fixture(self.session)
        engine = SignalEngine(min_sample=2)
        ev = evaluate_bar_close(
            self.session, VENUE, SYMBOL, TF, BreakoutVolumeStrategy(), bar_index=24
        )
        regime = ev.snapshot.structure.regime.value
        bucket = setup_bucket("breakout_volume", "long", "1h", regime)
        outcomes = [
            OutcomeRecord("breakout_volume", bucket, Outcome.WIN),
            OutcomeRecord("breakout_volume", bucket, Outcome.WIN),
            OutcomeRecord("breakout_volume", bucket, Outcome.LOSS),
        ]
        result = engine.on_bar_close(
            self.session,
            VENUE,
            SYMBOL,
            TF,
            BreakoutVolumeStrategy(),
            bar_index=24,
            outcomes=outcomes,
        )
        sig = result.ingest.signal
        self.assertAlmostEqual(sig.confidence, 2 / 3)
        self.assertEqual(sig.confidence_sample_size, 3)
        self.assertFalse(sig.rationale["insufficient_data"])

    def test_stored_feature_values_are_actually_read(self) -> None:
        store_fixture(self.session)
        row = self.session.scalars(
            select(Feature).where(
                Feature.venue == VENUE,
                Feature.symbol == SYMBOL,
                Feature.timeframe == TF,
                Feature.feature_set_version == "v1",
            ).order_by(Feature.ts.asc())
        ).all()[24]
        values = dict(row.values)
        values["volume_sma_20"] = 1_000_000_000.0
        row.values = values
        self.session.commit()

        ev = evaluate_bar_close(
            self.session, VENUE, SYMBOL, TF, BreakoutVolumeStrategy(), bar_index=24
        )
        self.assertIsNone(ev.decision.candidate)
        self.assertIn("volume_below_threshold", ev.decision.reasons)

    def test_stored_feature_view_resolves_lagged_keys(self) -> None:
        store_fixture(self.session)
        snapshot, feature_snapshot, candles = build_stored_snapshot(
            self.session, VENUE, SYMBOL, TF, bar_index=24
        )
        from olamyad_agent.market.features import load_feature_snapshots

        snaps = load_feature_snapshots(self.session, VENUE, SYMBOL, TF)
        by_ts = {s.ts: s for s in snaps}
        view = StoredFeatureView(feature_snapshot, by_ts, candles, 24)
        self.assertEqual(view["close"], feature_snapshot.values["close"])
        self.assertEqual(view["rsi_14@1"], snaps[23].values["rsi_14"])
        self.assertIsNone(view["rsi_14@30"])
        with self.assertRaises(KeyError):
            view["does_not_exist"]
        # strategy can be evaluated on the stored view (no exception)
        decision = TrendPullbackStrategy().evaluate(candles, snapshot)
        self.assertIsNotNone(decision)

    def test_missing_feature_snapshot_raises(self) -> None:
        candles = _fixture_candles()
        upsert_candles(self.session, VENUE, SYMBOL, Timeframe.H1, candles[:25])
        self.session.commit()
        with self.assertRaises(MissingFeatureSnapshotError):
            evaluate_bar_close(
                self.session, VENUE, SYMBOL, TF, BreakoutVolumeStrategy(), bar_index=24
            )

    def test_no_signal_bar_returns_no_signal(self) -> None:
        store_fixture(self.session)
        engine = SignalEngine()
        result = engine.on_bar_close(
            self.session, VENUE, SYMBOL, TF, BreakoutVolumeStrategy(), bar_index=5
        )
        self.assertEqual(result.ingest.status, "no_signal")
        self.assertEqual(self.session.scalars(select(SignalRow)).all(), [])


if __name__ == "__main__":
    unittest.main()
