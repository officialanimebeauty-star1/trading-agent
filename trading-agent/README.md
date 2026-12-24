# Olamyad Agent

AI trading agent: market data, feature snapshots, rule strategies, backtester,
signal engine, mandatory risk gate, paper OMS, evaluation/review queue, a
read-only teacher layer and a browser-worker layer for a retail platform
(Olymptrade, previously called "Olamyad Trade" in the brief).

Everything is **paper-only by default** (`MODE=signal`, execution
`manual_approval`). No live orders, no exchange keys, no withdrawal path and
no profitability claims exist in this repository. See `PROJECT_STATUS.md` for
the current state and what remains before demo/live trading.

## Quickstart

Python 3.11+; the test suite is offline and needs no install:

```bash
cd trading-agent
python3 run_tests.py                     # 820 tests, 819 pass, 1 skipped (Postgres)
python3 scripts/report.py                # counts by module + fixture backtest sample
PYTHONPATH=src python3 -m olamyad_agent.backtest.sample   # smoke backtest on the fixture

cp .env.example .env                     # set a long random API_TOKEN
docker compose up --build -d
docker compose exec api alembic upgrade head
curl -s http://localhost:8000/health
```

Dashboard (Next.js 15, code only — not installed/built by the Python suite):

```bash
cd dashboard
npm install && npm run dev               # http://localhost:3000, sign in with API_TOKEN
```

API token: every `/api/*` route and `/ws` requires `API_TOKEN` in
`X-API-Token` (or `Authorization: Bearer`; `?token=` for the WebSocket).
`/health` is public. Empty token fails closed.

Full docs: `ARCHITECTURE.md` (plan), `PROJECT_STATUS.md` (done/remaining +
pre-live checklist), `docs/SECURITY.md`, `docs/DEPLOYMENT.md`,
`docs/RUNBOOK.md`, `docs/TESTING_REPORT.md`, `docs/BROWSER_WORKER.md`,
`docs/RISK_RULES.md`, `docs/MARKET_INTELLIGENCE.md`, `docs/STRATEGIES.md`,
`docs/BACKTEST.md`, `docs/DATA_MODEL.md`, `docs/EVALUATION_AND_TEACHER.md`.

## Project status

| Phase | Scope | Status |
|---|---|---|
| 0 | Skeleton: config, logging, DB models + Alembic migrations, docker-compose, CI | **Done** — `db`/`redis`/`api`/`worker` compose services, `/health` green in tests; compose not run in sandbox |
| 1 | Data + storage: ccxt provider, normalization, gaps, staleness, upsert storage | **Done (offline)** — tested with injected fake exchange; no live network exercised |
| 2 | Market intelligence: indicators, structure, regimes, features, hard filters | **Done** — golden-file tests, reproducible feature snapshots |
| 3 | Strategies + backtester: 3 rule strategies, costs, metrics, walk-forward | **Done** — smoke sample on synthetic fixture only; no profitability claim |
| 4 | Signal engine + risk gate: lifecycle, confidence, order intent, all risk limits, kill switch | **Done** — every limit tested to block |
| 5 | Paper execution + OMS + dashboard MVP + Telegram | **Code done, validation open** — PaperBroker, OMS/modes/reconcile, API/WS, dashboard code, Telegram adapter; dashboard not built here, 2-week live paper run not done |
| 6 | Evaluation + learning loop: evaluator, drift, weakness, review queue, weekly review | **Done** — review queue is the only live-parameter gate |
| 7 | Teacher service: explanations, curriculum, quizzes, chart review | **Done (text-only)** — LLM behind a protocol with a fake client in tests; read-only |
| 8 | Hardening: security/deployment/runbook/testing docs, failure drills, status reports | **Done in this build** — 25 failure-drill tests added; restore/Playwright container drills still to run on real host |
| 9 / live | Live execution at real size | **Not started** — blocked by the pre-live gates in `ARCHITECTURE.md` section 6 and the B6 browser gates |
| Part B | Olymptrade browser worker: session store, manual login, selectors, quote adapter, allowlisted actions, watchdog | **Code layer done, unverified** — tested against `FakeDriver` only; selectors/data shapes are placeholders, `PlaywrightDriver` never launched a real browser |

## Layout

