# Project status (Phase 8 hand-off)

Date: 2026-12-23. This file is the single-screen summary of what is built,
what remains before demo trading on the Olymptrade browser path, and the
pre-live gates. Details live in the linked docs; test numbers are from the
real run in `docs/TESTING_REPORT.md`.

## One-line state

The full Part A pipeline (data → features → strategies → signals → risk gate →
paper OMS → evaluation → review queue → teacher → API/dashboard/Telegram) and
the Part B browser-worker code layer are built and offline-tested: **820 tests,
819 passed, 1 skipped (Postgres)**. Everything is **paper/signals only**;
nothing has been run against a real browser, a real Olymptrade demo account,
Postgres in Docker, or live market data. No profitability is claimed.

## What is done

| Area | Included | Where | Notes |
|---|---|---|---|
| Foundation | config (`Settings`, modes), logging (plain/JSON), 14-table schema, 2 Alembic migrations, Compose stack, CI | `config.py`, `logging_config.py`, `db/`, `migrations/`, `docker-compose.yml`, `.github/` | compose not run in sandbox |
| Data | Candle schema, normalization/validation, `MarketDataProvider`, optional ccxt provider, gap detection/backfill, staleness, upsert storage | `data/` | ccxt tested with fake exchange only |
| Market intelligence | causal indicators, swing/trend/S-R/S-D zones/patterns/regime, feature snapshots with raw inputs, hard filters | `market/` | golden-file tests |
| Strategies | `trend_pullback`, `range_fade`, `breakout_volume` (versioned params, TP ladder, hard filters) | `strategies/` | rule specs in `docs/STRATEGIES.md` |
| Backtest | event-driven engine with fees/spread/slippage/gap fills, stop-first rule, metrics (Sharpe, DD, DSR), walk-forward + sensitivity | `backtest/` | smoke fixture only; `scripts/report.py` prints it |
| Signals | signal engine with rationale, lifecycle state machine, confidence with sample sizes, order intent (single gated path) | `signals/` | idempotent per signal |
| Risk | pure `RiskEngine`, sizing floored to lot step, all limits, persistent kill switch + audit | `risk/` | every limit has a blocking test |
| Execution | `Broker` protocol, deterministic `PaperBroker`, OMS (modes, duplicate/conflict guards, fills/positions, equity, reconciliation, emergency stop), broker-error/outage handling | `execution/` | paper only; no live venue |
| Worker | bar-close pipeline with idempotent bar markers, paper stream runner, stale-data / clock-skew / DB-rollback halts, thin worker loop | `worker/` | `run_bar_cycle` tested; loop not run live |
| Evaluation | evaluator from recorded trades, drift monitor, weakness breakdown, review queue (only live-param gate), weekly review | `evaluation/` | sample sizes enforced |
| Teacher | signal explanations from stored facts with number sanitising, 8-module curriculum, quizzes, chart review refusal rules | `teacher/` | LLM behind protocol; fake client in tests |
| API | FastAPI app, token auth on `/api/*` and `/ws`, status/signals/orders/positions/equity/strategies/audit, controls (mode, kill switch, run state, approve/reject), event bus, WebSocket | `api/` | token fail-closed; docs endpoints public (see SECURITY) |
| Notifications | `Notifier` protocol, Telegram adapter with per-kind explanation text, fake notifier | `notifications/` | needs token+chat id in env |
| Dashboard | Next.js 15 + Tailwind pages: login, overview, signals approve/reject, positions, strategies, status/controls | `dashboard/` | code only, not installed/built here |
| Browser worker (Part B) | `BrowserDriver` protocol, `FakeDriver`, lazy-import `PlaywrightDriver`, encrypted session store, manual login state machine, selector registry + health check, quote/position/account adapter, allowlisted flows (`place_order`, `close_position`, `read_account`, `read_quotes`) with idempotency journal + read-back, connection watchdog + alerts | `browser/` | all against `FakeDriver`; selectors/payload shapes unverified |
| Phase 8 hardening | security/deployment/runbook/testing reports, 25 failure-drill tests, final README, this file | `docs/`, `tests/test_failure_drills.py`, `scripts/report.py` | restore/Playwright container drills pending |

## Failure drills already automated (offline)

`tests/test_failure_drills.py` (25 tests) proves clean halts, no ghost orders
and audit/alerts for: broker unavailable/raising (submit, positions, on_candle,
reconcile), broker rejecting an order, reconciliation mismatch (missing /
untracked position), kill switch mid-cycle + emergency stop, DB failure
rollback, stale data feed, clock skew / future timestamp, and browser driver
errors (query, pre-click, order click, close query, watchdog halt).

## What remains before demo trading (Olymptrade browser path)

These are the concrete gaps between the tested code and a real demo account
run, in order:

1. **Verify selectors on a demo login.** Log in manually to the Olymptrade
   demo account, capture the real DOM/XHR/WebSocket shapes, and replace every
   placeholder in `browser/selectors.py` (set `verified=True` only after
   checking) and the endpoint/field patterns in `browser/quote_adapter.py`.
   Update `ActionLimits` (min/max stake, decimals, allowed expiries) from the
   demo ticket. Confirm whether SL/TP exist on the account type and whether an
   order needs a confirmation click after UP/DOWN. Checklist:
   `docs/BROWSER_WORKER.md`, "What must be verified against the real platform".
2. **Playwright adapter smoke test in a real container.** `PlaywrightDriver`
   has never launched Chromium here. Run launch, login page, XHR/WS capture,
   storage-state save/restore, screenshot, clean close, relaunch on the same
   profile; fix adapter bugs and add any missing tests. Install `cryptography`
   in the browser worker image and confirm the session envelope uses the
   sealed-box algorithm.
