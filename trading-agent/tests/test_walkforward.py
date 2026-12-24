from __future__ import annotations

import json
import unittest

from olamyad_agent.backtest import (
    BacktestConfig,
    ParameterGrid,
    WalkForwardConfig,
    make_folds,
    run_backtest,
    run_walk_forward,
)
from olamyad_agent.backtest.walkforward import label_for, multiple_testing_note
from olamyad_agent.data.normalization import normalize_rows
from olamyad_agent.data.schemas import Timeframe
from olamyad_agent.strategies import BreakoutVolumeStrategy, TrendPullbackStrategy
from tests.support import FIXTURES


def _fixture_candles():
    data = json.loads((FIXTURES / "phase2_candles_1h.json").read_text())
    return normalize_rows(data["rows"])


GRID_SPACE = {"breakout_lookback": [10, 20], "volume_mult": [1.2, 1.5]}


def _wf_config(**overrides) -> WalkForwardConfig:
    base = dict(
        train_bars=120,
        test_bars=60,
        warmup_bars=60,
        selection_metric="net_pnl",
        min_train_trades=1,
        backtest=BacktestConfig(symbol="ETH/USDT", timeframe=Timeframe.H1),
    )
    base.update(overrides)
    return WalkForwardConfig(**base)


class TestParameterGrid(unittest.TestCase):
    def test_expand_is_deterministic_cartesian_product(self) -> None:
        grid = ParameterGrid({"a": [1, 2], "b": ["x", "y"]})
        self.assertEqual(len(grid), 4)
        combos = grid.expand()
        self.assertEqual(
            combos,
            [
                {"a": 1, "b": "x"},
                {"a": 1, "b": "y"},
                {"a": 2, "b": "x"},
                {"a": 2, "b": "y"},
            ],
        )
        self.assertEqual(grid.expand(), combos)
        self.assertEqual(grid.labels()[0], "a=1,b=x")

    def test_neighbours_differ_in_one_dimension(self) -> None:
        grid = ParameterGrid({"a": [1, 2], "b": ["x", "y", "z"]})
        self.assertEqual(
            grid.neighbours({"a": 1, "b": "y"}),
            [{"a": 2, "b": "y"}, {"a": 1, "b": "x"}, {"a": 1, "b": "z"}],
        )
        self.assertEqual(grid.neighbours({"a": 2, "b": "x"}), [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}])
        self.assertEqual(ParameterGrid({"a": [1]}).neighbours({"a": 1}), [])

    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            ParameterGrid({})
        with self.assertRaises(ValueError):
            ParameterGrid({"a": []})
        self.assertEqual(label_for({"b": 2, "a": 1}), "a=1,b=2")


class TestFolds(unittest.TestCase):
    def test_make_folds_boundaries(self) -> None:
        cfg = _wf_config()
        folds = make_folds(260, cfg)
        self.assertEqual(len(folds), 2)
        self.assertEqual((folds[0].train_start, folds[0].train_end, folds[0].test_start, folds[0].test_end),
                         (0, 120, 120, 180))
        self.assertEqual((folds[1].train_start, folds[1].train_end, folds[1].test_start, folds[1].test_end),
                         (60, 180, 180, 240))
        self.assertEqual([f.index for f in folds], [0, 1])
        # exact fit: 180 bars -> one fold, no partial window
        self.assertEqual(len(make_folds(180, cfg)), 1)
        self.assertEqual(make_folds(179, cfg), [])

    def test_explicit_step(self) -> None:
        cfg = _wf_config(step_bars=90)
        folds = make_folds(300, cfg)
        self.assertEqual([(f.train_start, f.test_end) for f in folds], [(0, 180), (90, 270)])
        self.assertEqual(cfg.effective_step, 90)

    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            _wf_config(train_bars=0)
        with self.assertRaises(ValueError):
            _wf_config(step_bars=30)  # < test_bars -> overlapping out-of-sample windows
        with self.assertRaises(ValueError):
            _wf_config(warmup_bars=-1)
        with self.assertRaises(ValueError):
            _wf_config(selection_metric="sharpe_of_vibes")
        with self.assertRaises(ValueError):
            _wf_config(min_train_trades=-1)
        candles = _fixture_candles()
        with self.assertRaises(ValueError):
            run_walk_forward(
                candles[:100],
                BreakoutVolumeStrategy(),
                ParameterGrid(GRID_SPACE),
                _wf_config(),
            )


class TestWalkForwardSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.candles = _fixture_candles()
        cls.strategy = BreakoutVolumeStrategy()
        cls.grid = ParameterGrid(GRID_SPACE)
        cls.config = _wf_config()
        cls.report = run_walk_forward(cls.candles, cls.strategy, cls.grid, cls.config)

    def test_report_structure(self) -> None:
        report = self.report
        self.assertEqual(report.strategy_id, "breakout_volume")
        self.assertEqual(report.strategy_version, BreakoutVolumeStrategy.version)
        self.assertEqual(report.symbol, "ETH/USDT")
        self.assertEqual(report.timeframe, Timeframe.H1)
        self.assertEqual(report.grid_size, 4)
        self.assertEqual(len(report.folds), 2)
        self.assertEqual(len(report.grid_labels), 4)
        self.assertEqual(report.periods_per_year, 365.0 * 24.0)

    def test_each_fold_chose_from_the_grid_on_train_only(self) -> None:
        for fold in self.report.folds:
            self.assertIn(fold.chosen_label, self.report.grid_labels)
            self.assertEqual(set(fold.train_scores), set(self.report.grid_labels))
            self.assertEqual(set(fold.sensitivity), set(self.report.grid_labels))
            self.assertTrue(fold.eligible)
            self.assertFalse(fold.fallback_used)
            # recompute the train scores independently and check the selection rule
            best_label = None
            best_score = None
            train_start, train_end = fold.train_range
            slice_start = max(0, train_start - self.config.warmup_bars)
            window = self.candles[slice_start:train_end]
            for combo in self.grid.expand():
                strategy = self.strategy.with_params(**combo)
                result = run_backtest(
                    window,
                    strategy,
                    self.config.backtest,
                    start_index=train_start - slice_start,
                    end_index=len(window),
                )
                score = result.performance(periods_per_year=report_periods(self.config)).net_pnl
                if len(result.trades) < self.config.min_train_trades:
                    score = None
                label = label_for(combo)
                self.assertAlmostEqual(fold.train_scores[label], score, places=9)
                if score is not None and (best_score is None or score > best_score):
                    best_label = label
                    best_score = score
            self.assertEqual(fold.chosen_label, best_label)

    def test_test_metrics_match_a_direct_backtest_of_chosen_params(self) -> None:
        for fold in self.report.folds:
            test_start, test_end = fold.test_range
            slice_start = max(0, test_start - self.config.warmup_bars)
            window = self.candles[slice_start:test_end]
            strategy = self.strategy.with_params(**fold.chosen_params)
            direct = run_backtest(
                window,
                strategy,
                self.config.backtest,
                start_index=test_start - slice_start,
                end_index=len(window),
            )
            self.assertAlmostEqual(
                fold.test_metrics["net_pnl"], direct.performance(periods_per_year=report_periods(self.config)).net_pnl
            )
            self.assertEqual(len(fold.test_trades), len(direct.trades))
            for a, b in zip(fold.test_trades, direct.trades):
                self.assertEqual(a.to_dict(), b.to_dict())

    def test_oos_aggregation(self) -> None:
        report = self.report
        expected_trades = [t for fold in report.folds for t in fold.test_trades]
        self.assertEqual(len(report.oos_trades), len(expected_trades))
        self.assertEqual(report.oos_metrics["trade_count"], len(report.oos_trades))
        self.assertAlmostEqual(
            report.oos_metrics["net_pnl"], sum(t.net_pnl for t in report.oos_trades), places=9
        )
        total_test_bars = sum(f.test_bars for f in report.folds)
        self.assertEqual(total_test_bars, 120)
        self.assertEqual(len(report.oos_equity), total_test_bars)
        self.assertGreater(report.oos_equity[0], 0)

    def test_sensitivity_grid_and_neighbours(self) -> None:
        report = self.report
        self.assertEqual(set(report.sensitivity_summary), set(report.grid_labels))
        for label, summary in report.sensitivity_summary.items():
            self.assertEqual(summary["folds"], 2)
            self.assertLessEqual(summary["positive_test_folds"], 2)
            self.assertIsNotNone(summary)  # sanity
        for fold in report.folds:
            self.assertEqual(len(fold.neighbor_labels), 2)
            self.assertIsNotNone(fold.neighbor_positive_ratio)
            assert fold.neighbor_positive_ratio is not None
            self.assertGreaterEqual(fold.neighbor_positive_ratio, 0.0)
            self.assertLessEqual(fold.neighbor_positive_ratio, 1.0)
            for label in fold.neighbor_labels:
                self.assertIn(label, fold.sensitivity)
                self.assertIn(label, report.grid_labels)
                # neighbours differ from chosen in exactly one parameter
                chosen = dict(pair.split("=") for pair in fold.chosen_label.split(","))
                other = dict(pair.split("=") for pair in label.split(","))
                self.assertEqual(len([k for k in chosen if chosen[k] != other[k]]), 1)

    def test_multiple_testing_section(self) -> None:
        mt = self.report.multiple_testing
        self.assertEqual(mt["grid_size"], 4)
        self.assertEqual(mt["folds"], 2)
        self.assertEqual(mt["train_evaluations"], 8)
        self.assertEqual(mt["oos_trades"], len(self.report.oos_trades))
        self.assertIn("deflated Sharpe", mt["note"])
        self.assertIn("out-of-sample", mt["note"])
        if mt["deflated_sharpe"] is not None:
            self.assertGreaterEqual(mt["deflated_sharpe"], 0.0)
            self.assertLessEqual(mt["deflated_sharpe"], 1.0)

    def test_report_is_json_serializable_and_deterministic(self) -> None:
        payload = self.report.to_dict()
        json.dumps(payload)
        again = run_walk_forward(self.candles, self.strategy, self.grid, self.config)
        self.assertEqual(self.report.to_dict(), again.to_dict())

    def test_note_text(self) -> None:
        note = multiple_testing_note(grid_size=6, folds=3, oos_trades=12, dsr=0.42)
        self.assertEqual(note["train_evaluations"], 18)
        self.assertIn("18 in-sample evaluations", note["note"])
        self.assertIn("below 0.95", note["note"])
        high = multiple_testing_note(grid_size=6, folds=3, oos_trades=12, dsr=0.97)
        self.assertIn("at or above 0.95", high["note"])
        undefined = multiple_testing_note(grid_size=6, folds=3, oos_trades=0, dsr=None)
        self.assertIn("undefined", undefined["note"])


