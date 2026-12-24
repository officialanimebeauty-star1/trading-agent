# Phase 6 (evaluation + learning loop) and Phase 7 (teacher service)

All numbers come from recorded rows or supplied trade logs. No LLM and no network
in the evaluation layer; the teacher layer is text-only and read-only.

## Phase 6 - `src/olamyad_agent/evaluation/`

- `evaluator.py` - builds `TradeRecord`s from closed `positions` rows (joined to
  their `signals`/`strategies` and `audit_log` exit reason), equity curve from
  `equity_snapshots`, exposure from snapshot times with an open position, and the
  full performance report via `backtest.metrics.summarize` (win rate, expectancy,
  expectancy_r, profit factor, drawdown, Sharpe/Sortino, exposure, trade counts).
  Below `min_trades` (default 20) the report is marked `insufficient_data` with a
  note and the sample size. `persist_evaluation` writes an `eval_reports` row.
- `drift.py` - pure rolling drift monitor. The last `window` trades (chronological
  by exit time) are compared with an expectation band from the backtest:
  `expectancy_r` within `expected +/- max(absolute_tolerance, |expected|*relative_tolerance)`
  and `win_rate` within a binomial z-band. Findings are `ok`, `alert` or
  `insufficient_data` (never an alert from a sample below `min_sample` or with no
  baseline).
- `review_queue.py` - the only gate for live strategy parameter changes:
  `propose_change` -> `validate_review_item` (backtest + walk-forward single-point
  grid + out-of-sample report, status `awaiting_approval`) -> `approve_review_item`
  or `reject_review_item`. Approval refuses unvalidated items and, by default,
  failed validation (`allow_failed_validation=True` is an audited override).
  Live params come only from the latest approved item (`live_strategy_params`,
  `get_live_strategy`, `load_live_strategies`); approval creates a new
  `strategies` row version. Every transition writes `audit_log`.
- `weakness.py` - deterministic per `(strategy_id, regime)` bucket breakdown with
  insufficient-data labels and underperformance flags.
- `weekly_review.py` - `run_weekly_review(session, ...)` runs evaluator + drift +
  weakness for the last 7 days, returns a JSON-serialisable summary with sample
  sizes and explicit insufficient-data wording, and persists an `eval_reports`
  row with `report_type = weekly_review`.

DB: `eval_reports` and `strategy_review_queue` tables, migration
`migrations/versions/20261223_0002_evaluation_review.py`.

## Phase 7 - `src/olamyad_agent/teacher/`

- `provider.py` - `LLMClient` protocol (`complete(LLMRequest) -> LLMResponse`) and
  `FakeLLMClient` (records requests, scripted replies).
- `explanation.py` - `explain_signal` templates the fact sheet from stored fields
  (entry zone, stop, targets, RR, confidence status, rationale conditions/values,
  regime), sends only those stored fields in the prompt, and sanitises the model
  narrative so any number not present in the stored record is replaced with
  `[unverified number]` and reported in `warnings`. `explain_rejection` does the
  same for no-setup, filter-blocked, risk-rejected and backtest-rejected records.
- `curriculum.py` - 8 modules beginner -> advanced, lessons, multiple-choice
  quizzes, `grade_quiz` (index, digit string or choice text; pass threshold
  default 0.7), `generate_learning_plan(level, available_minutes_per_week=...)`.
- `chart_review.py` - `review_chart(image_bytes, provider=...)` with a
  `ChartReviewProvider` protocol; refuses non-image, empty, oversized,
  mismatched or non-chart uploads before calling the provider; always returns
  disclaimers; provider refusals/errors become refusal results, not analysis.

The teacher package imports no execution/OMS/database code (asserted by
`tests/test_teacher_read_only.py`).

## Tests

New test files: `test_evaluation_evaluator.py`, `test_evaluation_drift.py`,
`test_evaluation_weakness.py`, `test_review_queue.py`, `test_weekly_review.py`,
`test_teacher_explanation.py`, `test_teacher_curriculum.py`,
`test_teacher_chart_review.py`, `test_teacher_read_only.py`. The migration test
now runs the full migration chain; `test_models.py` expects the two new tables.
