from __future__ import annotations

import unittest
from dataclasses import dataclass
from typing import Sequence

from sqlalchemy import select

from olamyad_agent.backtest.models import BacktestConfig
from olamyad_agent.backtest.walkforward import WalkForwardConfig
from olamyad_agent.data.schemas import Candle, Timeframe
from olamyad_agent.db.models import AuditLog, Strategy as StrategyRow, StrategyReviewItem
from olamyad_agent.evaluation import (
    ReviewGateError,
    ReviewQueueError,
    approve_review_item,
    get_live_strategy,
    list_review_items,
    live_strategy_params,
    load_live_strategies,
    propose_change,
    reject_review_item,
    validate_review_item,
)
from olamyad_agent.risk.models import Direction
from olamyad_agent.strategies.base import BaseStrategy, Setup, StrategyParams
from olamyad_agent.strategies.context import MarketSnapshot
from tests.evaluation_helpers import rising_candles
from tests.support import make_session, make_sqlite_engine

SYMBOL = "BTC/USDT"


@dataclass(frozen=True)
class ReviewTestParams(StrategyParams):
    tp1_rr: float = 2.0
    tp2_rr: float = 4.0
    tp3_rr: float = 6.0
    entry_every: int = 20


class ReviewTestStrategy(BaseStrategy):
    """Enters long every ``entry_every`` bars; stop 2 points below the close."""

    strategy_id = "review_test"
    version = "1.0.0"
    PARAMS_CLS = ReviewTestParams

    def _setup(
        self, candles: Sequence[Candle], snapshot: MarketSnapshot
    ) -> tuple[Setup | None, tuple[str, ...]]:
        step = int(getattr(self.params, "entry_every", 20))
        if snapshot.index < 10 or snapshot.index % step != 10:
            return None, ("not_entry_bar",)
        ref = float(candles[snapshot.index].close)
        stop = ref - 2.0
        return (
            Setup(
                direction=Direction.LONG,
                reference_price=ref,
                entry_low=ref - 0.5,
                entry_high=ref + 0.5,
                stop_loss=stop,
                invalidation="review test invalidation",
                invalidation_price=stop,
                conditions={"review_test_setup": True},
                values={"close": ref},
            ),
            (),
        )


REGISTRY = {"review_test": ReviewTestStrategy}


class TestReviewQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)
        self.candles = rising_candles(320)
        self.wf_config = WalkForwardConfig(
            train_bars=100,
            test_bars=50,
            warmup_bars=20,
            backtest=BacktestConfig(symbol=SYMBOL, timeframe=Timeframe.H1),
        )

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def _validated_item(self, changes=None):
        item = propose_change(
            self.session,
            strategy_name="review_test",
            changes=changes or {"tp2_rr": 5.0},
            rationale="test proposal",
            registry=REGISTRY,
        )
        validate_review_item(
            self.session,
            int(item.id),
            self.candles,
            walkforward=self.wf_config,
            min_trades=2,
            registry=REGISTRY,
        )
        return item

    def test_proposing_does_not_change_live_params(self) -> None:
        live_before = live_strategy_params(self.session, "review_test", registry=REGISTRY)
        self.assertEqual(live_before["tp2_rr"], 4.0)
        item = propose_change(
            self.session,
            strategy_name="review_test",
            changes={"tp2_rr": 5.0},
            rationale="raise second target",
            registry=REGISTRY,
        )
        self.assertEqual(item.status, "proposed")
        self.assertEqual(item.requested_changes, {"tp2_rr": 5.0})
        self.assertEqual(item.proposed_params["tp2_rr"], 5.0)
        self.assertEqual(item.current_params["tp2_rr"], 4.0)
        live_after = live_strategy_params(self.session, "review_test", registry=REGISTRY)
        self.assertEqual(live_after, live_before)
        strategy = get_live_strategy(self.session, "review_test", registry=REGISTRY)
        self.assertEqual(strategy.params.tp2_rr, 4.0)
        self.assertEqual(
            self.session.scalars(select(StrategyRow)).all(), []
        )
        actions = [
            a.action
            for a in self.session.scalars(select(AuditLog)).all()
        ]
        self.assertIn("review_proposed", actions)

    def test_propose_rejects_invalid_and_unknown(self) -> None:
        with self.assertRaises(ReviewQueueError):
            propose_change(
                self.session,
                strategy_name="no_such_strategy",
                changes={"tp2_rr": 5.0},
                registry=REGISTRY,
            )
        with self.assertRaises(ReviewQueueError):
            propose_change(
                self.session,
                strategy_name="review_test",
                changes={"nope": 1},
                registry=REGISTRY,
            )
        # tp1_rr must stay below tp2_rr
        with self.assertRaises(ReviewQueueError):
            propose_change(
                self.session,
                strategy_name="review_test",
                changes={"tp1_rr": 99.0},
                registry=REGISTRY,
            )
        with self.assertRaises(ReviewQueueError):
            propose_change(
                self.session,
                strategy_name="review_test",
                changes={},
                registry=REGISTRY,
            )

    def test_cannot_approve_unvalidated_item(self) -> None:
        item = propose_change(
            self.session,
            strategy_name="review_test",
            changes={"tp2_rr": 5.0},
            registry=REGISTRY,
        )
        with self.assertRaises(ReviewGateError) as ctx:
            approve_review_item(self.session, int(item.id), registry=REGISTRY)
        self.assertIn("awaiting_approval", str(ctx.exception))
        self.assertEqual(
            live_strategy_params(self.session, "review_test", registry=REGISTRY)["tp2_rr"], 4.0
        )

    def test_validate_runs_backtest_walkforward_and_oos_report(self) -> None:
        item = self._validated_item()
        self.assertEqual(item.status, "awaiting_approval")
        self.assertIsNotNone(item.validated_at)
        self.assertGreater(item.backtest_report["trade_count"], 0)
        self.assertIn("metrics", item.backtest_report)
        self.assertIn("folds", item.walk_forward_report)
        self.assertGreater(len(item.walk_forward_report["folds"]), 0)
        oos = item.oos_report
        self.assertEqual(oos["symbol"], SYMBOL)
        self.assertEqual(oos["timeframe"], "1h")
        self.assertGreater(oos["sample_size"], 0)
        self.assertIn("expectancy_r", oos["metrics"])
        self.assertIn("multiple_testing", oos)
        self.assertIn("checks", oos)
        self.assertTrue(oos["passed"], oos["note"])
        self.assertTrue(item.validation["passed"])
        self.assertFalse(item.validation["insufficient_data"])
        self.assertEqual(item.validation["oos_trade_count"], oos["trade_count"])
        # live params still untouched after validation
        self.assertEqual(
            live_strategy_params(self.session, "review_test", registry=REGISTRY)["tp2_rr"], 4.0
        )

    def test_approve_applies_new_strategy_version_and_audits(self) -> None:
        item = self._validated_item()
        approved = approve_review_item(
            self.session, int(item.id), actor="owner", note="looks good", registry=REGISTRY
        )
        self.assertEqual(approved.status, "approved")
        self.assertEqual(approved.decided_by, "owner")
        self.assertEqual(approved.decision_note, "looks good")
        self.assertIsNotNone(approved.decided_at)
        self.assertIsNotNone(approved.applied_strategy_version)

        live = live_strategy_params(self.session, "review_test", registry=REGISTRY)
        self.assertEqual(live["tp2_rr"], 5.0)
        # all other params preserved
        self.assertEqual(live["tp1_rr"], 2.0)
        self.assertEqual(live["entry_every"], 20)
        strategy = get_live_strategy(self.session, "review_test", registry=REGISTRY)
        self.assertEqual(strategy.params.tp2_rr, 5.0)

        rows = self.session.scalars(select(StrategyRow)).all()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].is_active)
        self.assertEqual(rows[0].version, approved.applied_strategy_version)
        self.assertEqual(rows[0].params["tp2_rr"], 5.0)

        audits = self.session.scalars(select(AuditLog)).all()
        actions = [a.action for a in audits]
        self.assertIn("review_approved", actions)
        self.assertIn("strategy_params_applied", actions)
        approval = [a for a in audits if a.action == "review_approved"][0]
        self.assertEqual(approval.actor, "owner")
        self.assertEqual(approval.entity_type, "strategy_review")
        self.assertEqual(approval.entity_id, str(item.id))
        self.assertTrue(approval.payload["validation_passed"])
        self.assertFalse(approval.payload["override_used"])

        # deciding again is refused
        with self.assertRaises(ReviewGateError):
            approve_review_item(self.session, int(item.id), registry=REGISTRY)
        with self.assertRaises(ReviewGateError):
            reject_review_item(self.session, int(item.id), registry=REGISTRY)

    def test_reject_changes_nothing(self) -> None:
        item = self._validated_item(changes={"tp3_rr": 7.0})
        rejected = reject_review_item(
            self.session, int(item.id), actor="owner", note="not enough evidence", registry=REGISTRY
        )
        self.assertEqual(rejected.status, "rejected")
        self.assertEqual(rejected.decided_by, "owner")
        self.assertEqual(
            live_strategy_params(self.session, "review_test", registry=REGISTRY)["tp3_rr"], 6.0
        )
        self.assertEqual(self.session.scalars(select(StrategyRow)).all(), [])
        actions = [a.action for a in self.session.scalars(select(AuditLog)).all()]
        self.assertIn("review_rejected", actions)
        with self.assertRaises(ReviewGateError):
            approve_review_item(self.session, int(item.id), registry=REGISTRY)

    def test_failed_validation_blocks_approval_unless_explicitly_overridden(self) -> None:
        item = propose_change(
            self.session,
            strategy_name="review_test",
            changes={"tp2_rr": 5.0},
            registry=REGISTRY,
        )
        validate_review_item(
            self.session,
            int(item.id),
            self.candles,
            walkforward=self.wf_config,
            min_trades=1000,  # impossible -> insufficient data -> not passed
            registry=REGISTRY,
        )
        self.assertEqual(item.status, "awaiting_approval")
        self.assertFalse(item.validation["passed"])
        self.assertTrue(item.validation["insufficient_data"])
        self.assertTrue(item.oos_report["insufficient_data"])
        self.assertIn("insufficient data", item.oos_report["note"])
        with self.assertRaises(ReviewGateError) as ctx:
            approve_review_item(self.session, int(item.id), registry=REGISTRY)
        self.assertIn("did not pass validation", str(ctx.exception))
        self.assertEqual(
            live_strategy_params(self.session, "review_test", registry=REGISTRY)["tp2_rr"], 4.0
        )

        override = approve_review_item(
            self.session,
            int(item.id),
            actor="owner",
            note="accepted with small sample",
            allow_failed_validation=True,
            registry=REGISTRY,
        )
        self.assertEqual(override.status, "approved")
        approval = [
            a
            for a in self.session.scalars(select(AuditLog)).all()
            if a.action == "review_approved"
        ][0]
        self.assertTrue(approval.payload["override_used"])
        self.assertFalse(approval.payload["validation_passed"])
        self.assertEqual(
            live_strategy_params(self.session, "review_test", registry=REGISTRY)["tp2_rr"], 5.0
        )

    def test_list_review_items_filters(self) -> None:
        item1 = self._validated_item({"tp2_rr": 5.0})
        item2 = propose_change(
            self.session,
            strategy_name="review_test",
            changes={"tp2_rr": 5.5},
            registry=REGISTRY,
        )
        reject_review_item(self.session, int(item2.id), registry=REGISTRY)
        awaiting = list_review_items(self.session, status="awaiting_approval")
        self.assertEqual([int(i.id) for i in awaiting], [int(item1.id)])
        rejected = list_review_items(self.session, status="rejected")
        self.assertEqual([int(i.id) for i in rejected], [int(item2.id)])
        self.assertEqual(len(list_review_items(self.session)), 2)
        self.assertEqual(
            len(list_review_items(self.session, strategy_name="other")), 0
        )

    def test_load_live_strategies_defaults_without_approval(self) -> None:
        strategies = load_live_strategies(self.session, ["review_test"], registry=REGISTRY)
        self.assertEqual(len(strategies), 1)
        self.assertEqual(strategies[0].params.tp2_rr, 4.0)
        # persisted item rows still exist but only approved ones alter params
        self._validated_item({"tp2_rr": 5.0})
        again = load_live_strategies(self.session, ["review_test"], registry=REGISTRY)[0]
        self.assertEqual(again.params.tp2_rr, 4.0)

    def test_validate_refuses_decided_items(self) -> None:
        item = self._validated_item()
        reject_review_item(self.session, int(item.id), registry=REGISTRY)
        with self.assertRaises(ReviewGateError):
            validate_review_item(
                self.session,
                int(item.id),
                self.candles,
                walkforward=self.wf_config,
                min_trades=2,
                registry=REGISTRY,
            )
        self.assertEqual(len(self.session.scalars(select(StrategyReviewItem)).all()), 1)


if __name__ == "__main__":
    unittest.main()
