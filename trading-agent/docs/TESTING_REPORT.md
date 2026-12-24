# Testing and performance report

Status: Phase 8, generated 2026-12-23 from an actual run of
`python3 scripts/report.py` in the build environment. Regenerate with:

```bash
cd trading-agent
python3 scripts/report.py            # text report: suite counts + fixture sample
python3 scripts/report.py --json     # same data as JSON
```

**No profitability is claimed anywhere in this report or the repository.** The
backtest sample below is a smoke run of the Phase 3 code paths on a **synthetic
260-bar fixture** (not real market data, not a strategy validation, sample size
far below the gates in `ARCHITECTURE.md` section 6). The per-strategy numbers
are printed only to show the code paths run end to end and to pin deterministic
output.

## Environment

- Python 3.12.16, Linux (aarch64), local sandbox.
- Run method: `unittest` discovery (`python3 run_tests.py` / `scripts/report.py`),
  no network access, no Docker, no real browser, no Postgres server.
- Installed relevant packages: `fastapi` 0.139.0, `httpx` 0.28.1,
  `cryptography` 49.0.0, `redis` 5.0.4.
- Not installed in this environment: `pytest`, `psycopg`, `alembic`, `ccxt`.
  The suite is written as `unittest.TestCase` so it runs without pytest; the
  Alembic migration is tested through an `alembic.op` shim; the Postgres
  integration test skips cleanly.

## Suite result

```
tests: 820  passed: 819  failed: 0  errors: 0  skipped: 1
result: OK
suite duration: ~6.4s
```

The single skip is `tests.test_postgres_integration` (`psycopg`/Postgres not
available here). Everything else executed offline.

## Counts by module

| module | tests | pass | fail | err | skip |
|---|---:|---:|---:|---:|---:|
| tests.test_api_endpoints | 21 | 21 | 0 | 0 | 0 |
| tests.test_api_health | 1 | 1 | 0 | 0 | 0 |
| tests.test_backtest_engine | 29 | 29 | 0 | 0 | 0 |
| tests.test_backtest_filters | 8 | 8 | 0 | 0 | 0 |
| tests.test_backtest_metrics | 17 | 17 | 0 | 0 | 0 |
| tests.test_browser_actions | 54 | 54 | 0 | 0 | 0 |
| tests.test_browser_driver | 27 | 27 | 0 | 0 | 0 |
| tests.test_browser_login_flow | 23 | 23 | 0 | 0 | 0 |
| tests.test_browser_quote_adapter | 47 | 47 | 0 | 0 | 0 |
| tests.test_browser_selectors | 23 | 23 | 0 | 0 | 0 |
| tests.test_browser_session_store | 46 | 46 | 0 | 0 | 0 |
| tests.test_browser_status | 18 | 18 | 0 | 0 | 0 |
| tests.test_ccxt_provider | 8 | 8 | 0 | 0 | 0 |
| tests.test_config | 8 | 8 | 0 | 0 | 0 |
| tests.test_data_gaps | 18 | 18 | 0 | 0 | 0 |
| tests.test_data_normalization | 11 | 11 | 0 | 0 | 0 |
| tests.test_data_storage | 9 | 9 | 0 | 0 | 0 |
| tests.test_evaluation_drift | 12 | 12 | 0 | 0 | 0 |
| tests.test_evaluation_evaluator | 7 | 7 | 0 | 0 | 0 |
| tests.test_evaluation_weakness | 4 | 4 | 0 | 0 | 0 |
| tests.test_execution_e2e | 4 | 4 | 0 | 0 | 0 |
| tests.test_execution_modes | 9 | 9 | 0 | 0 | 0 |
| tests.test_failure_drills | 25 | 25 | 0 | 0 | 0 |
| tests.test_kill_switch | 5 | 5 | 0 | 0 | 0 |
| tests.test_market_features | 18 | 18 | 0 | 0 | 0 |
| tests.test_market_filters | 31 | 31 | 0 | 0 | 0 |
| tests.test_market_golden | 7 | 7 | 0 | 0 | 0 |
| tests.test_market_indicators | 24 | 24 | 0 | 0 | 0 |
| tests.test_market_structure | 33 | 33 | 0 | 0 | 0 |
| tests.test_migration | 4 | 4 | 0 | 0 | 0 |
| tests.test_models | 12 | 12 | 0 | 0 | 0 |
| tests.test_oms | 20 | 20 | 0 | 0 | 0 |
| tests.test_order_intent | 27 | 27 | 0 | 0 | 0 |
| tests.test_paper_broker | 18 | 18 | 0 | 0 | 0 |
| tests.test_postgres_integration | 1 | 0 | 0 | 0 | 1 |
| tests.test_review_queue | 10 | 10 | 0 | 0 | 0 |
| tests.test_risk_engine | 16 | 16 | 0 | 0 | 0 |
| tests.test_risk_sizing | 18 | 18 | 0 | 0 | 0 |
| tests.test_signal_confidence | 12 | 12 | 0 | 0 | 0 |
| tests.test_signal_engine | 13 | 13 | 0 | 0 | 0 |
| tests.test_signal_lifecycle | 14 | 14 | 0 | 0 | 0 |
| tests.test_strategies | 31 | 31 | 0 | 0 | 0 |
| tests.test_strategy_context | 8 | 8 | 0 | 0 | 0 |
| tests.test_teacher_chart_review | 8 | 8 | 0 | 0 | 0 |
| tests.test_teacher_curriculum | 5 | 5 | 0 | 0 | 0 |
| tests.test_teacher_explanation | 12 | 12 | 0 | 0 | 0 |
| tests.test_teacher_read_only | 4 | 4 | 0 | 0 | 0 |
| tests.test_telegram_notifications | 6 | 6 | 0 | 0 | 0 |
| tests.test_walkforward | 18 | 18 | 0 | 0 | 0 |
| tests.test_weekly_review | 4 | 4 | 0 | 0 | 0 |
| tests.test_worker_pipeline | 12 | 12 | 0 | 0 | 0 |
| **total** | **820** | **819** | **0** | **0** | **1** |