3. **Symbol config.** The worker currently uses `DEFAULT_SYMBOL = "BTC/USDT"`
   and `DEFAULT_TIMEFRAME = "1m"` with hardcoded strategy ids in
   `worker/main.py`. Add a YAML/JSON config for symbols, timeframes, strategy
   ids/params per symbol, and platform asset mapping (e.g. `EUR/USD` →
   `EURUSD` as the picker expects) instead of code constants; validate it on
   load and cover with tests.
4. **Wire the browser quote adapter to the pipeline.** The quote adapter and
   the bar-close pipeline are not connected yet: `worker/main.py` builds
   `CcxtProvider` (public crypto data) + `PaperBroker`. To run the demo path,
   feed `read_quotes`/`read_account`/`read_positions` (or captured candles)
   from the browser worker into the pipeline's provider/broker interfaces, and
   route approved intents to the browser `ActionRunner` (paper broker stays as
   the default; browser execution must be an explicit mode). Also persist the
   browser intent journal in `orders`/`audit_log` through the API instead of
   only the file/in-memory journal.
5. **Set Telegram token/chat id** in the worker environment
   (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`) and confirm notifications arrive
   for signal/fill/risk/kill-switch/reconciliation events. Compose currently
   does not pass them — add `env_file`/`environment` entries.
6. **Run the Docker stack.** `docker compose up --build`, `alembic upgrade
   head`, verify `/health`, `/api/status`, worker logs, dashboard build
   (`npm install && npm run build`), Postgres integration test with a real
   server, and the backup/restore procedure from `docs/DEPLOYMENT.md` on the
   real host (restore drill not executed in the sandbox).
7. **Paper-run gates** (before any demo-order execution, and before live):
   - B6 gate 2: 7 days read-only against the live UI; compare quotes, balance
     and positions from `quote_adapter` with what the page shows.
   - B6 gate 3: demo account trading for at least 50 trades with zero manual
     intervention errors and zero duplicate orders.
   - B6 gate 4: run the browser failure drills on the real demo (kill browser,
     drop network, expire session, break a selector, platform error state,
     kill worker mid-flow, corrupt session file, slow read-back, emergency
     stop) — checklists in `docs/BROWSER_WORKER.md`.
   - B6 gate 5: risk limits tested with deliberate breaches on the demo.
   - Part A Phase 5 acceptance: two weeks unattended paper trading on live
     data with zero orphan/duplicate orders and a written fill comparison.
   - Keep `MODE=signal` / `manual_approval` until every gate above is signed
     off; `autonomous` requires the explicit flip and a separate review.
8. **Operational prerequisites.** Long random `API_TOKEN`; TLS proxy; change
   default Postgres password; stop exposing `5432`/`6379`; disable `/docs` on a
   public host; confirm the B0 terms/compliance notes still hold for the
   account's jurisdiction and that prohibited-strategy filters stay active.

## Pre-live checklist (from ARCHITECTURE.md section 6)

A strategy is eligible for live only if all are true, measured on
out-of-sample data and then paper. None are met in this build:

- [ ] **1. History**: at least 2 years (or all available) of historical data
      across multiple regimes. *(Current: one synthetic 260-bar fixture.)*
- [ ] **2. Out-of-sample expectancy** positive after modelled costs.
- [ ] **3. Walk-forward stability**: majority of windows positive, no single
      window dominating.
- [ ] **4. Drawdown**: max drawdown inside the configured limit, max daily
      loss inside its limit.
- [ ] **5. Parameter sensitivity**: neighbours of chosen parameters also work.
- [ ] **6. Paper validation**: at least 100 paper trades with live fills,
      expectancy consistent with backtest within a stated band.
- [ ] **7. Drift monitor**: no divergence beyond threshold.
- [ ] **8. User approval**: the user reads the evaluation report and approves.

Trades that fail a gate are not run live; the report says why. Until all eight
are checked, the system stays in `MODE=signal` / `manual_approval` / paper.

## Immediate next steps (suggested order)

1. Set up a demo Olymptrade login manually and capture the real page/network
   shapes; replace selector/endpoint placeholders and add fixtures from real
   captures (redacting anything sensitive).
2. Run the Playwright smoke test in a container; fix the adapter.
3. Add symbol/timeframe/strategy config (YAML/JSON) and browser-adapter →
   pipeline wiring behind an explicit mode.
4. Run the Docker stack + Postgres test + backup/restore drill on the host.
5. Start the 7-day read-only B6 gate, then the 50-trade demo gate.
6. In parallel, collect real multi-year data and run walk-forward evaluation
   to start checking section 6 gates 1–5.

## Known caveats / bugs to keep in mind

- `PaperBroker` is in-memory: restarting the worker loses open paper positions
  while the DB keeps them, so the next reconciliation reports them missing at
  broker. Close/reset paper state before restarting the worker.
- Reconciliation halt (`OMS.reconciliation_halted`) is in-memory; there is no
  HTTP endpoint to clear it (restart worker or call
  `clear_reconciliation_halt()` from an operator script). The kill switch is
  persistent and must be released explicitly.
- Automatic kill switch is wired for stale data, clock skew, DB failure and
  broker errors; daily-loss/drawdown breaches reject new orders but do not
  latch a kill switch — the operator must engage it (see `docs/RUNBOOK.md`).
- The Dockerfile installs only `.[postgres]`; the worker's default
  `CcxtProvider` needs the `market-data` extra (ccxt), which is not in the
  image. Install it or inject another provider before running the worker in
  Docker.
- `/docs`, `/redoc`, `/openapi.json` are public FastAPI defaults; restrict or
  disable for a public deployment.
- The browser worker alert sink is not yet wired to a DB audit table or
  Telegram in a running process; that integration lives in the API/Telegram
  layer to be connected with step 4 above.