class TestSelectionIsolation(unittest.TestCase):
    """The chosen parameters of a fold must depend only on that fold's train bars."""

    def test_changing_test_window_bars_does_not_change_that_folds_choice(self) -> None:
        candles = _fixture_candles()
        config = _wf_config()
        grid = ParameterGrid(GRID_SPACE)
        strategy = BreakoutVolumeStrategy()
        baseline = run_walk_forward(candles, strategy, grid, config)
        # Replace bars 120..179 (fold 0's test window; fold 1's train window only)
        # with a different price path and heavy volume.
        modified = list(candles)
        for i in range(120, 180):
            bar = candles[i]
            factor = 1.15 + 0.002 * (i - 120)
            modified[i] = type(bar)(
                ts=bar.ts,
                open=bar.open * factor,
                high=bar.high * factor,
                low=bar.low * factor,
                close=bar.close * factor,
                volume=bar.volume * 5.0,
            )
        altered = run_walk_forward(modified, strategy, grid, config)
        self.assertEqual(baseline.folds[0].chosen_label, altered.folds[0].chosen_label)
        self.assertEqual(baseline.folds[0].train_scores, altered.folds[0].train_scores)
        # the test window of fold 0 did change the out-of-sample result
        self.assertNotEqual(baseline.folds[0].test_metrics, altered.folds[0].test_metrics)

    def test_train_scores_identical_between_runs(self) -> None:
        candles = _fixture_candles()
        config = _wf_config(selection_metric="expectancy_r")
        grid = ParameterGrid(GRID_SPACE)
        report = run_walk_forward(candles, BreakoutVolumeStrategy(), grid, config)
        for fold in report.folds:
            self.assertIn(fold.chosen_label, report.grid_labels)
            scores = [s for s in fold.train_scores.values() if s is not None]
            if scores:
                self.assertAlmostEqual(fold.train_scores[fold.chosen_label], max(scores), places=9)

    def test_min_train_trades_fallback_is_flagged(self) -> None:
        candles = _fixture_candles()
        config = _wf_config(min_train_trades=10_000)
        report = run_walk_forward(candles, BreakoutVolumeStrategy(), ParameterGrid(GRID_SPACE), config)
        for fold in report.folds:
            self.assertFalse(fold.eligible)
            self.assertTrue(fold.fallback_used)
            self.assertIn(fold.chosen_label, report.grid_labels)

    def test_trend_pullback_walk_forward_smoke(self) -> None:
        candles = _fixture_candles()
        grid = ParameterGrid({"ema_trend": [None], "ema_fast": [8, 13], "rsi_long_min": [35.0, 45.0]})
        config = _wf_config(min_train_trades=0)
        report = run_walk_forward(candles, TrendPullbackStrategy(), grid, config)
        self.assertEqual(report.grid_size, 4)
        self.assertEqual(len(report.folds), 2)
        self.assertIn("multiple_testing", report.to_dict())
        json.dumps(report.to_dict())


def report_periods(config: WalkForwardConfig) -> float:
    return config.periods_per_year or 365.0 * 24.0


if __name__ == "__main__":
    unittest.main()