```
trading-agent/
├── pyproject.toml            # deps + extras: postgres, redis, market-data, dev
├── alembic.ini / migrations/ # 2 migrations: initial schema, eval/review tables
├── docker-compose.yml        # postgres 16 + redis 7 + api + worker
├── Dockerfile
├── .env.example
├── run_tests.py              # offline unittest runner
├── scripts/report.py         # suite counts by module + fixture sample output
├── docs/                     # all module and operational docs
├── dashboard/                # Next.js 15 + Tailwind operator dashboard (code only)
├── src/olamyad_agent/
│   ├── config.py, logging_config.py
│   ├── db/                   # 14 tables (see docs/DATA_MODEL.md), JSONB/PG + SQLite variants
│   ├── data/                 # Candle schema, normalization, ccxt provider, gaps, storage
│   ├── market/               # indicators, structure, features, hard filters
│   ├── strategies/           # trend_pullback, range_fade, breakout_volume (versioned)
│   ├── backtest/             # costs, engine, metrics, walk-forward, sample
│   ├── signals/              # signal engine, lifecycle, confidence, order intent
│   ├── risk/                 # RiskEngine (pure), limits, kill switch (persisted)
│   ├── execution/            # Broker protocol, PaperBroker, OMS, modes, position manager
│   ├── worker/               # bar-close pipeline + worker shell
│   ├── evaluation/           # evaluator, drift, weakness, review queue, weekly review
│   ├── teacher/              # explanations, curriculum, quiz, chart review (read-only)
│   ├── notifications/        # Notifier protocol, Telegram adapter
│   ├── api/                  # FastAPI app, routes, controls, events bus, WS
│   └── browser/              # driver, session store, login flow, selectors, quote adapter, actions, status
└── tests/                    # 820 tests, all offline
```

## Safety model in code

- **Mandatory risk gate**: no order intent reaches a broker without
  `RiskEngine` approval. Limits (defaults in `RISK__*`): 0.5% risk per trade,
  3% daily loss, 10% max drawdown, 3 open positions, 1 per symbol, 5 trades/day,
  min RR 1.5 at TP1, 3-loss / 60-minute cooldown, lot-step rounding down,
  min notional. See `docs/RISK_RULES.md`.
- **Kill switch**: persistent row in `system_state`; blocks new entries and
  approvals; audited; auto-engaged by stale data, clock skew, DB failure,
  broker outage/broker error, and manually via API/dashboard.
- **Execution modes**: `manual_approval` (default), `semi_auto`, `autonomous`
  (requires explicit flip). Every mode change audited.
- **OMS**: idempotency keys, duplicate/conflict guard, reconciliation against
  broker state with halt on mismatch, read-back before success is claimed.
- **Paper by default**: `PaperBroker` fills against a price feed with
  spread/slippage/fees; no live venue wiring exists.

## Run the stack / local dev

```bash
# stack (see docs/DEPLOYMENT.md for TLS, backups, logs)
cp .env.example .env
docker compose up --build -d
docker compose exec api alembic upgrade head

# local API without Docker
pip install -e ".[dev]"
uvicorn olamyad_agent.api.app:app --host 127.0.0.1 --port 8000
python3 -m olamyad_agent.worker.main     # paper worker loop
```

## Honest limits

- **No profitability is claimed.** The fixture backtest is a smoke run on 260
  synthetic hourly bars; sample sizes are far below the gates in
  `ARCHITECTURE.md` section 6.
- **Olymptrade selectors and payload shapes are unverified placeholders**
  (`browser/selectors.py`, `browser/quote_adapter.py`); they must be captured
  from a logged-in demo account and replaced before any use. `SelectorSpec.verified`
  is `False` on every entry.
- **Playwright adapter is untested**: `PlaywrightDriver` has never launched a
  real Chromium in this build; only `FakeDriver` is exercised. Playwright is
  not installed here.
- **Postgres integration is skipped** in this environment (`psycopg`/server
  absent); migrations are verified against SQLite via an `alembic.op` shim.
- **The dashboard is not built here**: `dashboard/` is TypeScript/Next.js code
  only; `npm install`/`npm run build` have not been run in this sandbox.
- **No real network was exercised**: ccxt provider tests inject a fake
  exchange; no live market data, no live placing of orders, no real browser,
  no Docker stack run.
- **Docker/compose backup-restore was not executed here**; the commands in
  `docs/DEPLOYMENT.md` are documented, to be drilled on the real host.
- **No exchange-key path is implemented** yet (Phase 5 exchange connector is
  not wired). The no-withdrawal policy is a design rule that must be enforced
  by a runtime permission check before any live key is added.
- **Browser worker has no database credentials**; alerts are emitted through
  the alert sink and API/Telegram integration layer, not written directly to
  `audit_log`.
- Telegram notifications are only sent when both `TELEGRAM_BOT_TOKEN` and
  `TELEGRAM_CHAT_ID` are set and passed to the worker environment.
- The teacher layer uses a protocol with a fake LLM client in tests; no live
  LLM provider is wired in this build.
- Trading and browser automation carry platform, market and execution risk
  that the code cannot remove; see `docs/SECURITY.md` and
  `PROJECT_STATUS.md` before any live step.