Phase 8 added `tests/test_failure_drills.py` (25 tests). The previous 795
tests remain green.

## Failure-injection drills (`tests/test_failure_drills.py`)

Each drill asserts a clean halt, no ghost order (no submitted/filled/pending
order or duplicate position at the broker/DB/platform) and an audit record
(`audit_log` for pipeline/OMS; alert sink + intent journal for the browser
layer, which has no DB access by design):

| Drill | What is simulated | Outcome asserted |
|---|---|---|
| Broker unavailable / raising | broker raises `ConnectionError` on submit, on `get_positions`, on `on_candle`, and during reconciliation | order rejected `broker_unavailable`, kill switch engaged, `broker_error` + `order_rejected` audit rows, critical `kill_switch` notification, follow-up intents blocked `kill_switch`, reconciliation halt blocks entries |
| Broker rejecting order | broker raises `InvalidOrderError` on submit (direct and via pipeline semi-auto) | order `rejected` `broker_rejected`, zero venue orders/positions, `order_rejected` audit, `order_rejected` notification, retry returns `already_terminal` (no resubmit) |
| Reconciliation mismatch | position closed externally behind the OMS; untracked broker position; clear halt | `reconcile()` returns `ok=False`, sets `reconciliation_halted`, `reconciliation_mismatch` audit, critical notification, new intents blocked `reconciliation_halt`, no new broker orders, clear audited |
| Kill switch mid-cycle | kill switch engaged inside strategy evaluation before the intent step; emergency stop on a resting order; kill switch before approval | intent rejected `kill_switch`, no order row/venue order/position, `engage` + `order_intent_rejected` audit, resting order cancelled and audited |
| DB failure rollback | `before_flush` raises `OperationalError` when the signal is flushed | transaction rolled back (no candles/features/signals/orders/fills/positions), `db_error_halt` audit + `engage` persisted, kill switch engaged, notification sent, session usable afterwards |
| Stale data feed | latest closed bar older than 2 bar durations (6 bars late) | cycle `halted` reason `stale_data`, `data_quality_halt` audit, kill switch engaged, no signal/order/position, fresh/boundary feed still processes normally |
| Clock skew / future timestamp | candle timestamped inside the next bar window ahead of the worker clock; also local clock ahead and tolerance override | cycle `halted` reason `clock_skew`, `data_quality_halt` audit, kill switch engaged, zero orders; historical replay (whole-bar future bars) unaffected; large `max_clock_skew_seconds` allows small skew; local-ahead catches as `stale_data` |
| Browser driver errors | driver raises on query pre-check, before order click, on order click, on close query; watchdog halt after crash | `SelectorHealthError`/`FlowStepError`/`ExecutionVerificationError`/`ActionBlockedError`, zero clicks or intent records before the click, unverified intent + alert when the click raised, critical `selector_health_failed` / `browser_unresponsive` / `execution_verification_failed` / `browser_disconnected` alerts, open positions flagged in the disconnect alert, no ghost position |

## Fixture backtest sample (`python3 -m olamyad_agent.backtest.sample`)

Synthetic fixture: `tests/fixtures/phase2_candles_1h.json` — ETH/USDT 1h, 260
bars. Smoke run only; not a profitability claim.

