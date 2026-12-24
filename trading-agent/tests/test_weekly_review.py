from __future__ import annotations

import json
import unittest
from datetime import timedelta

from sqlalchemy import select

from olamyad_agent.db.models import EvalReport
from olamyad_agent.evaluation import run_weekly_review, weekly_review_to_json
from tests.backtest_helpers import T0
from tests.evaluation_helpers import add_closed_position, add_equity
from tests.support import make_session, make_sqlite_engine

NOW = T0 + timedelta(days=8)


class TestWeeklyReview(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = make_sqlite_engine()
        self.session = make_session(self.engine)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def _add_baseline(self, strategy_name: str, metrics: dict) -> EvalReport:
        row = EvalReport(
            report_type="backtest",
            strategy_name=strategy_name,
            symbol="BTC/USDT",
            window_start=T0,
            window_end=T0 + timedelta(days=1),
            trade_count=100,
            sample_size=100,
            insufficient_data=False,
            metrics=metrics,
            payload={"note": "baseline"},
            created_at=T0,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def _add_trades(self, count: int, *, strategy_name: str, pnl: float, regime: str) -> None:
        for i in range(count):
            opened = NOW - timedelta(days=5) + timedelta(hours=i)
            add_closed_position(
                self.session,
                strategy_name=strategy_name,
                regime=regime,
                opened_at=opened,
                closed_at=opened + timedelta(hours=1),
                realized_pnl=pnl,
                exit_price=104.0 if pnl >= 0 else 96.0,
                exit_reason="tp1" if pnl >= 0 else "stop",
            )

    def test_weekly_review_runs_evaluator_drift_and_weakness_with_enough_data(self) -> None:
        self._add_baseline(
            "trend_pullback", {"expectancy_r": 0.2, "win_rate": 0.5}
        )
        self._add_trades(25, strategy_name="trend_pullback", pnl=40.0, regime="trending_up")
        self._add_trades(20, strategy_name="range_fade", pnl=-30.0, regime="ranging")
        for i in range(30):
            add_equity(
                self.session,
                ts=NOW - timedelta(days=3) + timedelta(hours=i),
                equity=10_000.0 + i * 5.0,
            )
        self.session.commit()

        summary = run_weekly_review(self.session, now=NOW, min_trades=20, rolling_window=50)
        self.assertEqual(summary["report_type"], "weekly_review")
        self.assertEqual(summary["window"]["days"], 7)
        self.assertFalse(summary["insufficient_data"])
        self.assertEqual(summary["sample_sizes"]["trades"], 45)
        self.assertEqual(summary["sample_sizes"]["signals"], 45)
        self.assertEqual(summary["sample_sizes"]["closed_positions"], 45)
        self.assertEqual(summary["sample_sizes"]["equity_points"], 30)
        self.assertEqual(summary["evaluation"]["trade_count"], 45)

        # per-strategy evaluation present
        self.assertIn("trend_pullback", summary["by_strategy"])
        self.assertIn("range_fade", summary["by_strategy"])
        self.assertEqual(summary["by_strategy"]["trend_pullback"]["trade_count"], 25)

        # drift: trend_pullback live expectancy_r 2.0 vs baseline 0.2 -> alert
        trend_drift = summary["drift"]["trend_pullback"]
        self.assertEqual(trend_drift["level"], "alert")
        self.assertTrue(trend_drift["is_alert"])
        self.assertTrue(summary["flagged"]["drift_alerts"])
        self.assertTrue(
            any(a["strategy_id"] == "trend_pullback" for a in summary["flagged"]["drift_alerts"])
        )
        # range_fade has no baseline -> insufficient data, never a silent "ok"
        self.assertEqual(summary["drift"]["range_fade"]["level"], "insufficient_data")

        # weakness: range_fade in ranging is flagged, trend_pullback in trending_up is healthy
        weak = summary["weakness"]["buckets"]
        by_key = {(b["strategy_id"], b["regime"]): b for b in weak}
        self.assertTrue(by_key[("range_fade", "ranging")]["underperforming"])
        self.assertFalse(by_key[("trend_pullback", "trending_up")]["underperforming"])
        self.assertEqual(len(summary["flagged"]["weak_buckets"]), 1)
        self.assertTrue(summary["actions"])
        self.assertTrue(any("drift alert" in a for a in summary["actions"]))
        self.assertTrue(any("weakness" in a for a in summary["actions"]))

        # persisted weekly review row
        rows = self.session.scalars(select(EvalReport)).all()
        weekly = [r for r in rows if r.report_type == "weekly_review"]
        self.assertEqual(len(weekly), 1)
        self.assertEqual(weekly[0].report_type, "weekly_review")
        self.assertEqual(weekly[0].trade_count, 45)
        self.assertFalse(weekly[0].insufficient_data)
        self.assertEqual(weekly[0].payload["report_type"], "weekly_review")
        self.assertEqual(summary["report_id"], int(weekly[0].id))

        text = weekly_review_to_json(summary)
        parsed = json.loads(text)
        self.assertEqual(parsed["report_type"], "weekly_review")
        self.assertEqual(parsed["sample_sizes"]["trades"], 45)

    def test_weekly_review_small_sample_says_insufficient_data(self) -> None:
        self._add_trades(2, strategy_name="trend_pullback", pnl=40.0, regime="trending_up")
        self.session.commit()

        summary = run_weekly_review(
            self.session, now=NOW, min_trades=20, expected_by_strategy={"trend_pullback": {"expectancy_r": 0.5}}
        )
        self.assertTrue(summary["insufficient_data"])
        self.assertEqual(summary["sample_sizes"]["trades"], 2)
        self.assertEqual(summary["min_sample"], 20)
        self.assertTrue(any("insufficient data" in n for n in summary["notes"]))
        drift = summary["drift"]["trend_pullback"]
        self.assertEqual(drift["level"], "insufficient_data")
        self.assertEqual(drift["sample_size"], 2)
        self.assertTrue(drift["findings"][0]["message"].startswith("insufficient data"))
        buckets = summary["weakness"]["buckets"]
        self.assertEqual(len(buckets), 1)
        self.assertTrue(buckets[0]["insufficient_data"])
        self.assertFalse(buckets[0]["underperforming"])
        self.assertEqual(buckets[0]["reasons"], ["insufficient_data"])
        self.assertIn("insufficient data", buckets[0]["note"])
        self.assertEqual(summary["flagged"]["drift_alerts"], [])
        self.assertEqual(summary["flagged"]["weak_buckets"], [])

        row = self.session.scalars(
            select(EvalReport).where(EvalReport.report_type == "weekly_review")
        ).one()
        self.assertTrue(row.insufficient_data)
        self.assertEqual(row.sample_size, 2)
        self.assertIn("insufficient data", weekly_review_to_json(summary))

    def test_weekly_review_window_excludes_old_trades_and_handles_empty(self) -> None:
        add_closed_position(
            self.session,
            opened_at=T0,
            closed_at=T0 + timedelta(hours=1),
            realized_pnl=40.0,
        )
        self.session.commit()
        summary = run_weekly_review(self.session, now=NOW, min_trades=1)
        self.assertEqual(summary["sample_sizes"]["trades"], 0)
        self.assertEqual(summary["weakness"]["buckets"], [])
        self.assertEqual(summary["drift"], {})
        self.assertTrue(summary["insufficient_data"])
        self.assertTrue(any("insufficient data" in n for n in summary["notes"]))
        self.assertIn("report_id", summary)

    def test_weekly_review_can_skip_persistence(self) -> None:
        self._add_trades(1, strategy_name="trend_pullback", pnl=-10.0, regime="ranging")
        self.session.commit()
        summary = run_weekly_review(self.session, now=NOW, min_trades=1, persist=False)
        self.assertNotIn("report_id", summary)
        rows = self.session.scalars(select(EvalReport)).all()
        self.assertEqual(rows, [])
        with self.assertRaises(ValueError):
            run_weekly_review(self.session, now=NOW, period_days=0)


if __name__ == "__main__":
    unittest.main()