```
fixture: tests/fixtures/phase2_candles_1h.json (ETH/USDT 1h, 260 bars)

trend_pullback v1.0.0 — full fixture, default params
  candidates=0 trades=0 net_pnl=0.00 win_rate=None max_dd_pct=0.00 final_equity=10000.00
  walk-forward: grid=4 folds=2 chosen=['ema_fast=8,ema_slow=21,ema_trend=None', 'ema_fast=8,ema_slow=21,ema_trend=None']
  out-of-sample: trades=1 net_pnl=134.07 win_rate=1.0 max_dd_pct=0.08
  multiple-testing: Each of 2 fold(s) searched 4 parameter set(s) on its train window (8 in-sample evaluations in total); the chosen set is the argmax of a noisy train score, so train metrics are optimistically biased and are not evidence. Only the 1 out-of-sample test trade(s) are evidence. A neighbour sensitivity ratio near 0 means the chosen parameters only work at one grid point (overfitting); deflated Sharpe ratio with 4 trials = 0.000: below 0.95, so the out-of-sample Sharpe is not distinguishable from the best of 4 zero-skill trials.

range_fade v1.0.0 — full fixture, default params
  candidates=0 trades=0 net_pnl=0.00 win_rate=None max_dd_pct=0.00 final_equity=10000.00
  walk-forward: grid=4 folds=2 chosen=['rsi_long_max=40.0,touch_atr=0.1', 'rsi_long_max=40.0,touch_atr=0.1']
  out-of-sample: trades=0 net_pnl=0.00 win_rate=None max_dd_pct=0.00
  multiple-testing: Each of 2 fold(s) searched 4 parameter set(s) on its train window (8 in-sample evaluations in total); the chosen set is the argmax of a noisy train score, so train metrics are optimistically biased and are not evidence. Only the 0 out-of-sample test trade(s) are evidence. A neighbour sensitivity ratio near 0 means the chosen parameters only work at one grid point (overfitting); deflated Sharpe is undefined here (too few out-of-sample returns or no variance), so no significance claim is made.

breakout_volume v1.0.0 — full fixture, default params
  candidates=4 trades=4 net_pnl=398.21 win_rate=0.75 max_dd_pct=0.78 final_equity=10398.21
  walk-forward: grid=4 folds=2 chosen=['breakout_lookback=10,volume_mult=1.5', 'breakout_lookback=10,volume_mult=1.2']
  out-of-sample: trades=2 net_pnl=116.44 win_rate=0.5 max_dd_pct=0.55
  multiple-testing: Each of 2 fold(s) searched 4 parameter set(s) on its train window (8 in-sample evaluations in total); the chosen set is the argmax of a noisy train score, so train metrics are optimistically biased and are not evidence. Only the 2 out-of-sample test trade(s) are evidence. A neighbour sensitivity ratio near 0 means the chosen parameters only work at one grid point (overfitting); deflated Sharpe ratio with 4 trials = 0.000: below 0.95, so the out-of-sample Sharpe is not distinguishable from the best of 4 zero-skill trials.
```

Reading this honestly: 4 trades over 260 bars of one synthetic fixture is not
evidence of anything. The deflated Sharpe ratio with 4 trials is 0.000 and the
report text itself says the out-of-sample Sharpe is not distinguishable from
zero skill. No gate in `ARCHITECTURE.md` section 6 is met.

## What the suite does NOT cover (honest limits)

- **No Postgres server run**: the Postgres integration test is skipped here
  (no `psycopg`/server); migrations are tested against SQLite through a shim.
  Run the Postgres test and a real `alembic upgrade head` before deployment.
- **No Docker / compose test**: the stack, backup and restore commands are
  documented in `docs/DEPLOYMENT.md` but were not executed in this sandbox.
- **Dashboard not installed or built**: `dashboard/` is TypeScript/Next.js;
  `npm install`, `npm run build` and a browser check were not run here.
- **Playwright adapter untested**: `PlaywrightDriver` is written against the
  Playwright sync API but has never launched a real browser here; only
  `FakeDriver` is exercised. `playwright` is not installed.
- **ccxt provider**: only tested with an injected fake exchange; no live
  network call was made.
- **Selectors and quote/position payload shapes are unverified placeholders**
  for Olymptrade (`browser/selectors.py`, `browser/quote_adapter.py`); tests
  only prove the code handles the synthetic fixtures.
- **No real broker, no real exchange keys, no margin/liquidation simulation**:
  margin/leverage behavior on a live venue is outside the tested surface.
- **Performance numbers here are wall-clock suite time only** (~6.4s for 820
  offline tests); no live throughput/latency benchmark has been run.
- The suite asserts deterministic logic and failure halts; it does not prove
  that any strategy is profitable.
